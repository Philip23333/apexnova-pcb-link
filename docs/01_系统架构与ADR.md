# 系统架构与 ADR

2026-12-15 · 适用于 PCB 调度程序及其天枢接入。部署版本与验证范围见 [测试与验收](07_测试与验收.md)。

```mermaid
flowchart LR
  Web[天枢 Web] --> API[天枢 API]
  API <-->|控制和数据| Prime[Prime 中继]
  Prime <-->|设备路由| PCB[PCB 调度器]
  PCB --> Run[运行快照和原图]
  PCB <--> Camera[C12 代理或仿真相机]
  J14[J14 遥测] --> PCB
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
