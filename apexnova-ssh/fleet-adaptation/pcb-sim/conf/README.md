# PCB 调度器配置入口

C12 部署后，现场文件统一在 `/home/neardi/pcb-sim/conf/`。通过天枢客户端「PCB 观测页 → 板端配置」应用允许编辑的字段，不重启调度器。直接修改现场文件时，在无活动任务时重启 `apexnova-pcb-scheduler.service` 加载；不需要重启 MediaMTX、J14 或云台代理。

| 改什么 | 现场文件 | 基础值或示例 |
|---|---|---|
| 调度服务、飞控与云台接入 | `task-scheduler.json` | `pcb/presets/task-scheduler.json` |
| 航点上限、到点容差、稳定时间、微调与航段时序 | `waypoint-execution.json` | `pcb/presets/waypoint-execution.json` |
| 照片和录像目录、配额、归档后保留、分段与启动等待 | `task-media-storage.json` | `conf/examples/c12/task-media-storage.json` |
| 任务录像读取的 RTSP 流 | `task-recording-source.json` | `conf/examples/c12/task-recording-source.json` |
| 调度日志采集、缓存和上传 | `scheduler-logging.json` | `pcb/presets/scheduler-logging.json` |
| Prime WebSocket 接入 | `prime-connection.json` | `conf/examples/c12/prime-connection.json`（仅占位值） |

- 调度、航点和日志：包内基础值 → 同名现场文件递归覆盖 → 已有启动参数覆盖。包内配置不在现场编辑。`_说明` 和 `_说明_字段名` 会在加载时剔除。令牌、日志缓存、运行记录和调度器套接字的相对路径仍以 `pcb-sim/` 为基准，不以 `conf/` 为基准。媒体目录建议使用绝对路径。
- 新入口是 `server.py --config /home/neardi/pcb-sim/conf/task-scheduler.json`。真实飞行配置必须同时提供媒体策略和录像源文件；仿真可两者都不提供。未配置 Prime 文件时不启动 Prime 接入。Prime 文件含设备密钥，请保持仅服务用户可读，不提交到仓库。
- `waypoint-execution.json` 是板端执行规则。某次任务的坐标、航向、拍照与录像选择来自 `mission_pack`，不从该文件读。
- 录像源只写在 `task-recording-source.json`。C12 录像输入是 `rtsp://127.0.0.1:8554/video`（本机 MediaMTX）；设置为空字符串表示禁用任务录像。直播与中继不使用这里的设置。
- C12 统一媒体策略：目录逻辑配额 30 GB（照片与视频各 15 GB），80% 告警，媒体所在分区保留 4 GiB，12 小时后台巡检，不做任务启动前的容量巡检。已确认归档的副本保留 7 天；未归档不自动删。

## 观测页查看与应用

设备授权范围内可查看六组配置的当前运行值、中文用途、单位、范围、来源和生效方式；密钥和令牌不回传原值。修改和测试取流另需 `pcb:config:manage` 权限。

| 模块 | 首版可编辑 | 网页应用后 |
|---|---|---|
| 任务调度 | 姿态、位置和 GPS 时效，实机云台请求和反馈等待 | 新任务按新值执行 |
| 航点执行 | 航点上限、到点容差、停稳、微调、航段时序 | 新任务按新值执行 |
| 照片与录像管理 | 配额、分区保留空间、预警阈值、保留天数、巡检周期、录像分段和启动等待 | 媒体策略热更新，巡检按新周期安排；分段和启动等待用于新任务 |
| 录像取流 | 本机 MediaMTX 录像源；留空禁用任务录像 | 新任务使用新源，不修改直播和中继；非空地址由板端 `ffprobe` 校验 |
| 调度日志 | 已启用日志时的采样窗口、批次、合组及上传退避 | 更新运行中的日志设置 |
| Prime 接入 | 只读 | 变更由现场维护 |

设备号、监听地址和端口、路径、代理接入等维护项保持只读。页面配置的录像源只允许 `rtsp://127.0.0.1:8554/流名称` 形式；已有非本机源仅显示为「已配置」，由现场维护。

一次应用一个模块。任务执行期间可在当前页面保留草稿，待空闲后手动提交。提交前看差异，应用后按操作编号查回执并读回版本；结果待确认时用同一编号查询或重试。同一租户可在当前版本仍为最近一次应用结果时预览并回退。现场文件若被直接修改，页面保留当前运行值，暂不接受应用，等调度器重新加载后再编辑。

## 从旧 C12 迁移

1. 在含新版代码、`pcb/presets/` 和 `conf/examples/c12/` 的目录执行 `python3 -m tools.migrate_scheduler_config /home/neardi/pcb-sim/config.json /安全暂存目录/conf`。暂存目录的父目录需已存在。程序读取旧同目录日志、Prime 配置并校验等效值，不修改源文件，不搬媒体。迁移要求 C12 原先已启用 `media_storage`。
2. 核对暂存配置；将六份配置和索引装入板端 `conf/`，保留旧文件备份。切换 systemd 的 `--config` 前确认无活动任务；切换新版入口后不会回读旧文件。重启后检查服务、设备编号、Prime 接入以及录像能力状态。
3. 回滚时配套恢复旧程序与旧启动入口。旧入口可显式读取旧文件，供尚未迁移的安装使用；新旧文件不叠加。代理仍用自己的配置路径。
