# 系统架构与 ADR

2026-12-17 · 适用于 PCB 调度程序及其天枢接入。部署版本与验证范围见 [测试与验收](07_测试与验收.md)。

```mermaid
flowchart LR
  Web[天枢 Web] --> API[天枢 API]
  API <-->|控制和数据| Prime[Prime 中继]
  Prime <-->|设备路由| PCB[PCB 调度器]
  PCB --> Run[运行快照和原图]
  PCB <--> Camera[C12 代理或仿真相机]
  PCB <-->|指令和遥测| J14[J14 服务]
  J14 <-->|厂商协议| FC[VKFly 飞控]
  PCB --> SITL[仿真飞控]
  Camera -->|本地日志桥| PCB
  API --> RustFS[原图对象存储]
  API --> MQ[RocketMQ] --> Consumer[日志消费者] --> DB[(MySQL)]
  API --> DB
  Observer[本机观测台] -. SSH .-> PCB
```

## 运行过程

天枢冻结任务版本，按设备注册号选择 PCB 链路。调度器校验包身份和参数，检查设备占用，写入首个 QUEUED 事件与运行文件后应答。相同 run_id 和相同内容返回原快照，ID 相同而内容不同会冲突。API 收到事件后可查询快照补齐状态。每张照片用 capture_id 关联，归档失败可独立重试。

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> ACCEPTED
    ACCEPTED --> TAKEOFF
    TAKEOFF --> REPOSITION
    REPOSITION --> ARRIVED
    ARRIVED --> REPOSITION
    ARRIVED --> FINISHING
    FINISHING --> SUCCEEDED
    QUEUED --> FAILED
    ACCEPTED --> FAILED
    TAKEOFF --> FAILED
    REPOSITION --> FAILED
    ARRIVED --> FAILED
    FINISHING --> FAILED
    SUCCEEDED --> [*]
    FAILED --> [*]
```

图中为运行状态。`GIMBAL_SETPOINT`、`GIMBAL_STABLE`、`SHUTTER_INTENT`、`SHUTTER`、`PHOTO_CONFIRMED`、`MEDIA_PENDING`、`PHOTO` 等作为事件附加在时间线上。`FAILURE`、`FINISH_FAILED` 记录异常过程，最终写入 `FAILED`。

## 架构决策

| 决策 | 依据和影响 | 实现入口 |
| --- | --- | --- |
| API 面向 PCB 任务合同 | 硬件协议留在板端，天枢只处理设备、任务和成果 | [任务注册表](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/server.py) |
| Prime 分离控制和数据 | 大图与补传共用数据通道，任务应答走控制通道 | [通信协议](03_Prime通信协议.md) |
| 快照持久化与单设备互斥 | 断线可重查，进程恢复以磁盘记录为依据 | [Registry](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/server.py) |
| 飞行与云台独立选择 | SITL 可搭配仿真相机或真实 C12，普通 real 航线入口锁定 | [硬件适配](04_硬件适配与协议.md) |
| 成片确认与归档分离 | 拍摄凭据、板端 JPEG、平台归档各有独立证据 | [任务实现](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/mission.py) |
| 日志先落本地 | 断线重发原批次，按会话区分生产者 | [日志模块](05_日志模块设计.md) |
| MQ 持久化后确认 | 消费失败由服务端重试，数据库按身份幂等 | [API ADR-051](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/docs/adr/2026-12-14-051-pcb-log-rocketmq.md) |
| 拆分业务和日志参数 | 调度器与观测页共用校验和默认值 | [配置模型](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/config_model.py) |
| 观测独立运行 | SSH 只承担文件读取、运维及调试连接 | [部署与运维](06_部署与运维.md) |

## 2026-12-17 实飞指令与收尾决策

| 决策 | 原因与行为 | 实现入口 |
| --- | --- | --- |
| 指令回执与动作状态分别核验 | 缺少有效 ACK 后观察请求发出后的遥测；动作已生效即继续，满足对应条件才补发。飞控明确拒绝直接结束该指令，IN_PROGRESS 进入观察且禁止补发 | [VKFlyFlight](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/vkfly_flight.py)、[证据矩阵](04_硬件适配与协议.md#实飞指令回执恢复) |
| 恢复阶段独立设置遥测时效 | 低频消息采用恢复窗口配置；仍核对 CRC、来源、采样模式和请求后时间戳。正常导航继续执行正常时效检查 | [配置指南](02_三端配置指南.md)、[状态解析](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/vkfly_state.py) |
| 任务终态与设备放行分别维护 | 异常收尾无法确认时持久化禁飞并结束任务；后续通过地面复核解除禁飞，照片归档独立推进 | [Registry](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/server.py)、[设备查询合同](03_Prime通信协议.md#设备飞行状态与禁飞恢复) |
| 航向随真实指点指令下发 | 将任务机身航向写入 192.param4，补发和位置修正沿用同一值；拍照前核对实际航向稳定性 | [J14 编码](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/j14_commands.py)、[任务协议](03_Prime通信协议.md) |

进程重启发现磁盘中尚未结束的运行时，先设置禁飞，再将旧运行恢复为 FAILED、flight_result=UNKNOWN。解除禁飞依赖后续持续的上锁、近地静止遥测。active=null 表示调度器当前空闲，设备放行还需核对禁飞和地面确认字段。

本节对应代码提交 `59290bb`、`61da402`。当日逐次任务、合并后的故障分类和复测结果见 [12 月 17 日实飞记录](测试记录/261217/详细版.md)。
