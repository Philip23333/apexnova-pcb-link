# PCB 调度程序

[系统架构与 ADR](../../../docs/01_系统架构与ADR.md) · [三端配置指南](../../../docs/02_三端配置指南.md) · [部署与运维](../../../docs/06_部署与运维.md)

`pcb/` 包含调度、飞控、相机适配、共用协议和日志模块。`pcb_board/` 包含 C12 板端代理与原图 FTP 下载。`tools/` 包含维护诊断工具与远端数据处理器。根目录的原有 Python 入口继续支持既有命令和 systemd 配置。

## 当前任务通路

1. 天枢通过 `POST /api/v1/customer/drone-tasks/{id}/runs` 创建真实运行，编译并保存冻结航线的 `mission_pack` v2。
2. Prime 转发 `pcb.run.submit`。PCB 核对包内 `run_id`、`device_id`，记录排队后执行逐点飞行、到点单拍、沿途定时或定距拍摄、可选任务录像及返航。相同运行 ID 和任务包返回原运行，内容冲突时返回 `409`。
3. PCB 在控制通道发送 `pcb.run.event` 通知，并用 `pcb.run.snapshot` 响应同一运行的 `pcb.run.query`，回传飞行状态、事件及媒体清单。数据通道按 `capture_id` 分块读取原图或录像。API 完成校验和入库后回传归档确认。
4. API 提交响应丢失时查询原 `run_id`。现场使用 `GET /api/v1/customer/drone-tasks/runs/{runId}` 查看 `dispatchStage`、`phase`、`photoArchive` 和 `recordingArchive`。状态与接口详见 [天枢 API 任务通路](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/docs/inspection-airway-drone-link.md)。

J14 和 VKFly 的遥测及 MAVLink 指令属于 PCB 到飞控的板端协议，见 [板端协议与日志](#socket-协议与日志)。早期 SITL 尾航点写入、回读和 `44062` 见 [历史 SITL 适配](../README.md#历史-sitl-航线装订回读和启动)。

## 配置

新版现场配置和迁移步骤见 [配置入口](conf/README.md)。`pcb/presets/` 提供调度、航点执行和日志的基础值、中文字段说明和取值范围；`conf/` 中对应文件只填写现场覆盖。照片和录像共用媒体策略，录像 RTSP 取流与 Prime 接入各用独立文件。

`service.data`、`service.token_file`、`flight.runtime_file`、`logging.spool`、`logging.device_token_file` 和本地套接字的相对路径仍以 `pcb-sim/` 为基准。命令行显式路径按启动时工作目录解析；命令行设备、端口和监听地址覆盖后执行校验。

观测台与调度器共用有效配置和校验。观测台继续识别 legacy、hybrid 和 current 的编辑能力，hybrid 保存到点参数时写出完整 arrival 小节。调度器使用 current。观测台通过 SSH 一并发送数据处理器、共用配置代码和默认值，远端无需安装观测工具依赖。

超时、新鲜度、重试次数、消息间隔、MAVLink 源 ID 和日志空间可配置。修改 MAVLink 源 ID 时，ACK 过滤同步使用新值。协议命令 ID、单位换算、像素格式、姿态误差与 JPEG 质量使用命名常量。目录权限与任务令牌最短长度继续校验。

板端 `pcb-task.json` 的 logging 使用同一组日志默认值与校验。其 `device_id` 显式填写归档设备编号，调度器从 `service.device_id` 推导。板端 logging 路径使用绝对路径，示例见 `c12-agent.example.json`。

## 启动与安装

```sh
python3 server.py --config /path/to/pcb-sim/conf/task-scheduler.json
```

`install.sh` 安装三个包和 `pcb/presets/`；既有仿真实例若仍使用旧配置，则保留原入口，直到显式迁移。仿真相机子进程通过根目录 `payload.py` 进入包内实现。

板端代理目录 `/opt/apexnova/pcb-c12/` 需安装 `pcb/`、`pcb_board/` 和根目录 `c12_board_agent.py`。`pcb/` 需要包含完整的 `presets/`。代理在 `pcb-task.json` 的 `logging` 中填写设备编号和独占缓存路径，并读取该目录下的 `logging.json` 覆盖项。代理 systemd 覆盖文件为 `c12-board-agent.service.conf`。生产包继续从 `/home/neardi/c12-platform/app` 导入，所用解释器需有原生产依赖。

## 生产驱动扩展

`production-patches/` 提供生产 `webcontrol` 的显式工厂、发送前后钩子、姿态快照、动作占用和单次快门接口。补丁基于 manifest 中记录的 SHA-256，先在本地生产源码副本应用。

```sh
python3 production-patches/apply.py /path/to/c12-platform/app --check
python3 production-patches/apply.py /path/to/c12-platform/app
```

代理直接调用扩展接口，生产 WSS 连接循环和 UDP 建链由原包负责。TF 基线、一次快门和成片确认继续执行生产驱动流程。FTP 原图下载由板端包自带实现。部署代理时需要一并安装这两份已核对的生产补丁。

## Socket 协议与日志

真实 NJ535S 遥测通过现有 `j14-gpio.service` 接入。现场配置设置 `flight.j14.enabled=true`，Socket 默认 `/run/j14-gpio/control.sock`。调度器通过经过任务令牌认证的 `GET /telemetry` 读取 J14 状态，观测台的“真实飞控”页面显示心跳、姿态、相对高度、系统状态与消息计数。每条消息按单独时间戳判断新鲜度，过期数值显示为空。VKFly 电压按厂家厘伏单位换算，剩余电量未知时保留未知。

`flight.j14.request_timeout_s` 控制状态读取超时，`flight.j14.max_age_s` 控制新鲜度。J14 Socket 的相对路径以现场配置目录为基准。观测页同步显示 `flight.mode` 对应的任务飞控来源。板端调度器执行已接收任务包中的飞行动作，遥测显示通过 `status` 查询完成。

无版本请求保持原报文格式。新客户端在新连接上发送无控制副作用的 `negotiate`，当前支持版本 1，旧代理返回已知的不支持错误后继续使用原报文。未知显式版本拒绝执行。

请求行上限为换行前 8192 字节，响应行上限含换行为 64 KiB。动作连接持有互斥槽，断开后取消姿态任务并等待成片确认完成，再释放槽。`read_photo` 使用独立连接，无需动作槽，JSON 回执后紧跟 `size_bytes` 字节原图。原图重取和重启补取使用已确认凭据。

日志保留原始字节、收发方向、会话、序号、动作及运行关联。满队列优先淘汰可聚合项并记录 LOG_DROPPED。Prime 链路复用调度器的数据连接，天枢同步写入 RocketMQ 后确认，后台消费并批量入库。两个生产者各自缓存 1 GiB，按原批次重试，逐项确认后删除。部署和验收见 [日志设计](../../../docs/05_日志模块设计.md) 和 [验收记录](../../../docs/07_测试与验收.md)。观测 sink 的输出失败记录到服务日志，归档流程继续处理。

周期遥测、心跳和 C12 GAC 按会话单调时间划分窗口，默认空闲 5 秒、任务 1 秒，每组保留最新有效原帧，附有效计数、窗口边界和 `aggregation_version=1`。按接口、方向、来源及 GPS 实例分组，`logging.message_windows_ms` 可按消息类型覆盖窗口。命令、回包、动作证据和状态变化逐条保存。`related_records` 在落盘时绑定设备、会话和序号，同一帧参与多个动作时复用证据。

缓存达到配额的 80% 后，新增诊断只保留窗口计数。超过配额时回收低优先级遥测，先持久化缺失报告，再移除对应批次。报告包含原会话、序号和发生时间范围。动作证据、状态事件和缺失报告优先保留。兼容 HTTP 上传复用连接，失败后按原批次原文退避重试。每 30 秒优先上报一次 `LOG_STATUS`，同时更新 `status.snapshot`，供本地观测台读取待补传批数、字节数和时间范围。

J14 归档使用 `watch` 被动订阅。`production-patches/j14_service.py.patch` 将生产服务接到 `pcb_board/j14_frames.py`，部署时将该模块及 `j14_messages.json` 安装到 `/usr/local/lib/j14-gpio/`。补丁前后哈希和方言来源哈希见 `production-patches/j14-manifest.json`。字段表从项目的 minimal、standard、common 和 VKFly XML 生成，保留完整原帧及独立 CRC 状态，`53031` 采用文档实测的 CRC_EXTRA 39 校验并标记待解码。

## 最小回归

按修改模块选择 [定向用例](../../../docs/07_测试与验收.md)。配置检查使用 `python3 -B -m unittest test_configuration`。生产驱动测试 test_production_driver 需要 PCB_DRIVER_SOURCE 指向补丁后的 app 目录，test_j14_logging 需要 PCB_J14_SOURCE 指向 J14 服务源码。

## J14 调试模式

板端 `/etc/pcb-j14-debug.json` 的 `debug_mode` 接受 JSON 布尔值，默认 `false`。改成 `true` 开启，改回 `false` 关闭。J14 服务每 0.5 秒读取一次配置，建议在同目录写临时文件再原子替换。配置暂时不可读或无效时沿用上次有效值。J14 `status` 返回已生效的 `debug_mode` 和本进程累计的 `debug_dropped`。

日志保存在 `/var/log/pcb-j14-debug/`。JSONL 包含 GPIO UART 已还原的 RX 字节、驱动成功发送的 TX 字节、ACK 判定、最终匹配和超时。RX 在 MAVLink 解析前记录，包含 CRC 错误和未组成完整 MAVLink 帧的字节。原始字节使用 `raw_b64`，`time_ns` 是系统时间，`monotonic_ns` 是 RX 块首字节或 TX 发送结束的单调时钟。TX 物理回读确认结果见匹配或超时事件。独立有界队列满时丢弃调试记录并记数。单文件最多 16 MiB，同目录调试文件总长最多 512 MiB，写入前删除最旧文件。关闭时写完已入队数据，已有文件保留在板端。正常日志的采样、缓存与上传继续使用原流程。

首次安装时，先把生产 `j14_service.py` 复制到临时目录，按 `production-patches/j14-debug-manifest.json` 核对前置 SHA-256。以该目录为工作目录应用 `production-patches/j14-debug.patch`，再核对产物 SHA-256。将产物及 `pcb_board/j14_debug.py` 安装到 `/usr/local/lib/j14-gpio/`，将 `production-patches/j14-debug.conf` 安装到 `/etc/systemd/system/j14-gpio.service.d/j14-debug.conf`，将 `production-patches/pcb-j14-debug.json` 作为默认配置安装到 `/etc/pcb-j14-debug.json`。执行一次 `systemctl daemon-reload` 和 `systemctl restart j14-gpio.service`。后续开关仅更新配置文件。

### VKFly 指令 ACK 容错

指点缺 ACK 时，飞控目标遥测匹配可确认已接受目标。实际到点由位置遥测确认。目标无法确认时，PCB 依据新鲜遥测核对飞行高度和可指点状态，符合条件才补发同一航点。解锁、起飞、指点和 RTL 的配置见[三端配置指南](../../../docs/02_三端配置指南.md#vkfly-实飞-ack-容错与会话核验)。在已应用 `j14_service.py.patch` 和 `j14-debug.patch` 的 J14 服务上继续应用 `production-patches/j14-mission-progress.patch`，使 `IN_PROGRESS` 随命令等待结果返回 PCB。生产基线哈希见原 `j14-manifest.json`。

## 单设备 Dashboard

客户端用户通过 `/ct/pcb-dashboard/{设备SN}` 查看状态。本地开发入口为 `http://127.0.0.1:5174/pcb-dashboard/{设备SN}`。PCB 每 4 秒随既有 Prime health 遥测主动上报 `pcb_dashboard`，API 在 Redis 保存最近快照，页面每 4 秒读取一次。连续 15 秒未收到新快照显示过期，离线后保留最后快照和接收时间。

首版包括系统资源、调度任务、程序模块、连接和最近 20 条任务事件。资源趋势仅保留本次浏览最近 10 分钟。页面使用现有客户端登录状态及设备数据权限。

原本地观测页、启动入口及静态资源已移除。维护脚本可使用 `tools.diagnostics` 和 `tools.observer_data`。安装时如目标环境仍运行旧 `apexnova-pcb-observer.service`，先停止并禁用该服务，再清理其旧页面文件。
