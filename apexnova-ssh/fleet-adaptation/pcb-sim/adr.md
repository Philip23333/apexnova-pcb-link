# PCB 架构与设计决策参考

| 项目 | 内容 |
| --- | --- |
| 文档编号 | ADR-PCB-001 |
| 更新日期 | 2026-12-14，北京时间 |
| 维护位置 | PCB 独立仓库的 `apexnova-ssh/fleet-adaptation/pcb-sim/adr.md` |
| 实现基线 | PCB `a7f736a` 及当前工作区的观测页、SSH 遥测隧道、J14 固定指令相关未提交修改 |
| 配套实现 | 天枢 API `9709889f`，天枢 Web `5c805f0` |
| 决策状态 | 按模块记录当前实现，扩展项在第 17 节列明 |

本文供 PCB 开发、天枢对接、板端部署和故障排查共同查阅。模块行为取自当前源码，设计动机根据接口约束和实现归纳。现场目录与隧道配置取自 2026-12-10 上板部署记录及本机脚本，现场运行状态需结合服务查询结果读取。

## 2026-12-14 日志链路更新

本节和第 10 节记录当前日志部署。第 14 节的隧道表保留 12 月 10 日混合联调现场信息。日志链路采用天枢 ADR-051。

调度器和 C12 代理分别写本地队列，各有 1 GiB 软配额。调度器 prime.json 的 log_socket 与代理 pcb-task.json 的 logging.log_socket 指向同一私有目录下的 agent.sock（0600），代理 logging.device_id 使用 Prime 注册号并清空 upload_url。两个进程以同一用户运行。升级时两端同步安装 pcb/log_bridge.py、pcb_log.py、log_upload.py、log_sampling.py 和配置文件。先启调度器，再启代理。

2026-12-14 清理 C12 旧 SIM 的 28,702 个待传测试文件。切换后两个来源的状态均已到达天枢，17:45:55 和 17:46:25 的待传批次数均为 0。核查时按 producer 和上报时间读取各自状态。

## 1. 查阅入口

| 需要的信息 | 查阅章节 | 首要代码入口 |
| --- | --- | --- |
| 整体职责、支持的运行组合 | [系统职责](#2-系统职责与运行组合)、[模块边界](#3-源码模块与进程边界) | `pcb/server.py`、`pcb/configuration.py` |
| 平台如何提交任务、查状态和取照片 | [任务合同](#4-任务-http-接口与数据合同)、[天枢对接](#11-天枢-api-与-web-对接) | `pcb/server.py`、天枢 `PcbTaskDispatch.java` |
| 起飞、到点、微调、单拍、定距拍照、异常收尾 | [任务生命周期](#5-调度到点与任务生命周期)、[飞控与仿真](#6-飞控适配与仿真相机) | `pcb/mission.py`、`pcb/arrival.py`、`pcb/flight.py` |
| C12 设角、停稳、快门、TF 确认和原图 | [C12 模块](#7-c12-云台动作槽快门与媒体) | `pcb/c12.py`、`pcb_board/c12_board_agent.py` |
| NJ535S、J14、VKFly 解码、遥测与固定指令 | [J14 模块](#8-nj535sj14-与-vkfly-遥测) | `pcb/j14.py`、`pcb/j14_commands.py`、`pcb_board/j14_frames.py` |
| 原始报文、发包回包、窗口、积压和补传 | [日志采集](#9-日志采集窗口与动作证据)、[积压与上传](#10-缓存积压配额上传与-ack) | `pcb/pcb_log.py`、`pcb/log_sampling.py`、`pcb/log_upload.py` |
| 本地观测页、照片、参数编辑、真实飞控页 | [观测台](#12-本机观测台) | `tools/dashboard.py`、`tools/observer_data.py`、`tools/ssh_tunnel.py` |
| 配置、目录、systemd、端口和部署 | [配置](#13-配置默认值与调参)、[部署](#14-部署目录服务与网络) | `pcb/defaults.json`、`pcb/logging.json`、`install.sh`、`c12-board-agent.service.conf` |
| 决策依据、故障排查、验证和待补齐能力 | [ADR](#15-adr-决策记录)、[排障](#16-故障排查)、[能力边界](#17-当前能力边界与扩展落点)、[验证](#18-验证入口与维护方式)、[来源](#19-来源与延伸资料索引) | 各模块测试和文末来源 |

文中 `pcb/`、`pcb_board/`、`tools/` 均相对于本文所在目录。跨仓库文件按第 19 节的工作区路径定位。

## 2. 系统职责与运行组合

PCB 调度器接收平台冻结后的 `mission_pack`，独占一个设备的任务执行过程，通过飞控遥测确认到点，协调云台姿态和拍照，保存运行快照、成片及原始日志。天枢负责航线编译、任务归档、媒体对象存储、租户隔离和网页查询。

```mermaid
flowchart LR
    Web["天枢 Web"] --> API["天枢 API"]
    API -->|"mission_pack 与运行轮询"| Scheduler["PCB 调度器 pcb"]
    Scheduler -->|"MAVLink TCP"| SITL["ArduPilot SITL"]
    Scheduler -->|"Unix Stream Socket"| Agent["C12 板端代理 pcb_board"]
    Agent -->|"UDP 控制与姿态"| Camera["C12 云台相机"]
    Agent -->|"FTP 原图"| Camera
    NJ["NJ535S 飞控"] --> J14["j14-gpio.service"]
    J14 -->|"status 与 watch"| Scheduler
    Scheduler --> Runs["run.json 与 JPEG"]
    Scheduler --> Logs["调度器日志缓存"]
    Agent --> AgentLogs["代理日志缓存"]
    AgentLogs -->|"Unix Socket"| Logs
    Logs --> Prime["Prime 数据通道"] --> API
    API --> MQ["RocketMQ"] --> DB["MySQL"]
    Dashboard["本机观测页 tools"] -->|"SSH 文件读取"| Runs
    Dashboard -->|"SSH 隧道与 HTTP telemetry"| Scheduler
```

| `flight.mode` | `gimbal.mode` | 当前行为 |
| --- | --- | --- |
| `simulation` | `simulation` | SITL 飞行，Gazebo 云台与相机成片 |
| `simulation` | `real` | SITL 飞行，同板或 Socket 转发连接真实 C12 |
| `real` | 任意 | 配置可解析，提交任务时返回 503，原因是“真实飞行任务通道已锁定” |
| 任意配置下启用 `flight.j14.enabled` | 任意 | 可读取真实 NJ535S 遥测，开启日志时被动订阅 J14 原帧 |

J14 遥测来源与任务飞控来源独立。混合模式运行时，任务使用 SITL 位置和姿态，观测页可同时显示真实 NJ535S 的状态。

源码依据见 [服务组装](pcb/server.py)、[配置加载](pcb/configuration.py)、[相机适配工厂](pcb/camera_port.py)。

## 3. 源码模块与进程边界

| 模块 | 职责与主要对象 | 依赖 |
| --- | --- | --- |
| 根目录兼容入口 | `server.py`、`dashboard.py`、`observer.py`、`payload.py` 等转入包实现，维持原启动命令 | 对应包模块 |
| `pcb/server.py` | `Registry`、HTTP 认证、任务互斥、快照、重启恢复、模块组装 | Mission、CameraFactory、PcbLog、J14Telemetry |
| `pcb/mission.py` | `Mission`、`Segment`、任务包校验、到点推进、曝光位置和收尾 | 通过 `MissionDeps` 注入飞控及相机 |
| `pcb/arrival.py` | `ArrivalConfig`，到点内圈、微调外圈与速度判定 | 公共配置模型 |
| `pcb/flight.py` | `Flight` 连接 SITL，`MavlinkLog` 保存收发和证据，`observe_sitl` 旁路采集 | pymavlink |
| `pcb/camera_port.py` | `CameraPort`、`CameraFactory`，统一相机契约和媒体恢复入口 | 真实与仿真适配器 |
| `pcb/c12.py` | `C12Camera`，角度转换、动作 Socket、TF 确认、原图重取 | 共用 Socket 协议 |
| `pcb/camera_simulation.py`、`pcb/payload.py` | 子进程 JSON 通道，Gazebo 关节与图像订阅、姿态转换和 JPEG | Gazebo Python 绑定、Pillow |
| `pcb/c12_task_protocol.py` | 请求编码、版本协商、行长上限、JSON 与二进制边界 | Python 标准库 |
| `pcb_board/c12_board_agent.py` | `MissionDriver` 继承生产驱动，独占动作槽、姿态闭环、一次快门、成片凭据 | 外部生产包 `webcontrol` |
| `pcb_board/c12_ftp.py` | 固定相机端点的有界 FTP 原图下载 | asyncio |
| `pcb/j14.py`、`pcb/j14_logging.py`、`pcb/j14_commands.py` | 状态快照、被动订阅原始日志、固定查询与电机自检合同 | 现有 J14 Unix Socket 服务及对应补丁 |
| `pcb_board/j14_frames.py`、`j14_messages.json` | MAVLink 2 组帧、CRC、字段解码和诊断 | 外部 `j14_telemetry_rx`、随包字段表 |
| `pcb/pcb_log.py` | `PcbLog` 异步队列、落盘序号、缓存索引与空间策略 | WindowSampler、BatchUploader、ObserverSink |
| `pcb/log_sampling.py` | `WindowSampler` 固定窗口及分组采样 | 明确标注为可聚合的记录 |
| `pcb/log_upload.py` | 保持 HTTP 连接、原批次重试、ACK 与拒收处理 | 天枢设备归档接口 |
| `pcb/observer_sink.py` | 将已分配序号的任务相关原帧写成滚动 NDJSON | 文件系统 |
| `pcb/config_model.py`、`configuration.py` | 默认合并、数值与交叉校验、路径解析 | `pcb/defaults.json`、`pcb/logging.json` |
| `tools/dashboard.py`、`observer_data.py` | 观测页服务、SSH 数据处理、运行历史、照片、参数与板端状态 | SSH、远端标准库 |
| `tools/ssh_tunnel.py` | `TelemetryTunnel` 常驻遥测转发、连接验证与重连 | OpenSSH |
| `tools/observer.py` | 9492 端口的简易运行历史和成片读取页 | 本地运行目录 |
| `production-patches/` | 生产驱动和 J14 服务扩展补丁、哈希清单与应用器 | 对应版本的外部生产源码 |

```mermaid
flowchart TB
    HTTP["HTTP 请求线程"] --> Registry["Registry 与 RLock"]
    Registry --> Mission["唯一任务工作线程"]
    Mission --> Flight["Flight 轮询与控制"]
    Mission --> Executor["单线程相机 Executor"]
    Executor --> CameraPort["CameraPort 实现"]
    Capture["采集调用 record"] --> Queue["有界内存队列"]
    Flight --> Capture
    Registry --> Capture
    Queue --> Writer["后台采样与写盘线程"]
    Writer --> Disk["JSON 批次缓存"]
    Disk --> Uploader["独立上传线程"]
    Writer --> Sink["观测 NDJSON"]
```

调度器、板端代理、本机观测台是独立进程。调度器和代理分别创建日志会话与缓存目录。任务线程保持飞控轮询，相机串行执行，日志网络等待位于上传线程。

## 4. 任务 HTTP 接口与数据合同

### 4.1 接口与认证

默认监听 `127.0.0.1:9491`，所有接口验证 `Authorization: Bearer <任务令牌>`。令牌从 `service.token_file` 读取，去除首尾空白后至少 32 字节。服务以 `umask 077` 创建自身文件。

| 方法与路径 | 输入 | 输出及含义 |
| --- | --- | --- |
| `GET /device` | 任务令牌 | `device_id`、`home` |
| `GET /telemetry` | 任务令牌 | 真实 J14 快照、消息年龄、新鲜度、归一化数值 |
| `POST /flight-command` | 任务令牌，固定指令 JSON | J14 服务结果，附指令名和检查时间，详见第 8.3 节 |
| `POST /runs` | 顶层 `mission_pack`，正文不超过 128 KiB | 当前运行快照，HTTP 200 |
| `GET /runs/{run_id}` | 运行 ID | `pack`、`status`、`events`、`photos` |
| `GET /runs/{run_id}/photos/{capture_id}` | 已写入该运行照片清单的 ID | JPEG 原始字节 |

401 表示任务认证失败，400 表示输入无效，409 表示同 ID 内容冲突或设备忙，503 表示真实飞行入口锁定或 C12 预检失败，404 表示接口、运行或成片不存在。

同一 `run_id` 与完全相同的任务包重交时返回已有记录。同 ID 提交不同内容返回 409。每个 Registry 同时只允许一个活动任务，重复同任务查询优先于设备忙判定。

### 4.2 mission_pack

| 字段 | 约束 |
| --- | --- |
| `version` | 整数 1 |
| `run_id` | 标准小写、带连字符 UUID，新运行使用新 ID |
| `device_id` | 与服务绑定设备编号一致 |
| `flight.takeoff` | `height_ref=HOME_RELATIVE`，高度 2～50 m |
| `flight.points` | 1～`max_waypoints` 个有序航点，默认最多 100 个 |
| 航点 `id` | 本任务内唯一，1～32 字符 |
| 航点 `lat`、`lon` | WGS84 十进制度，纬度 −89.99～89.99，经度 −180～180 |
| 航点高度 | `HOME_RELATIVE` 2～50 m，或 `MSL` −400～5000 m |
| `speed_mps`、`hold_s` | 速度 0.3～8 m/s，停留默认 0、范围 0～32767 s |
| `finish`、`failure_finish` | `RTL`、`HOLD`、`LAND`，异常收尾默认 `RTL` |
| `payload.yaw_ref` | `TRUE_NORTH`，北为 0°、顺时针增加，0～360° |
| `payload.pitch_convention` | `DOWN_POSITIVE`，水平为 0°、向下为正，−90～90° |
| `payload.actions` | 可为空，支持 `SINGLE`、`DISTANCE` |

`SINGLE` 绑定 `at` 航点，同一点最多一个，使用 `yaw_deg`、`pitch_deg`。`DISTANCE` 绑定相邻的 `from`、`to`，同一航段最多一个，`interval_m` 为 0.5～100 m，姿态来自 `pose` 或起点已有单拍动作的 `pose_from`。航段水平长度大于 0 且不超过 500 m，长度与间隔之比不超过 250。

任务示例和完整 JSON 见仓库 [README 的任务包合同](../../../README.md)。

### 4.3 运行快照、成片与标识

| 对象 | 关键字段 | 使用约束 |
| --- | --- | --- |
| 运行快照 | `pack / status / events / photos` | POST 和运行 GET 使用相同对象，状态可能已由工作线程推进 |
| 事件 | `id / type / at` 与事件专属字段 | id 从 1 在运行内递增，at 为 UTC ISO 时间 |
| 成片 | `capture_id / captured_at / pose / size_bytes / sha256`，附点位或航段上下文 | photos 保存 PHOTO 事件本身，因此同时含 id/type/at |
| 曝光位置 | 有匹配时附 `exposure_position` | 最近位置满足时间误差要求才写，缺失时不补估坐标 |
| 已确认待取媒体 | MEDIA_PENDING 中的文件名、大小、快门时间与拍摄上下文 | 此时原图仍在取回流程，完成后添加 PHOTO |
| 飞行收尾结果 | 终态事件中的 `flight_result` | 与运行整体 status 分别读取，漏拍和取图失败也会影响整体结果 |

| 标识 | 产生位置 | 关联范围 |
| --- | --- | --- |
| `service.device_id` / 批次 `device_id` | 现场设备配置 | 设备编号，与平台 serialNo 对齐 |
| `logging.auth_device_id` / 上传头 X-Device-Id | 天枢设备档案 | UUID，用于设备认证 |
| `run_id` / 日志 `execution_id` | 平台运行 UUID | 任务包、run.json、天枢运行、任务日志 |
| `action_id` | 运行 UUID 与动作上下文派生 | 设角、到点、ACK 与原帧证据 |
| `capture_id` | 运行 UUID 与拍摄上下文派生 | 单次拍摄、成片凭据、本地 JPEG 与媒体归档 |
| 事件 `id` / 日志 `run_event_id` | Registry 事件序号 | 快照与日志事件去重 |
| `session_id + seq` | 日志生产进程及持久化线程 | 单个生产者会话内的记录顺序与跨批次证据 |
| `batch_id` | 批次落盘时生成 | 原文上传、幂等确认和本地删除 |

调度器和 C12 代理有各自 session。同设备同时间的两个会话通过运行、动作、拍摄身份以及原始报文关联。

## 5. 调度、到点与任务生命周期

### 5.1 主流程与终态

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

`Mission.execute` 依次打开飞控、确认未解锁、打开相机，起飞后遍历有序航点。每段可启用定距拍照，到点后执行单拍及停留。全部航点完成后执行收尾、取回待传原图，再综合漏拍数和原图失败数写入终态。

`RTL` 与 `LAND` 等待落地及解除解锁，结果分别为 `RTL_LANDED`、`LAND_LANDED`。`HOLD` 保持 GUIDED 并返回 `GUIDED_HOLD`。发生异常时，仅在本任务已开始接管飞行、飞控仍处于 GUIDED 且已解锁的条件下执行 `failure_finish`。

### 5.2 到点和微调

到点使用位置、速度及连续停稳时间联合判断。水平距离通过局部经纬度差换算，高度按航点的 Home 相对高度或 MSL 计算。默认内圈为水平 0.5 m、高度 0.5 m，水平速度不超过 0.3 m/s，垂直速度不超过 0.2 m/s，持续 1 s。

```mermaid
flowchart TD
    Start["进入目标航点"] --> Send["设置速度并发送 REPOSITION 192"]
    Send --> Poll["轮询心跳、ACK 与位置"]
    Poll --> Guard{"GUIDED 且已解锁"}
    Guard -->|"否"| Fail["记录异常并执行收尾判断"]
    Guard -->|"是"| Fresh{"位置与 GPS 新鲜"}
    Fresh -->|"否"| Reset["重置连续停稳计时"]
    Reset --> Poll
    Fresh -->|"是"| Inner{"进入内圈且速度达标"}
    Inner -->|"持续满足 stable_s"| Arrived["ARRIVED"]
    Inner -->|"尚未满足"| Review{"复核时间或 ACK 等待已到"}
    Review -->|"否"| Poll
    Review -->|"是"| Progress{"ACK 待定但仍在接近"}
    Progress -->|"是"| Poll
    Progress -->|"否"| Outer{"处于微调外圈"}
    Outer -->|"是"| Fine["以 fine_speed_mps 再指点"]
    Outer -->|"否"| Cruise["以巡航速度再指点"]
    Fine --> Budget{"尝试次数与总时限尚有余量"}
    Cruise --> Budget
    Budget -->|"是"| Send
    Budget -->|"否"| Fail
```

流程图概括复核分支，精确条件见 `Mission.target`。同一位置样本只计一次，位置中断重置停稳计时。ACK 0、1、5 进入后续到点判断，其余结果立即失败。默认微调外圈为水平 2 m、高度 1.5 m，微调速度 0.5 m/s，最多 1 轮微调、总计 3 次指点。

### 5.3 单拍、定距与标识

单拍等待云台稳定后，再次核对到点内圈与速度。飞机漂移时复用当前航点预算重新到点。`action_id` 和 `capture_id` 由 `run_id` 与点位或航段上下文计算 UUIDv5，重试时保持身份。

定距拍照按连续有效位置的累计水平里程触发。航段开始前用命令 115 调整机体航向，要求航向误差不超过 3°并且云台稳定。单个航段同时最多等待一张成片，跨过多个未拍间隔时逐项记录 `MISSED`，航段结束时结算未完成拍摄。存在任何漏拍时，完成飞行收尾后运行进入 `FAILED`。

### 5.4 快照与重启恢复

每次事件在 Registry 锁内追加，使用 `run.tmp` 替换 `run.json`。快照保存任务包、状态、全部事件和已取回照片清单。服务启动扫描所有运行文件，为非终态运行按 `MEDIA_PENDING` 与已确认凭据补取原图，然后记录 `FAILED`，原因为进程在任务期间重启，`flight_result=UNKNOWN`。恢复期间保留设备忙状态。

源码依据见 [任务调度](pcb/mission.py)、[到点配置](pcb/arrival.py)、[运行快照与恢复](pcb/server.py)。

## 6. 飞控适配与仿真相机

### 6.1 MAVLink 控制与遥测

`Flight` 使用 pymavlink 连接 `tcp:<flight.host>:<flight.sitl_port>`，启用 MAVLink 2。默认本端 system/component 为 252/191，飞控目标 component 为 1。接收状态按目标 system 与 component 1 过滤，ACK 的接收方 ID 须为广播 0 或本端 ID。心跳中的 autopilot 必须为 ArduPilot 对应值 3。

| 阶段 | 报文与条件 | 默认等待或新鲜度 |
| --- | --- | --- |
| 建链 | 收到目标飞控心跳，定期发送 GCS 心跳 | 心跳最大年龄 8 s，发送周期 1 s |
| 请求消息 | 命令 511 设置 33、30、245、24 的间隔 | 分别为 200、100、250、500 ms |
| 模式及起飞 | 176 进入 GUIDED，400 解锁，22 起飞 | 模式 4 s、解锁 4 s，起飞至少 25 s并按高度扩展 |
| 指点 | 178 设置速度，COMMAND_INT 192 指点 | ACK 默认等待 1 s，到点总时限由距离和配置计算 |
| 高度编码 | 相对 Home 使用 frame 6，MSL 使用 frame 5 | 经纬度乘以 10⁷，保留整数 |
| 位置有效 | GLOBAL_POSITION_INT 与 GPS_RAW_INT 同时新鲜，GPS fix ≥ 3 | 位置 0.6 s，GPS 2 s |
| 姿态有效 | ATTITUDE 新鲜 | 0.35 s |
| RTL / LAND | 命令 20 / 21，等待模式、落地状态 1 和解除解锁 | 落地最多 180 s |

起飞结束同时要求高度误差不超过 0.5 m、垂直速度不超过 0.2 m/s。飞行状态、命令发送、ACK 和到点依据通过 `MavlinkLog` 关联到运行与动作。

`observe_sitl` 可通过 `udpin:127.0.0.1:<logging.sitl_telemetry_port>` 在空闲时旁路采集。Registry 存在活动任务时旁路停止记录，任务连接承担该时段记录。旁路连接只接收数据。

### 6.2 相机契约与仿真实现

`CameraPort` 定义异步 executor、设姿态、拍摄、曝光时间、原图获取与关闭接口。工厂按 `gimbal.mode` 选择 `CameraLink` 或 `C12Camera`。调度层依赖这一契约，具体通信和媒体读取由适配器负责。

仿真实现通过 `gimbal.python` 启动根目录 `payload.py`，使用标准输入输出的 JSON 行通信。子进程订阅 Gazebo joint state 和 camera topic，发布 yaw、pitch、roll 关节目标。真北 NED 方向先结合飞机姿态换算为机体目标，再由实际关节反馈反算验证。

| 项目 | 仿真相机行为 |
| --- | --- |
| 姿态输入 | 需要实时飞控姿态，`requires_attitude=true` |
| 停稳 | 姿态误差不超过 2°，关节消息年龄不超过 0.3 s，连续稳定 0.2 s |
| 竖直方向 | 朝向竖直时跳过无确定意义的 yaw 判断 |
| 快门后取帧 | 等待一张新 RGB8 图像，最多 1 s，要求紧密排列的三通道像素 |
| 成片 | Pillow 编码 JPEG，质量 90，临时文件替换后计算 SHA-256 |
| 媒体时机 | `deferred_media=false`，拍摄阶段即可得到图像 |

源码依据见 [飞控适配](pcb/flight.py)、[相机契约](pcb/camera_port.py)、[相机子进程适配](pcb/camera_simulation.py)、[Gazebo 相机](pcb/payload.py)。

## 7. C12 云台、动作槽、快门与媒体

### 7.1 进程协作与生产驱动扩展

`pcb_board.c12_board_agent.MissionDriver` 继承板端生产包的 `HardwareDriver`，由 `agent.main(driver_factory=...)` 注入原有生产 UDP 与 WSS 循环。生产源码位于板端 `/home/neardi/c12-platform/app/webcontrol`，仓库保存扩展补丁及对应 SHA-256 清单。

扩展接口提供姿态反馈、动作占用、发送前后 hook、只读探测、单次快门、成片确认与结果查询。原生产驱动负责 UDP 建链、TF 文件基线和成片确认，PCB 代理负责动作槽、停稳条件、持久凭据、FTP 以及日志证据。

### 7.2 角度与停稳

平台合同使用真北 yaw 与向下为正的 pitch。当前真实相机换算为 `device_yaw = wrap180(yaw_deg - north_offset_deg)`、`device_pitch = -pitch_deg`，保留两位小数，随后检查设备行程。默认 yaw 为 −90～90°，pitch 为 −90～0°。`north_offset_deg` 是现场安装方向标定值。

代理先调整 yaw，再调整 pitch，每轴默认限时 7 s。示例代理配置要求姿态最大年龄 0.3 s，在 0.55 s 窗口内至少 8 个样本，跨度至少 0.4 s，三轴漂移不超过 0.2°，目标轴误差不超过 1°。快门发出前再检查一次停稳。

绝对偏航报文模板为 `#TPUG6wGAY{angle}10`，俯仰使用已配置的绝对角模板，示例为 `#TPUG6wGAP{angle}10`。角度先乘以 100 取整，再按 16 位补码编码为四位十六进制，末尾追加 ASCII 字节和低 8 位的两位十六进制校验。

代理发送只读 `PALETTE_GET`，使 C12 将 GAC 姿态回报发送到本 UDP 端口。姿态过期时每秒重新探测。`check` 和 `acquire` 同时检查绝对俯仰模板、姿态新鲜度和当前动作占用。

### 7.3 Socket 合同与动作所有权

Socket 默认为 `/run/c12-platform/pcb-task.sock`，使用 Unix `SOCK_STREAM`。父目录禁止组和其他用户写入，Socket 权限为 0660。每个动作连接拥有自己的 owner 身份，持有动作槽期间手动控制返回 `device_busy` / 409。

| 操作 | 输入或用途 | 结果 |
| --- | --- | --- |
| `negotiate` | 无控制副作用的版本探测 | 当前支持版本 1 |
| `check` | 提交前检查代理可用性 | 模板、姿态与空闲检查 |
| `acquire` | `run_id` | 获得当前连接的动作槽 |
| `pose` | `action_id`、设备坐标目标 | 姿态动作与反馈 |
| `capture` | `capture_id` | 一次快门的发送记录 |
| `result` | `capture_id` | 等待 TF 成片确认，返回文件凭据 |
| `read_photo` | 已确认的 `capture_id` | JSON 元信息后直接跟随原图字节 |

请求为 UTF-8 JSON 行，换行前最多 8192 字节。响应为 `result` 或 `error` 包装，含换行最多 64 KiB。`read_photo` 响应 JSON 行之后紧跟 `size_bytes` 字节二进制，读取端按长度分帧，每块最多 64 KiB。

无版本请求保留兼容。新客户端先协商，旧代理返回已知的“未知 C12 操作”或“请先获取 C12 动作槽”时回退旧合同。未知的显式版本拒绝执行。

动作连接断开时取消姿态任务，等待已开始的成片确认结束后释放 owner。`read_photo` 使用独立连接读取持久凭据，无需持有动作槽。

### 7.4 单次快门、TF 确认与原图回传

```mermaid
sequenceDiagram
    participant M as Mission
    participant C as C12Camera
    participant A as 板端代理
    participant H as 生产驱动与C12
    participant F as FTP与本地文件
    M->>C: 打开相机与姿态请求
    C->>A: negotiate / acquire / pose
    A->>H: yaw、pitch 绝对角报文
    H-->>A: GAC 姿态反馈
    A-->>C: 停稳结果
    M->>C: capture_id 拍摄
    C->>A: capture
    A->>A: 二次检查停稳
    A->>H: capture_once，一次快门
    A-->>C: 快门发送结果
    C->>A: result
    H-->>A: TF 新文件确认
    A->>F: 原子写入成片凭据
    A-->>C: filename / size_bytes
    C-->>M: PHOTO_CONFIRMED / MEDIA_PENDING
    M->>M: 完成飞行收尾
    M->>C: fetch_photos
    C->>A: 独立连接 read_photo
    A->>F: FTP RETR 已确认文件
    F-->>A: JPEG 字节
    A-->>C: JSON 行与定长 JPEG
    C->>F: 长度、JPEG 检查、SHA-256 与原子落盘
    C-->>M: PHOTO 或 MEDIA_FAILED
```

同一个 owner 会话内，重复 `capture_id` 返回已缓存的发送结果。发送状态不确定时拒绝再次触发快门。会话内的快门缓存随 owner 释放而清理，跨进程保留的是已确认成片凭据。

凭据位于 `/home/neardi/c12-platform/state/pcb-photo-receipts`，按 capture ID 保存 `filename` 与 `size_bytes`，通过临时文件替换。`result` 必须取得生产驱动的 `confirmed` 状态才写凭据。

FTP 固定连接 `192.168.144.108:2121`，匿名登录、二进制模式，只允许 `/photo/vis_<17位数字>.jpg`。PASV 使用返回端口，主机仍固定为相机地址。下载必须读满预期字节、检查后续 EOF 和 226 完成回复，默认整体限时 10 s，上限 16 MiB。

调度器在飞行收尾后读取原图，默认最多 2 次尝试、总等待 180 s、单次 Socket 操作 12 s。重取只读取已有成片。接收端核对回执文件名和大小、完整字节数、JPEG 首尾标记，再计算 SHA-256 并原子落盘。

曝光时间使用快门请求与回复的时间中点估算，往返超过 0.6 s 时放弃该估算。相机返回的 `captured_at` 独立保留。曝光位置从缓存位置中匹配，时间误差要求不超过 0.3 s。

源码依据见 [C12 适配器](pcb/c12.py)、[Socket 协议](pcb/c12_task_protocol.py)、[板端代理](pcb_board/c12_board_agent.py)、[FTP](pcb_board/c12_ftp.py)、[代理配置示例](c12-agent.example.json)、[生产补丁清单](production-patches/manifest.json)。

## 8. NJ535S、J14 与 VKFly 遥测

### 8.1 快照与被动归档

调度器连接 `/run/j14-gpio/control.sock`，使用 Unix `SOCK_SEQPACKET`。状态请求发送 `status`，每包最多接收 64 KiB，截断包直接判无效。回复须为 `ok=true`、`service=j14-gpio`，且包含 `latest` 对象。

仅接纳 system 1 / component 1 的状态。每条消息根据 `rx_monotonic_ns` 单独判断年龄，默认 3 s，未来单调时间戳拒绝。`connected` 要求 `rx_mode=sampling` 且 HEARTBEAT 新鲜。过期字段置空，未知电量保留空值，VKFly 电池电压按厂家厘伏除以 100 换算。该单调时间比较要求 Socket 客户端和 J14 服务位于同一主机。

日志通过另一个连接发送 `watch` 被动订阅，读等待 0.5 s，断线后约 1 s 重连。`COMMAND_ACK`、`COMMAND_LONG`、`COMMAND_INT`、`MISSION_ACK`、`MISSION_ITEM_REACHED`、`PARAM_VALUE`、`STATUSTEXT` 逐条保存。心跳模式、GPS fix 和当前航点变化也逐条保存，其余按配置窗口聚合。

J14 记录以 `source=j14` 归档，原始十六进制转成 `raw_b64`，根据接收单调时间估计发生时刻。该来源当前未绑定 `execution_id`，查询时使用设备与时间范围。

### 8.2 组帧、解码与完整性

```mermaid
flowchart LR
    UART["J14 接收字节流"] --> Frame["MAVLink 2 组帧"]
    Frame --> CRC{"长度与 CRC"}
    CRC -->|"通过"| Table{"字段表已定义"}
    Table -->|"是"| Decode["小端字段解码与扩展字段补零"]
    Table -->|"53031"| Unknown["CRC_EXTRA 39 校验 / PENDING_DECODE"]
    CRC -->|"失败"| Diagnostic["保留候选原帧与诊断"]
    Diagnostic --> Resync["扫描前移一字节再同步"]
    Resync --> Frame
    Decode --> Watch["status / watch"]
    Unknown --> Watch
    Diagnostic --> Watch
    Watch --> Snapshot["真实飞控快照"]
    Watch --> Archive["事件、窗口与原帧归档"]
```

解码器识别 `0xfd` 起始的 MAVLink 2，头部 10 字节，随后为 payload、2 字节 CRC，以及可选 13 字节签名。字段表来自 minimal、standard、common 与 VKFly 方言，来源文件哈希记于清单。CRC 错误保留完整候选帧用于诊断，再移动一字节重新找帧头。

消息 53031 使用实测 `CRC_EXTRA=39`，字段语义标为 `UNKNOWN_53031` / `PENDING_DECODE`。签名字节保留，`signature_verified=false`，当前实现未进行签名验证。`check_status` 记录组帧与 CRC 检查结果。

`production-patches/j14_service.py.patch` 使服务将诊断帧也广播给 watch。部署时需同时安装 `j14_frames.py` 与 `j14_messages.json`，外部 `j14_telemetry_rx` 继续提供基础接收能力。

源码依据见 [J14 快照](pcb/j14.py)、[J14 日志](pcb/j14_logging.py)、[组帧解码](pcb_board/j14_frames.py)、[字段表](pcb_board/j14_messages.json)、[J14 补丁清单](production-patches/j14-manifest.json)。

### 8.3 观测页固定查询与电机自检

当前未提交代码新增 `POST /flight-command`。Registry 持锁检查无活动任务后调用 J14，模块内用独立锁限制同一时刻一个指令。指令按固定白名单校验，请求经 SEQPACKET Socket 传给扩展后的 J14 服务，等待最多 5 s。查询只接收 `command` 字段。

| command | 请求字段与 MAVLink | 回执匹配 |
| --- | --- | --- |
| `read-system-id` | PARAM_REQUEST_READ 20，参数 MAV_SYS_ID | PARAM_VALUE，参数类型和编号范围匹配 |
| `read-version` | COMMAND_LONG 76，命令 512，请求消息 53006 | VK_COMP_VERSION，comp_id=1 |
| `read-home` | COMMAND_LONG 76，命令 512，请求消息 242 | HOME_POSITION |
| `motor-test` | `motor` 为整数 1～4，`confirmed=true`，默认命令 209，可选 `motor_command=209/310` | 对应命令编号的 COMMAND_ACK |

209 自检固定参数为 `[motor, 0, 0, 1, 1, 0, 0]`，页面默认 209，显示单电机、0% 油门、1 s。310 保留厂家怠速编码的对照选项。页面要求选择电机并在弹窗确认，调度器再次要求新鲜心跳且未解锁。J14 服务补丁还检查 2 s 内心跳、未解锁、无 pending 查询及两次尝试至少间隔 2 s。该模块以 system/component 255/190 发包，目标为 1/1。版本和 HOME 查询同时识别对应失败 ACK。

2026-12-11 现场确认 209 的四个电机自检行为通过，电机范围修正和默认编号已部署。本轮查询回包、现场动作、原始 ACK 样本和检查结果见实验记录。[PCB 调度程序下发飞控指令实验记录](../../../资料/修改报告/03_联调与验收记录/20_PCB调度程序下发飞控指令实验记录_20261211.md)

PCB 记录 `DASHBOARD_COMMAND` 与 `DASHBOARD_COMMAND_RESULT`，板端服务回执包含线级发送确认和响应延迟等字段。部署需同时安装 `j14_service.py.patch`、`gpio_transport.py.patch` 和共享的 `j14_commands.py`，使服务导入路径能够找到固定指令模块。GPIO 扩展复用原逐位发包逻辑，提供通用帧发送入口，发包完成后恢复引脚方向。此节描述当前工作区代码，安装版本和物理回执需按现场服务核对。

源码依据见 [固定指令合同](pcb/j14_commands.py)、[J14 调用](pcb/j14.py)、[任务互斥](pcb/server.py)、[J14 服务扩展](production-patches/j14_service.py.patch)。

## 9. 日志采集、窗口与动作证据

### 9.1 记录身份与处理流水

```mermaid
flowchart TB
    Sources["mission / flight / c12 / j14"] --> Record["原始字节、收发方向、动作上下文"]
    Record --> Queue["有界队列 4096"]
    Queue --> Kind{"记录策略"}
    Kind -->|"命令、回包、变化、动作证据"| Exact["逐条保存"]
    Kind -->|"周期遥测与诊断"| Window["固定窗口选最新样本并计数"]
    Exact --> Writer["后台分配 session / seq，绑定证据引用"]
    Window --> Writer
    Writer --> Batch["tmp / flush / fsync / replace JSON"]
    Batch --> Spool["调度器与代理各自缓存"]
    Writer --> Observer["任务相关 NDJSON 滚动副本"]
    Spool --> Upload["独立上传线程"]
    Upload --> Prime["Prime"] --> API["天枢校验"] --> MQ["RocketMQ"] --> DB["MySQL 幂等归档"]
```

每个日志生产进程启动生成新的 `session_id`。记录包含 `utc_time`、会话内毫秒数 `monotonic_time`、`clock_status`、`source`、`kind`、`direction`、结构化 `data`，有原始帧时保存 `raw_b64`。任务与动作可带 `execution_id`、`action_id`、`run_event_id`、`related_records`。批次顶层为 `schema_version=1`、`batch_id`、`device_id`、`session_id`、`records`，会话身份由批次携带。

`seq` 在后台持久化时分配，按已归档记录递增。窗口内未选中的普通样本合并进计数。引用对象在证据写盘后补齐身份，跨记录引用使用设备、会话与序号。服务端据此按会话顺序回放、查询证据，并将快照事件与归档事件按 `run_event_id` 去重。

| 来源或类型 | 保存内容与策略 |
| --- | --- |
| 任务 HTTP、状态与动作 | 接包、生命周期、快门意图、异常、原图结果等事件，带运行关联 |
| 飞控控制与 ACK | 原始发包、回包及解析字段，动作需要的遥测帧作为独立证据 |
| C12 控制 | 发送 hook 保存 `COMMAND_FRAME` / `SHUTTER_FRAME` 原字节 |
| C12 接收 | GAC 周期姿态走窗口，有效其他应答逐条 `REPLY_FRAME`，未知或坏帧走诊断 |
| C12 动作证据 | `POSE_EVIDENCE` 复用同帧引用，`POSE_STABLE_FRAME`、快门记录关联实际姿态 |
| J14 | 命令、应答、状态变化逐条，普通遥测分组聚合，解码失败保存诊断 |
| `LOG_DROPPED` | 队列丢失、空间回收、上传拒收等明确缺失原因与范围 |
| `LOG_STATUS` | 缓存、上传、拒收及积压状态，每 30 s |

### 9.2 固定窗口规则

空闲默认窗口为 5000 ms，调度器任务活动期间或记录带 execution_id 时默认 1000 ms。普通遥测和诊断窗口输出再按 2000 ms 或 batch_size 聚合，事件和动作证据随写入轮次落盘。窗口按会话单调时间原点划分左闭右开区间。`logging.message_windows_ms` 可按消息类型覆盖，范围 100～10000 ms。分组包含来源、方向、具体消息组、运行 ID、窗口宽度与开始时刻，消息组进一步区分 system/component、消息 ID、GPS 实例、peer 等。

每组保留 `monotonic_time` 最大的原始样本，同一时间戳保留最后到达者。`count` 累计该组窗口中的有效样本数。空窗口无记录。输出附带 `window_start_ms`、`window_end_ms`、`count`、`aggregation_version=1`、`strategy=latest`、`raw_sample_count`。

参与到点或云台停稳判断的帧通过独立证据保留。多个动作可指向同一帧，引用在落盘后指向同一个序号。周期遥测回放可还原保留样本与窗口数量，窗口中其他采样值通过聚合规则舍弃。

### 9.3 队列、文件与观测副本

队列默认最多 4096 项。队满时，新增关键记录优先淘汰可聚合项。队列全部为关键项时仍可能丢弃新关键项，后台汇总类型、计数和时间写 `LOG_DROPPED`。业务调用通过入队与后台写盘解耦。

后台约每 0.2 s 处理队列，批次最多 100 条。文件按事件、普通遥测、状态分别组织，命名为 `{epoch_ms}-{priority}-{uuid}.json`，优先级分别为 0、1、2。落盘执行临时文件、flush、fsync 与原子替换，写盘失败保留未提交记录并回退未提交序号，后续重试。启动清理临时文件、重建批次索引，新进程继续上传旧会话批次。

`ObserverSink` 在记录持久化后，将有 `execution_id` 且 `source != mission` 的行写入 `observer.ndjson`。单文件默认 8 MiB，轮换为 `observer.previous.ndjson`，只保留两份滚动文件。该副本服务近期任务观测，长期完整归档使用天枢批次与原帧导出。

源码依据见 [日志主流程](pcb/pcb_log.py)、[窗口采样](pcb/log_sampling.py)、[观测副本](pcb/observer_sink.py)、[飞控证据](pcb/flight.py)、[C12 原始报文](pcb_board/c12_board_agent.py)。

## 10. 缓存积压、配额、上传与 ACK

### 10.1 空间与优先保留

默认 `max_spool_bytes=1073741824`，即 1 GiB。达到 80% 后，新增诊断省略原始帧，保留计数并累计 `raw_samples_omitted`。超过配额时只回收 priority 1、且全部由无动作与无证据关联的遥测或诊断构成的批次，跳过当前上传批次。

回收前先持久化 `LOG_DROPPED`，记下原会话、序号范围、发生时间范围、数量与 `reason=spool_telemetry_limit`，随后删除目标批次。事件、动作证据、状态和 `.rejected` 文件持续保留。1 GiB 因而是普通遥测回收阈值，事件或拒收持续增长时目录可超过该值。

### 10.2 Prime 上传与确认

代理经板内套接字提交日志组，调度器检查设备编号并复用 Prime 数据连接。两个生产者共用一个在途上传位置，同会话按最多 32 批、约 192 KiB 合组，首批可单独发送。天枢验证设备和组内字段，RocketMQ 同步刷盘确认后返回逐批 ACK。板端核对所有身份和条数后删除该组。断线、超时、应答缺失或错误时按原批次退避重传。

天枢消费组 tianshu-pcb-log-archive 以两个线程消费 PCB_LOG_BATCH，事务归档失败会触发重试，重试耗尽后进入死信。设备绑定查询失败时 API 返回失败，板端继续缓存。

### 兼容 HTTP 上传状态机

```mermaid
stateDiagram-v2
    [*] --> Pending
    Pending --> Sending: 选取一个批次
    Sending --> Deleted: ACK 四项匹配
    Sending --> Backoff: 网络失败、超时、认证或服务异常
    Sending --> Backoff: ACK 不匹配
    Backoff --> Sending: 1 至 60 秒退避后重试原文
    Sending --> Rejected: HTTP 400 / 409 / 413 / 422
    Rejected --> [*]: 保留 rejected 与缺失报告
    Deleted --> [*]: 删除已确认的原批次
```

上传线程使用 `http.client` 复用连接，同时最多一个在途批次，默认超时 5 s。请求正文直接读取磁盘原始批次字节，发送 `X-Device-Id` 与 `X-Device-Token`。认证用的设备档案 UUID 来自 `logging.auth_device_id`，批次正文中的 `device_id` 使用设备编号。

成功回复必须同时匹配 `batch_id`、`device_id`、`session_id`、`accepted_count` 才删除文件。网络失败、超时、401、403、5xx 或不匹配 ACK 按 1～60 s 指数退避。新日志入队可唤醒线程，但不能提前结束既定失败退避。

400、409、413、422 将原批次改名 `.rejected`，记录 `reason=upload_rejected`，等待人工查明格式、冲突或大小问题。这些文件保留原文并占用空间，当前实现不自动再次上传或清理。

### 10.3 积压状态与操作语义

| 字段或操作 | 实际含义 |
| --- | --- |
| `producer` | 缓存绝对路径，用于区分调度器和 C12 代理 |
| `pending_batches` | 等待上传的普通批次数，排除状态批次 |
| `pending_bytes` | JSON 缓存总字节数，包含状态批次 |
| `rejected_bytes` | 拒收文件单列的字节数 |
| `first_time`、`last_time` | 从批次文件边界取出的积压时间估计值 |
| `status.snapshot` | 本地最新状态，离线上传失败时仍可读取 |
| 清空 `upload_url` | 关闭上传，采集与落盘继续运行 |
| `PCB_LOG_DISABLED=1` | 调度器入口关闭其日志组件 |
| 停止某个进程或调整其 logging | 影响该生产者，代理日志需单独管理 |

`LOG_STATUS` 默认每 30 s 生成，优先发送，也写入 `status.snapshot`。`first_time` 与 `last_time` 使用批次文件边界估算，排查具体丢失区间时读取对应 `LOG_DROPPED` 和原批次。

历史积压清空由运维操作执行，当前 HTTP 接口未提供清空命令。清理前先识别两个日志生产者，暂停相应写入和上传，再处理指定目录中的历史批次及拒收文件，最后恢复目标服务。一次性的历史丢弃决定只作用于该次运维范围。

源码依据见 [缓存与状态](pcb/pcb_log.py)、[上传与确认](pcb/log_upload.py)、[日志开关入口](pcb/server.py)、[代理日志初始化](pcb_board/c12_board_agent.py)。

## 11. 天枢 API 与 Web 对接

### 11.1 航线编译和任务派发

`PcbMissionPack` 将冻结航线编译成版本 1 任务包，航点编号使用 P1、P2 等顺序 ID。平台 `RETURN_HOME / HOVER / LAND` 分别映射为 `RTL / HOLD / LAND`。平台 yaw 偏移叠加航段航向后归一化为真北角，编辑器向上为正的 pitch 取负，当前编译高度为 `HOME_RELATIVE`、2～50 m。定距动作继承航段起点姿态。

`PcbTaskDispatch` 由 `tianshu.pcb-sim.url` 等配置启用，仅匹配配置的 SIM 设备编号和平台执行模式 `REAL`。平台执行模式字段与 PCB 的 `flight.mode` 分别控制平台派发入口和底层飞行适配，配置时需分别核对。

```mermaid
flowchart TD
    Freeze["平台冻结航线与执行参数"] --> Pack["PcbMissionPack 编译"]
    Pack --> Reserved["pcb_sim_runs RESERVED"]
    Reserved --> Pending["确认派发后 PENDING"]
    Pending --> Submit["POST /runs，重复提交保持 run_id"]
    Submit --> Poll["每 1500 ms 调度一轮，GET 运行快照"]
    Poll --> Terminal{"PCB 进入终态"}
    Terminal -->|"否"| Poll
    Terminal -->|"是，有照片"| Archiving["平台 ARCHIVING"]
    Terminal -->|"是，无照片"| EndState["平台写入对应终态"]
    Archiving --> Verify["逐张下载，校验大小与 SHA-256"]
    Verify --> Store["对象存储与 TaskPhoto READY"]
    Store --> Done["archived=true，平台恢复 PCB 终态"]
    Verify -->|"失败"| Retry["保留 ARCHIVING 与 archive_error"]
    Store -->|"失败"| Retry
    Retry --> Archiving
```

派发器每轮最多处理 30 个活动运行。HTTP 连接超时 2 s，请求超时 4 s。PENDING 使用 POST，其余活动态使用 GET。400、404、409 结束该运行，网络错误、503 等留待后续轮询重试。相同任务的幂等提交处理响应丢失后的重试。

有成片的终态先进入 `ARCHIVING`。每张照片校验 PCB 声明的大小和 SHA-256 后存入对象存储，再更新任务照片状态。已为 READY 的 TaskPhoto 跳过重复对象写入，当前派发器仍会先下载和校验该照片。归档失败时保存 `archive_error` 并继续轮询重试。对外核查应同时读取 PCB 状态、平台状态及 `archived`。

### 11.2 兼容 HTTP 日志接收、查询与数据库

| 接口 | 认证和参数 | 用途 |
| --- | --- | --- |
| `POST /api/v1/device/pcb-log-batches` | `X-Device-Id` 为档案 UUID，`X-Device-Token` 为设备凭据 | 上传原批次，直接返回 ACK JSON |
| `GET /api/v1/customer/drone-tasks/runs/{id}/pcb-logs` | 客户登录，运行权限，`after / limit` | 按运行查询，第一页附快照事件 |
| `GET /api/v1/customer/pcb-logs` | 客户登录，`deviceNo / from / to` | 按设备时间查日志与 J14 原帧 |
| `GET /api/v1/customer/pcb-logs/status` | 客户登录，`deviceNo` | 获取各 producer 的最新上传状态 |
| `GET /api/v1/customer/pcb-logs/record` | 客户登录，`deviceNo / sessionId / seq` | 获取跨批次关联证据 |

设备上传每批最多 1 MiB、1～100 条记录，正文设备编号须与认证设备 serialNo 匹配，设备需归属租户。设备上传 ACK 直接包含确认字段，客户查询接口使用 `ApiResponse`。两类请求分别使用设备凭据与用户登录权限。

`pcb_log_batches` 以设备 UUID、会话和批次为主键，`pcb_log_records` 以设备 UUID、会话和序号唯一。接收在数据库事务内完成，同身份同内容可幂等重传，内容冲突返回 409，首次接收时间保留。记录同时保存发生时间与接收时间，查询按租户隔离。

设备查询支持 `source / direction / messageId / instance / kind / checkStatus`，时段为左闭右开的 `[from,to)`，最长 31 天。分页 `limit` 为 1～200，`after` 使用数据库行 ID。状态查询取最近 200 条 LOG_STATUS，再按 producer 选最新。

相关表及索引来自 `V20261204001__pcb_sim_runs.sql`、`V20261209001__pcb_log_archive.sql`、`V20261211002__index_pcb_log_status.sql`。

### 11.3 Web 时间线、趋势与导出

客户系统 `RunProcessLog` 对 SIM 设备且执行模式为 REAL 的运行使用 `PcbLogDialog`。对话框合并任务快照事件和归档日志，用 `run_event_id` 去重。同会话按单调时间与序号组织，跨会话使用 UTC。

日志界面提供事件、采样、诊断视图和来源、方向、消息、实例、检查状态筛选。设备范围提供近 1 小时、24 小时、7 天入口，积压状态每 15 s 刷新。动作可打开 `related_records` 指向的原帧。`PcbTelemetryTrend` 按来源、方向、system/component、peer、消息及实例分组，空窗和新会话形成断点。

导出按当前查询范围继续取分页，最多 1000 页，达到分页上限且仍有更多数据时提示缩小范围。随后补取关联证据，ZIP 内含 `timeline.jsonl`、`records.jsonl`、`manifest.json` 与 `raw/<session>-<seq>.bin`。manifest 记录名称、导出时间、时间线数量、pending 状态和缺失证据。导出的原字节对应已保留记录，周期遥测的采样规则见第 9 节。

跨仓库源码位置见第 19 节。

## 12. 本机观测台

### 12.1 数据路径与接口

观测台监听 `127.0.0.1:5196`，入口为根目录 `dashboard.py`，实现为 `tools/dashboard.py`。默认 SSH 目标为 `c12-board`，配置为当前用户 `~/.ssh/c12/config`。`--data`、`--config` 可直接读取本地实例。

```mermaid
flowchart LR
    Browser["浏览器 127.0.0.1:5196"] --> Dash["tools.dashboard"]
    Dash -->|"运行、照片、配置、trace、服务状态"| SSH["按请求 SSH"]
    SSH --> Bundle["远端执行随请求发送的标准库工具"]
    Bundle --> Files["run.json / JPEG / NDJSON / config / systemd"]
    Dash -->|"telemetry 与 flight-command"| Tunnel["常驻本机 19491 转发"]
    Tunnel --> HTTP["板端 127.0.0.1:9491"]
    HTTP --> J14["J14 Socket"]
```

远端 profile 当前为 c12，配置目录 `/home/neardi/pcb-sim`，运行目录 `runs-c12`。观测台通过 SSH 标准输入发送数据处理器、共用配置模型和默认值组成的 bundle，板端只需 Python 标准库即可执行读取逻辑。

| 本机接口 | 内容 |
| --- | --- |
| `GET /api/dashboard` | 实例列表及 CSRF token |
| `GET /api/runs`、`/api/run` | 运行列表与指定运行详情 |
| `GET /api/photo` | 已确认本地成片的 JPEG |
| `GET /api/config` | 有效配置、可编辑能力与 revision |
| `GET /api/trace` | 近期任务报文滚动记录，游标分页 |
| `GET /api/service`、`/api/status` | 筛选后的服务日志、板端模块状态与缓存状态 |
| `GET /api/telemetry` | 经常驻隧道读取真实 J14 遥测 |
| `POST /api/config` | revision 与数值 changes，逐文件原子替换 |
| `POST /api/flight-command` | 固定 J14 查询或已确认电机自检，见第 8.3 节 |

远端请求最多 4 个并发槽。普通读取超时一般为 12 s、最多尝试 2 次，配置保存只执行一次。照片读取允许 90 s，通过 `JPG\n` 标记加二进制 stdout 返回，本机直接响应 `image/jpeg`，使用私有缓存。画廊按 12 张分批懒加载，加载失败显示重试入口。

### 12.2 常驻 SSH 遥测隧道

`TelemetryTunnel` 将本机 `127.0.0.1:19491` 转发到板端调度器端口。启动先检查本机端口可绑定，经 SSH 读取板端端口、任务令牌和飞行模式，在 15 s 内通过认证的 `/telemetry` 请求验证转发可用。令牌仅在观测台服务内部使用。

SSH 子进程标准输入与父进程生命周期绑定。连接失败时清除 ready、关闭旧进程，并按 1～30 s 退避重连。读取超时 5 s，结果附 `task_flight_mode` 与 `observer_transport_s`。浏览器真实飞控页每秒请求一次并避免重叠，主运行页约 3 s、板端状态约 15 s 更新。

### 12.3 参数保存与访问边界

Host 只接受本机 127.0.0.1 或 localhost 及指定端口。页面使用 CSP 与 nosniff。POST 要求 Origin 与页面一致，并验证 `X-PCB-Dashboard` 随机 CSRF token，正文最多 16 KiB。

参数仅允许界面开放的数值字段。current 的 revision 覆盖主文件及同目录日志文件的原始字节，混合修改先校验再准备两个临时文件，替换失败时回滚已写的文件，远端以 Linux flock 防并发保存，使用共用模型验证范围与交叉关系，再 fsync、原子替换并保留文件权限。参数在调度器下次启动时读取，保存操作只改配置文件。

### 12.4 页面数据覆盖

板端状态包括 systemd MainPID、NRestarts、源码摘要 code_id、Python 与 pymavlink、SITL TCP、任务 Socket、`/device` 及调度器/代理两个 `status.snapshot`。服务日志仅取最近 150 条并筛选 POST、异常等内容，完整 journal 通过 systemd 查询。

trace 读取调度器缓存下两份滚动 NDJSON，每页最多 300 条，游标使用时间与序号。当前未合并代理独立缓存。照片画廊读取已进入运行 photos 清单的成片，待取回媒体仍在事件时间线中显示。另有 `observer.py` 提供默认 9492 的简易只读观测页，所有 POST 返回 405。

源码依据见 [观测台服务](tools/dashboard.py)、[远端数据处理](tools/observer_data.py)、[常驻隧道](tools/ssh_tunnel.py)、[页面](tools/observer/dashboard.html)、[页面逻辑](tools/observer/dashboard.js)、[只读观测页](tools/observer.py)。

## 13. 配置、默认值与调参

### 13.1 加载顺序和路径

[飞行与调度默认配置](pcb/defaults.json) 和 [日志默认配置](pcb/logging.json) 同级存放。每项的 `_说明_字段名` 标注中文用途、单位和允许值。`[` 与 `]` 包含端点，`(` 与 `)` 排除端点。程序读取时剥离说明字段。数值约束和跨字段检查由调度器、观测台共用。

现场 `config.json` 递归覆盖默认值。兼容旧 `logging` 小节，随后读取同目录 `logging.json` 的顶层字段，按字段覆盖旧值，消息窗口映射整体替换。日志文件可省略或使用空对象。命令行覆盖设备、端口等参数后执行校验。观测页将日志修改写入现场 `logging.json`，其他字段写入主文件。升级时同步更新调度器、代理的两个包内 JSON 和观测台，保留现场覆盖文件。重启对应进程应用修改。

`service.data`、`service.token_file`、`flight.runtime_file`、`flight.j14.socket`、`logging.spool`、`logging.device_token_file`、`gimbal.c12.socket` 的相对路径以配置文件目录为基准。命令行显式路径以启动工作目录为基准。仿真配置从 runtime 选取车辆，SITL 任务端口须等于车辆 runtime 的 sitl_port 加 1，设备使用 SIM 编号，仿真 topic 与前缀须匹配车辆。

| 配置组 | 重要默认值 | 调整时核对 |
| --- | --- | --- |
| `service` | host 127.0.0.1，port 9491，data runs，token_file token | 任务客户端、隧道、令牌文件和设备编号 |
| `flight` | mode simulation，host 127.0.0.1，sitl_port 5763，source 252/191 | runtime、隧道 A/B、ACK 接收方 |
| `flight.j14` | enabled false，request_timeout 2 s，max_age 3 s | J14 服务与同机单调时钟 |
| `flight.timing` | 心跳 1 s，位置 0.6 s，GPS 2 s，姿态 0.35 s，ACK 1 s | 遥测频率与到点判定 |
| `arrival` | 内圈 0.5/0.5 m，速度 0.3/0.2 m/s，稳定 1 s | 新鲜样本、外圈和时间预算 |
| `arrival` 微调 | 外圈 2/1.5 m，速度 0.5 m/s，微调 1 次，总尝试 3 次 | 内外圈交叉校验 |
| `gimbal` | mode simulation，python /usr/bin/python3 | Gazebo Python 绑定或真实 C12 Socket |
| `gimbal.c12` | north_offset 0°，行程 yaw ±90°、pitch −90～0° | 安装标定与目标可达性 |
| `gimbal.c12` 时限 | request 12 s，confirmation 15 s，capture 180 s，pose 16 s | 代理每轴时限、TF 确认与下载预算 |
| `gimbal.c12` 媒体 | 最大 16 MiB，download_attempts 2，曝光往返阈值 0.6 s | 下载重取和曝光时间质量 |
| `logging` 容量 | queue 4096，spool 1 GiB，batch 100，observer 8 MiB | 两个生产者分别配置 |
| `logging` 上传 | HTTP 超时 5 s，重试退避 1～60 s，状态间隔 30 s | HTTP 兼容上传使用设备档案 UUID 与令牌文件 |
| `logging` Prime | 单组最多 32 批、196608 B，通道等待 5 s，回执等待 90 s | 字节预算限制追加的批次，首批允许独立发送 |
| `logging` 板内转发 | 请求读取 5 s，代理回执等待 200 s | `log_socket` 优先，调度器兼容 `prime.json` 的同名字段。代理等待时间需考虑两个生产者排队 |
| `logging` 采样 | idle_window_ms 5000，window_ms 1000，flush_ms 2000 | 事件逐条、普通遥测分组窗口 |
| `mission` | pose_request 2 s，segment_pose 12 s，曝光位置误差 0.3 s，首次位置 3 s | 相机响应与位置采样 |
| `mission` 指点 | review_min 5 s，target_min 20 s，ACK复核 1 s | 航段距离与到点总预算 |
| `max_waypoints` | 100 | 平台编译与 PCB 校验同步 |

完整字段以默认文件和 `config_model.py` 为准。修改新鲜度时同时检查消息间隔、稳定窗口和等待时限，避免稳定窗口长于可用新鲜样本范围。

### 13.2 代理独立配置

板端代理配置为 `/etc/c12-platform/pcb-task.json`，通过 `PCB_C12_AGENT_CONFIG` 读取。独立配置包括 Socket、receipt 目录、俯仰模板、行程、停稳窗口、单轴时限、FTP 时限和 logging。其 logging 的 `device_id` 必须显式填写，路径使用绝对路径。启用日志后代理读取 `/etc/c12-platform/logging.json` 的覆盖项。两个生产者各自使用独占缓存目录。调度器 logging 的设备编号由 `service.device_id` 推导。

源码依据见 [飞行默认值](pcb/defaults.json)、[日志默认值](pcb/logging.json)、[配置模型](pcb/config_model.py)、[配置加载](pcb/configuration.py)、[代理示例](c12-agent.example.json)。

## 14. 部署、目录、服务与网络

### 14.1 代码与运行目录

| 所在位置 | 路径或服务 | 用途 |
| --- | --- | --- |
| 本机 PCB 独立仓库 | `C:/workspace/wmf_wksc/apexnova-pcb-link` | PCB 源码、本文及补丁版本管理 |
| 工作区容器 | `C:/workspace/wmf_wksc/StageRobot` | 公共资料、本机部署文件和独立 API/Web 项目 |
| 板端调度器 | `/home/neardi/pcb-sim` | venv、config.json、token、程序包 |
| 调度运行目录 | `/home/neardi/pcb-sim/runs-c12/<run_id>` | run.json 与 JPEG |
| 调度器缓存 | `/home/neardi/pcb-sim/pcb-logs` | 日志批次、NDJSON、status.snapshot |
| 生产 C12 源码 | `/home/neardi/c12-platform/app/webcontrol` | 外部生产驱动和板端服务 |
| PCB 代理扩展 | `/opt/apexnova/pcb-c12` | pcb、pcb_board 与兼容入口 |
| 代理配置 | `/etc/c12-platform/pcb-task.json` | PCB_C12_AGENT_CONFIG 指向此文件 |
| 代理缓存和凭据 | `/home/neardi/c12-platform/state/pcb-logs`、`pcb-photo-receipts` | 独立日志和已确认媒体凭据 |
| 调度 systemd | `apexnova-pcb-scheduler.service` | 板端任务服务 |
| C12 systemd | `c12-platform-board-agent.service` | 原生产进程与 PCB 动作代理 |
| J14 systemd | `j14-gpio.service` | 硬件采集、status、watch |

此表为 2026-12-10 部署方案与本机脚本采用的布局。核查运行版本时读取 systemd ExecStart、WorkingDirectory、环境变量和 code_id，再与当前源码核对。

### 14.2 当前混合部署拓扑

```mermaid
flowchart LR
    subgraph Win["开发机 Windows"]
        UI["观测台 5196"]
        E["本机转发 19491"]
    end
    subgraph WSL["开发机 WSL Ubuntu"]
        A["A 监听 127.0.0.1:5763"]
        C["C 监听 172.18.0.1:9491"]
        API["天枢 API 主机端口 8080"]
        Web["天枢 Web 5173 / 5174"]
    end
    subgraph Server["仿真服务器 192.168.1.44"]
        SITL["apexnova-drone-sim 动态容器 IP:5763"]
    end
    subgraph Board["C12 板端"]
        B["B 监听 127.0.0.1:5763"]
        PCB["调度器 127.0.0.1:9491"]
        D["D 监听 127.0.0.1:18080"]
        Agent["C12 Unix Socket / 代理"]
        J14["J14 Unix Socket"]
    end
    A -->|"SSH L"| SITL
    B -->|"SSH R"| A
    PCB -->|"任务飞控"| B
    API --> C
    C -->|"SSH L"| PCB
    PCB -->|"日志 POST"| D
    Agent -->|"日志 POST"| D
    D -->|"SSH R"| API
    UI --> E
    E -->|"独立 SSH L"| PCB
    PCB --> Agent
    PCB --> J14
    Web --> API
```

| 链路 | 本端监听与目标 | 作用 |
| --- | --- | --- |
| A | WSL `127.0.0.1:5763` → 仿真容器动态 IP 的 5763 | 开发机接入服务器 SITL |
| B | 板端 `127.0.0.1:5763` → WSL `127.0.0.1:5763` | 板端调度器接入 SITL |
| C | WSL `172.18.0.1:9491` → 板端 `127.0.0.1:9491` | 本机天枢 API 调用 PCB |
| D | 板端 `127.0.0.1:18080` → WSL `127.0.0.1:8080` | 两个生产者上传日志 |
| E | Windows `127.0.0.1:19491` → 板端调度器端口 | 本机观测台的遥测与固定指令 |

本机辅助脚本为 `StageRobot/.local/pcb-migrate/tunnels-wsl.sh`，A 建链时查询 Docker 容器 IP。B/C/D 使用 WSL 专用隧道密钥，普通板端登录密钥受端口转发限制。E 由观测台管理，可通过 `--tunnel-identity` 指定专用密钥。IP 和端口属于该现场配置，迁移时依据实际网络修改。

本机 API/Web 运行于 WSL Docker，API 容器为 `stagebot-tianshu-api-1`，Web 容器为 `stagebot-tianshu-web-1`。总部端 5173，客户系统 5174。API 源码从 Windows `/source` 复制到独立运行卷后启动，源码更新与服务运行版本分别核对。

### 14.3 安装入口与生产补丁

`install.sh` 面向既有 ArduPilot SITL、Gazebo Harmonic 和 Docker 仿真环境，默认部署到 `/srv/apexnova/drone-sim`，生成用户级 `apexnova-pcb-sim.service`。安装包含三个 Python 包、默认值、J14 字段表、静态资源和根兼容入口，保留已有配置与令牌。`install-observer.sh` 安装简易观测页服务。

板端安装按上表路径配置 venv、系统 Python 的生产依赖、PCB 代理包和 systemd。`c12-board-agent.service.conf` 提供代理 drop-in，创建 `c12-platform` 运行目录并设置配置环境变量。

`production-patches/apply.py` 按 `manifest.json` 检查 `agent.py`、`control.py` 原始与补丁后 SHA-256，支持 `--check`，已处于补丁后版本则跳过。J14 使用独立 `j14-manifest.json`，包含 `j14_service.py.patch`、`gpio_transport.py.patch` 及配套模块哈希，需按该清单核对和部署。当前 apply.py 只处理 C12 两个生产文件。

### 14.4 只读核查命令

在 Windows PowerShell 中查询板端服务与近期日志可使用以下命令。

```powershell
wsl -d Ubuntu -- ssh -F /home/ubuntu/.ssh/c12/config c12-board 'systemctl status apexnova-pcb-scheduler.service c12-platform-board-agent.service j14-gpio.service --no-pager'
wsl -d Ubuntu -- ssh -F /home/ubuntu/.ssh/c12/config c12-board 'journalctl -u apexnova-pcb-scheduler.service -n 100 --no-pager'
wsl -d Ubuntu -- ssh -F /home/ubuntu/.ssh/c12/config c12-board 'cat /home/neardi/pcb-sim/pcb-logs/status.snapshot /home/neardi/c12-platform/state/pcb-logs/status.snapshot'
```

服务名、目录和隧道配置核对后，再依第 16 节定位具体链路。

源码依据见 [仿真安装](install.sh)、[只读观测页安装](install-observer.sh)、[代理服务配置](c12-board-agent.service.conf)、[生产补丁应用器](production-patches/apply.py)。

## 15. ADR 决策记录

本节根据当前实现整理背景、采用的设计和维护约束。编号用于后续评审引用，决策背景来自代码中的接口关系与运行约束，历史实测和会议结论通过第 19 节资料查阅。

| 决策编号 | 背景 | 当前设计 | 后果与维护约束 |
| --- | --- | --- | --- |
| PCB-01 模块边界 | 调度逻辑、生产硬件驱动、本机界面具有不同依赖和部署周期 | 划分 pcb、pcb_board、tools，保留根兼容入口 | 新功能放入所属包，旧启动路径继续可用 |
| PCB-02 飞行与载荷适配 | 同一任务合同需要支持 SITL、仿真相机和真实 C12 | 独立 flight/gimbal 模式，相机通过 CameraPort 注入 | 混合模式可单独验证真实相机，真实飞行任务入口保持显式锁定 |
| PCB-03 单设备互斥与幂等 | 网络重试可能重复提交，硬件动作不能重叠 | Registry 单 active，run_id 与任务包共同决定幂等 | 新运行换 ID，冲突返回 409，当前互斥范围为单进程 |
| PCB-04 遥测确认到点 | 指令 ACK 只能提供命令应答信息，到点还需实际位置和速度 | 位置、速度、停稳、新鲜度与有限微调联合判断 | 变更频率或阈值时联动检查稳定窗口及总预算 |
| PCB-05 绝对角合同 | 平台、仿真机体和 C12 设备的角度坐标不同 | 上层固定 TRUE_NORTH / DOWN_POSITIVE，适配层转换 | C12 使用安装北向偏置，仿真实现使用飞机姿态换算 |
| PCB-06 动作槽由生产驱动持有 | WSS 手动操作和任务调度共享同一云台 | 代理注入生产进程，Socket 连接拥有独占槽 | 保持原生产通信循环，断连需等待已开始的拍照确认 |
| PCB-07 快门与原图拆分 | FTP 大图传输时长可能影响飞控轮询 | 一次快门、TF 确认后记 MEDIA_PENDING，飞行收尾后取图 | 下载可重试，拍摄身份与文件凭据必须保留 |
| PCB-08 重启后的运行处理 | 进程重启丢失当前飞行控制上下文 | 补取非终态已确认媒体，再以 FAILED / UNKNOWN 结束 | 持久化媒体可恢复，任务重跑由新运行发起 |
| PCB-09 J14 采集复用 | 板端已有 GPIO 接收和状态服务 | status 快照、watch 被动归档，解码器外置扩展 | 共用原采集链路，版本部署需同时核对模块和字段表 |
| PCB-10 J14 固定指令 | 观测页需要查询身份、版本、HOME 和执行限定自检 | 白名单请求、任务互斥、服务串行、新鲜心跳和确认参数 | 当前未提交实现需与 J14 补丁同时安装，回执按具体命令匹配 |
| PCB-11 事件与遥测策略 | 高频周期帧会放大缓存和上传量，动作又需要原始依据 | 事件逐条，普通遥测固定窗口选最新，动作单独引用证据 | 回放保留事件顺序、窗口计数及动作原帧，普通样本按窗口聚合 |
| PCB-12 写盘与上传分离 | 网络断开与 API 超时会形成积压 | 有界入队、原子批次、单上传线程、原文退避重试 | 业务等待不依赖上传，容量与拒收通过 LOG_STATUS 观察 |
| PCB-13 空间回收可追溯 | 本地磁盘有限，丢弃需可定位 | 诊断先降原帧，超限回收普通遥测，先写 LOG_DROPPED | 关键事件持续保留，目录总量可能超出软配额 |
| PCB-14 确认后删除与服务端幂等 | ACK 丢失可能造成相同批次重复上传 | 四项 ACK 匹配后删除，数据库事务及唯一身份校验 | 同内容重传幂等，Prime 归档冲突进入消费重试，HTTP 拒收保留 rejected |
| PCB-15 独立观测台 | 同事需要直接查看板端状态和照片 | 本机 HTTP、SSH 数据读取、常驻遥测隧道 | 快遥测与大图读取各有时限，参数保存使用 revision 和 flock |
| PCB-16 平台媒体归档 | 板端已完成任务时，对象存储可能仍在传输 | 平台增加 ARCHIVING 和重试，照片大小与哈希校验 | 平台终态与 PCB 快照通过 archived 状态衔接 |

涉及飞控、任务流程、协议语义、补传或日志保留的业务取舍，按项目 AGENTS 约定交由用户决定。实施后同步本节、对应模块合同及最小回归入口。

## 16. 故障排查

### 16.1 按链路定位

```mermaid
flowchart TD
    Symptom["观测页或平台异常"] --> Device{"板端 /device 可用"}
    Device -->|"否"| Transport["查调度服务、9491、令牌与 C/E 隧道"]
    Device -->|"是"| Mode{"异常所在链路"}
    Mode -->|"飞行任务"| Flight["运行事件、SITL 心跳、A/B、GUIDED、ACK"]
    Mode -->|"云台拍照"| C12["代理槽、GAC 新鲜度、停稳、TF 凭据"]
    Mode -->|"照片显示"| Media["PHOTO 清单、板端 JPEG、SSH 下载、平台 ARCHIVING"]
    Mode -->|"真实遥测"| J14["j14-gpio、sampling、消息年龄、CRC"]
    Mode -->|"日志积压"| Backlog["两个 status.snapshot、agent.sock、Prime、MQ 消费进度与死信"]
```

| 现象 | 首先查看 | 具体核查 |
| --- | --- | --- |
| 平台一直 PENDING | PcbTaskDispatch、板端 /device | API 的 url/token/device，隧道 C，503 原因 |
| 提交任务 503 | 响应 error | flight.mode=real 锁定，或 C12 check 缺模板、姿态、空闲槽 |
| 提交任务 409 | run_id、pack、active | 重复 ID 内容变化、已有任务或重启恢复占用 |
| 起飞或到点失败 | FAILURE、命令和 ACK、位置证据 | A/B 隧道、心跳来源、GPS fix、样本年龄、速度和到点预算 |
| 有 ACK 但未到点 | ARRIVED 条件与窗口样本 | 实际位置与速度是否持续满足内圈，位置断档是否重置稳定时间 |
| 云台目标超行程 | 任务 yaw/pitch 与 device_target | north_offset、pitch 方向和设备行程 |
| 代理无新鲜姿态 | 代理 journal、GAC 和探测发送记录 | PALETTE_GET、UDP 回报端点、pose_max_age 和停稳样本跨度 |
| 有快门记录但无 PHOTO_CONFIRMED | result、TF 确认状态 | 原生产驱动是否看到新文件，确认时限与相机存储状态 |
| PHOTO_CONFIRMED 后 MEDIA_FAILED | receipt、read_photo、FTP | filename/size、相机 2121、超时、16 MiB 上限、JPEG 完整性 |
| 本地看不到照片 | run.json 的 photos、对应 JPEG、/api/photo | 先确认 PHOTO，再看 SSH 90 s 时限、后端响应及浏览器重试 |
| 平台照片未就绪 | pcb_sim_runs 的 ARCHIVING / archive_error | PCB 图像 GET 的 4 s 时限、哈希、对象存储和 TaskPhoto |
| 真实飞控值为空 | /telemetry 每条消息 fresh/age_s | J14 sampling、HEARTBEAT 与对应消息的新鲜度、源 system/component |
| 固定指令失败 | flight-command 回执与服务 journal | active 占用、J14 模块部署、2 s 查询间隔、心跳、ACK 和线级确认 |
| 电机自检不可用 | armed、connected、确认参数 | 新鲜心跳、未解锁、motor 范围、confirmed=true、任务空闲 |
| 上传超时且积压增长 | 两个本地 status.snapshot、日志错误 | 板端 18080 与 D、API 8080、认证、数据库响应和 5 s 上传时限 |
| 上传 HTTP 成功但不删批次 | 原 ACK 与磁盘批次 | batch_id/device_id/session_id/accepted_count 四项逐一匹配 |
| rejected 增长 | 原 rejected、API 错误内容 | 字段长度、设备编号、记录身份冲突、1 MiB 批次上限 |
| 缓存超过 1 GiB | priority 构成与 rejected_bytes | 事件和拒收持续增长、是否还有可回收普通批次 |
| 任务日志找不到 J14 | execution_id 与设备时间查询 | J14 当前无运行关联，改用同设备同时间段检索 |
| 观测 trace 缺 C12 原帧 | 代理独立缓存及平台设备日志 | trace 当前只读调度器滚动副本 |

### 16.2 核对积压是否已经清空

同时读取调度器与代理的 `status.snapshot`，比较 `pending_batches`、`pending_bytes`、`rejected_bytes` 和边界记录，再读取实际目录中的 JSON 与 rejected 数量。上传恢复后，已 ACK 的批次会删除，新产生的日志仍会短暂形成待传批次。API 的状态记录有上传和刷新延迟，离线阶段优先查看板端快照。

定位一次超时时，将同一批次文件名、请求发生时间、板端上传错误、D 隧道状态和 API 同时段服务日志对应起来。5 s 是当前上传端请求时限，超时原因需由该次连接和服务响应记录确定。

## 17. 当前能力边界与扩展落点

| 当前行为或缺口 | 对接影响 | 扩展时涉及的模块 |
| --- | --- | --- |
| 真实飞行任务入口返回 503，J14 已提供真实遥测与固定指令 | 全任务飞行当前使用 SITL，真实飞控接管需补适配与验收 | server、flight、mission、J14 |
| 真实 C12 仅按 north_offset 换算，requires_attitude=false | 现实现适用于已标定安装方向，未实现随飞机实时姿态的真北补偿 | c12、CameraPort、姿态来源 |
| 消息 53031 字段待解码，签名未验证 | 可检索原帧和 CRC，字段展示和签名校验需补充协议依据 | j14_frames、字段表、厂家资料 |
| 快门去重缓存存在于 owner 会话 | 重启后以持久成片凭据恢复读取，跨重启快门事务需额外设计 | board agent、receipt、运行快照 |
| 非终态重启恢复后结束为 FAILED；终态 MEDIA_FAILED 无独立后台补图器 | 任务不自动续飞，终态媒体失败需单独处置 | Registry.recover、媒体恢复任务 |
| 任务请求允许 128 KiB，API raw_b64 字段最多 8192 字符 | 大任务请求或响应作为原文日志时，可能被归档端拒收 | server HTTP 日志、PCB 批次、PcbLogArchive 校验 |
| 状态和事件持续保留，缓存配额为软阈值 | 长期离线或大量拒收时仍需监控磁盘 | PcbLog、运维状态查询 |
| J14 记录当前没有 execution_id | 运行日志页需额外按设备与时间定位真实遥测 | j14_logging、平台查询 |
| 观测 trace 只读调度器两份滚动 NDJSON | C12 代理原帧和长期历史使用平台归档 | observer_data、代理 sink、查询界面 |
| 相机支持 16 MiB，平台下载每请求 4 s | 大图在慢链路可使平台持续 ARCHIVING，需结合实际耗时调整 | PcbTaskDispatch、链路与对象存储 |
| 队列全部为关键记录时可丢新关键项 | 以 LOG_DROPPED 查缺失范围，容量调整需评估内存 | PcbLog、负载与缓存策略 |
| Registry 互斥属于单进程内存状态 | 同设备部署多个调度进程前需增加跨进程所有权 | server、systemd 与部署拓扑 |
| 固定指令、遥测隧道和观测页当前含未提交代码 | 部署需同时校对这些文件及 J14 服务补丁版本 | j14_commands、j14、server、tools、production-patches |

此表用于后续设计和评审定位。本次文档整理依据当前源码，现场验收记录按第 19 节单独查阅。

## 18. 验证入口与维护方式

### 18.1 按变更选择最小检查

以下为可执行的回归入口，命令在本文目录下运行。实际修改涉及哪个模块，就选择对应文件或测试用例。

| 修改内容 | 首选测试模块或文件 | 环境要求 |
| --- | --- | --- |
| 任务校验、到点、定距、异常收尾 | [test_mission.py](test_mission.py) | Python |
| 模式组合及真实入口锁定 | [test_modes.py](test_modes.py) | Python |
| 配置合并、路径、编辑与观测数据 | [test_configuration.py](test_configuration.py) | Python，部分场景使用临时文件 |
| MAVLink 命令、ACK、飞行状态 | [test_flight.py](test_flight.py) | 测试所需 Python 依赖 |
| Socket 合同、媒体读取与恢复 | [test_contracts.py](test_contracts.py) | Python，临时 Socket |
| FTP 原图协议 | [test_ftp.py](test_ftp.py) | Python，本地测试端点 |
| J14 状态快照与单位 | [test_j14.py](test_j14.py) | Python |
| J14 固定查询、自检参数与回执匹配 | [test_j14_commands.py](test_j14_commands.py) | 当前工作区新增测试，外部协议依赖按测试环境配置 |
| 窗口、缓存、空间、ACK 与日志证据 | [test_pcb_log.py](test_pcb_log.py) | Python，临时目录和本地 HTTP |
| 观测台 SSH 遥测隧道 | [test_tunnel.py](test_tunnel.py) | 当前工作区新增测试 |
| 真实生产驱动扩展 | [test_production_driver.py](test_production_driver.py) | PCB_DRIVER_SOURCE 指向已打补丁的 app，测试校验源码哈希 |
| J14 外部接收与字段解码 | [test_j14_logging.py](test_j14_logging.py) | PCB_J14_SOURCE 指向外部 J14 模块 |
| 天枢日志接收与查询 | `PcbLogArchiveTest.java` | API 项目的 Java/Maven 环境 |
| Web 日志对话框 | `PcbLogDialog.test.tsx` | 客户系统 Node/pnpm 环境 |

例如，只修改日志策略时运行以下命令，再根据具体改动选择相关用例。

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_pcb_log
```

生产驱动与 J14 测试未设置外部源码环境变量时会跳过相应检查。报告测试时分别记录已执行、跳过和现场实测结果。

### 18.2 本文更新规则

模块接口、状态、配置默认值、日志策略或部署拓扑发生变更时，在同一次变更中更新相应章节。新增设计决策沿用 PCB-xx 编号，保留背景、采用方案和后果。业务取舍按项目 AGENTS 执行。

运行身份、接口字段、角度与高度单位必须同步平台和 PCB 两侧。日志字段变更需同时核对批次校验、数据库查询、Web 时间线和 ZIP 导出。外部驱动升级需核对补丁清单哈希与依赖接口。

本文与分类资料统一维护在 PCB Git 仓库，仓库首页、源码 README 与资料索引提供入口。第 19 节的 API 和 Web 源码引用指向各自远端仓库。

### 18.3 本次文档核查范围

本次核对 PCB 工作区源码、默认配置、C12/J14 生产补丁、天枢任务派发与日志归档、Web 日志查询和本机隧道配置。本文含尚未提交的观测页、遥测隧道与 J14 固定指令改动，当前状态记录于文首。文档验证包含 Mermaid 语法、文件链接与相关差异检查，现场运行状态和物理动作沿用对应验收记录的日期。

## 19. 来源与延伸资料索引

### 19.1 仓库内首要入口

| 内容 | 入口 |
| --- | --- |
| 任务 JSON 完整字段 | [PCB 仓库 README](../../../README.md) |
| 安装、兼容入口与配置说明 | [源码目录 README](README.md) |
| 实际默认参数 | [pcb/defaults.json](pcb/defaults.json)、[pcb/logging.json](pcb/logging.json) |
| 字段范围与交叉关系 | [pcb/config_model.py](pcb/config_model.py) |
| C12 生产驱动扩展清单 | [production-patches/manifest.json](production-patches/manifest.json) |
| J14 生产补丁和方言来源 | [production-patches/j14-manifest.json](production-patches/j14-manifest.json) |

### 19.2 配套 API / Web 源码

下列链接指向 API 和 Web 各自仓库的 master 分支。本文的代码核对基线见文首版本记录。

| 内容 | 源码 |
| --- | --- |
| 航线编译 | [PcbMissionPack.java](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/java/com/tianshu/platform/api/customer/airways/PcbMissionPack.java) |
| 任务派发、轮询和原图归档 | [PcbTaskDispatch.java](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/java/com/tianshu/platform/api/customer/tasks/drone/PcbTaskDispatch.java) |
| 日志上传和查询接口 | [PcbLogController.java](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/java/com/tianshu/platform/api/customer/tasks/drone/PcbLogController.java) |
| 日志校验、幂等与证据查询 | [PcbLogArchive.java](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/java/com/tianshu/platform/api/customer/tasks/drone/PcbLogArchive.java) |
| 日志归档数据库 | [V20261209001__pcb_log_archive.sql](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/resources/db/migration/V20261209001__pcb_log_archive.sql) |
| 积压状态查询索引 | [V20261211002__index_pcb_log_status.sql](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/resources/db/migration/V20261211002__index_pcb_log_status.sql) |
| Web 日志入口、原帧与导出 | [PcbLogDialog.tsx](https://github.com/jieduanzhe/apexnova-tianshu-web/blob/master/apps/customer-web/src/features/tasks/PcbLogDialog.tsx) |
| 遥测趋势 | [PcbTelemetryTrend.tsx](https://github.com/jieduanzhe/apexnova-tianshu-web/blob/master/apps/customer-web/src/features/tasks/PcbTelemetryTrend.tsx) |

### 19.3 设计与现场记录

| 内容 | 文档 |
| --- | --- |
| 公共资料入口 | [修改报告索引](../../../资料/修改报告/00_文档索引.md) |
| 完整控制链路设计 | [01 PCB 控制云台与飞控完整链路设计](../../../资料/修改报告/01_架构设计/01_PCB控制云台与飞控完整链路设计_20261209.md) |
| 日志策略设计 | [02 PCB 与天枢日志模块设计](../../../资料/修改报告/01_架构设计/02_PCB与天枢日志模块设计_20261209.md) |
| NJ535S 原帧实测 | [06 NJ535S J14 遥测原始帧核对](../../../资料/修改报告/02_协议与报文核对/06_NJ535S_J14遥测原始帧核对_20261209.md) |
| C12 闭环验收 | [09 C12 云台控制与拍照闭环](../../../资料/修改报告/03_联调与验收记录/09_C12云台控制与拍照闭环_20261209.md) |
| C12 板端角度实测 | [15 C12 绝对俯仰板端核查](../../../资料/修改报告/03_联调与验收记录/15_C12绝对俯仰板端核查_20261209.md) |
| 非实飞补齐与验收范围 | [16 PCB 非实飞闭环补齐与部署验收](../../../资料/修改报告/03_联调与验收记录/16_PCB非实飞闭环补齐与部署验收_20261209.md) |
| 混合模式与上板背景 | [17 PCB 混合模式全链路与上板决策点](../../../资料/修改报告/01_架构设计/17_PCB混合模式全链路与上板决策点_20261210.md) |
| 板端调度部署方案 | [19 PCB 调度器上板部署方案](../../../资料/修改报告/04_部署与运维/19_PCB调度器上板部署方案_20261210.md) |

现场记录按各文档日期阅读，当前接口和默认值按本文所列源码基线查阅。新一轮部署或物理验收完成后追加带日期的记录，并更新来源索引。
