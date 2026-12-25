# 仿真环境与机队配置

本页适用于 SITL 与 Gazebo 仿真环境。板端部署见 [部署与运维](../../docs/06_部署与运维.md)，业务连接见 [三端配置指南](../../docs/02_三端配置指南.md)。

部署根目录：`/srv/apexnova/drone-sim`。
配置入口：`deploy/fleet.json`，本目录保留同一份配置及本次适配源码。

## 当前 PCB 任务入口

天枢创建真实任务使用 `POST /api/v1/customer/drone-tasks/{id}/runs`，由 API 编译冻结航线的 `mission_pack`，经 Prime 交给 PCB 调度器。用返回的运行 ID 查询 `GET /api/v1/customer/drone-tasks/runs/{runId}`。相关配置及板端角色见 [PCB 调度程序](pcb-sim/README.md#当前任务通路)，接口与排查见 [天枢 API 任务通路](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/docs/inspection-airway-drone-link.md)。

## 当前机队

| 名称 | 类型 | 设备编号 | 系统编号 | 约旋翼包络（米） | 起点（东、北） |
|---|---|---|---|---|---|
| medium | 中型 | SIM00000000000000001 | 1 | 0.95 × 1.27 × 0.44 | 0, 0 |
| small | 小型 | SIM00000000000000002 | 2 | 0.53 × 0.71 × 0.24 | -6, 0 |
| large | 大型 | SIM00000000000000003 | 3 | 1.37 × 1.83 × 0.63 | 6, 0 |

尺寸为现有 Iris 模型的均匀缩放，含旋翼旋转包络，高度为机体及起落架约值。三种类型用于尺寸及多机联调，质量与气动力参数沿用现有 Iris，惯性按尺寸平方调整；不是已标定的三种真实机型。

小于中型参考尺寸的旋翼，转速力矩反馈增益同时按尺寸平方降低，避免在 400 Hz 物理步长下出现停机振荡。当前小机旋翼 `p_gain=0.06172839506`，中机和大机保持 `0.2`。此修正在模型生成器中生效，重新生成配置时会保留。

三机共用一个轻量 Gazebo 世界及桌面窗口，每机拥有独立的 ArduPilot 进程、参数/任务存储、中继连接、相机话题、云台话题及按需视频推流进程。

## 使用

以下命令在服务器 SSH 终端执行：

```bash
cd /srv/apexnova/drone-sim
python3 deploy/fleet.py validate       # 校验配置，不重启
bash deploy/drone.sh apply --desktop  # 应用修改，重启本仿真并显示桌面
bash deploy/drone.sh status           # 查看所有活动飞机
bash deploy/drone.sh start            # 启动；已运行时不重载模型
bash deploy/drone.sh desktop          # 启动并打开桌面
bash deploy/drone.sh stop             # 停止机队、相机及桌面
bash deploy/drone.sh logs
```

修改 JSON 后运行 `apply --desktop` 才会改变运行场景。执行前自动检查各运行适配器的实时遥测和上锁状态；飞机处于解锁状态时拒绝重载。`start` 保持已运行场景，重载请用 `apply`。

### WildSeed 林场

在服务器的 `deploy/fleet.json` 设置 `"scene": "wildseed"` 后执行 `bash deploy/drone.sh apply`。恢复跑道场景时改为 `"scene": "runway"` 并再次应用。

场景生成使用 [WildSeed](https://github.com/ricardodeazambuja/WildSeed) 提交 `22ebc1d95374bea73b4ba123f964dd382e363521`。安装该版本并按上游说明执行 `python3 tools/build_assets.py island_tree_02 tree_small_02` 转换树模型，再从部署根目录运行 `python3 deploy/build-wildseed-scene.py <WildSeed>/models workspace/ardupilot-gazebo/config/fleet`。树木位置和标签保存在输出目录的 `wildseed/instances.json`。

中型机的 RGB 主题为 `/simulation/iris/camera/image`，掩膜主题为 `/simulation/iris/camera/crowns/labels_map`。两路数据按仿真时间戳配对。掩膜蓝色通道的非零值对应 `instances.json` 中的树木标签。

地面贴图使用 Poly Haven 的 [Brown Mud Leaves 01](https://polyhaven.com/a/brown_mud_leaves_01)（CC0）作为基础材质。300 × 300 m 地面铺有深浅交替的东西向土纹，天空使用 Gazebo Ogre 2 自带的 `skybox.dds`。林场的太阳方向光开启树木投影。

## 配置字段

- `mode`：`fleet` 启用所有 `enabled=true` 的飞机；`single` 仅启用 `single_vehicle` 指定的飞机。
- `single_vehicle`：例如 `small`。从单机切回三机，只需将 `mode` 改回 `fleet`。
- `profiles`：定义类型、相对原始 Iris 的 `scale` 以及机身 RGBA 颜色。当前 `small=1.0`、`medium=1.8`、`large=2.6`。
- `vehicles`：每机的 `name`、`type`、`enabled`、`device_id`、`instance`、`sysid`、`model_name`、`position_m` 和 `yaw_deg`。
- `position_m`：相对世界原点的东、北偏移（米），出生高度按尺寸自动计算。
- `instance`：独立端口偏移，取值 0..27；`sysid`：真实飞控系统编号，取值 1..250。所有飞机的标识、实例、系统编号和模型名称必须唯一。
- `camera`：机载相机共用的分辨率及帧率，默认 `640×480 / 15 FPS`；摄像头话题、媒体路径和视频控制 ID 自动按设备隔离。桌面的外部跟随视角另外配置，不占用机载相机通道。
- `simulation.physics_hz`：物理/IMU 更新频率，当前 400 Hz；`control_hz`：飞控主循环，当前 200 Hz。校验要求物理频率不低于控制频率的 1.8 倍，保留 ArduPilot 正常起飞检查。
- `simulation.real_time_factor`：仿真目标速度，默认 1.0。

平台协议在每条设备连接内继续使用虚拟系统编号 1，中继只在对应的本地 SITL 套接字边界转换为真实系统编号 1/2/3，保持已有平台指令契约。

### 微克协议适配

飞行动力学和底层飞控由 Gazebo、ArduPilot SITL 提供；适配器向中继发送标准 MAVLink 消息及微克扩展。现有转换包括飞行模式、`GPS_INPUT`、`VKINS_STATUS`、`VKFMU_STATUS`，起飞与任务完成状态依据原生指令回执及遥测生成。

周期遥测每 2 秒向中继发送一批，每种消息只发送期间收到的最新一帧（`relay_tx`）。飞控到适配器的采样及本地 `uplink` 事件频率不变；指令回执、航点到达和拍照事件不等待批次。

心跳在正常待命/活动状态（原生 `system_status=3/4`）下，依据 ArduPilot 的 `base_mode` 解锁位转换微克电机状态：已解锁输出 `system_status=4`，已上锁输出 `3`。初始化、故障和关闭状态保留原值；适配器内部仍保留原生心跳，供原生航线与起飞判断使用。不能用解锁指令的成功回执代替实际解锁反馈。

#### 历史 SITL 航线装订、回读和启动

本节记录 2026-11-11 的 SITL 适配。尾航点写入、飞控回读及 `44062` 属于当时的适配器执行流程。现行 PCB 接收 v2 任务包，由调度器处理飞行、拍摄与收尾。

2026-11-11 补充 `VKFLY_CMD_MISSION_START(44062)`：支持 `COMMAND_LONG`，`param1=0` 或 NaN 从头开始，`param2=0` 正常执行，`param3=0/1` 分别表示完成后悬停/返航。要求已解锁、航线已读取且没有其他指令或航线交换。适配器通过私有发送方 253/192 追加或替换原生结束航点（17/20），等待写入成功和读回一致后发送 ArduPilot 命令 300，对外回执保留 44062。返航航点的 `param4` 使用 0；ArduPilot 不接受该航点的 NaN 偏航值。

航线读回会探测并隐藏原生结束航点，进度也只计算业务航点。实际执行悬停结束航点后，回报微克悬停模式及 `loiter_reason=3`；实际进入返航结束航点后，回报微克返航模式及 `rtl_reason=13`。写入、读回失败时返回失败，超时或人工取消后隔离迟到回包，重新连接适配器后可发起下一次启动。

对应定向测试：`node --test test/mission-finish.test.js test/mission-start.test.js`。测试覆盖两类结束动作、末尾替换、回执转换、私有消息隔离，以及失败/超时/取消不会启动航线。

2026-11-11 已通过现有云端中继在中型仿真机实测两条短航线：`param3=0` 完成后悬停并回报原因 3；`param3=1` 完成后由原生返航航点执行返航、落地和上锁，回报原因 13。两次请求端均收到匹配请求编号的 44062 成功回执。测试结束已恢复原 4 个航点，三架仿真机在线且上锁。证据：工作区 `.local/diagnostics/mission-start-44062-live-20261111.json`。

#### SITL 组件版本查询

2026-11-11 补充 `VK_COMP_VERSION(53006)` 查询：收到 `COMMAND_LONG / MAV_CMD_REQUEST_MESSAGE(512)` 且 `param1=53006` 时，由适配器返回成功 `COMMAND_ACK` 和版本报文。`param2=1` 查询飞控，`param2=0` 返回当前唯一提供版本信息的飞控组件；其他组件返回不支持。底层连接断开或目标编号不匹配时沿用原有处理。

版本字段明确标记仿真身份：制造商 `SIMULATION`、型号 `ArduPilot-SITL`、软件版本 `VK-SIM-1.1.1`，序列号按设备区分。这些数据由仿真适配器生成。该查询不再传给 ArduPilot；其他消息查询继续沿用原生通道。

针对性测试：`docker exec apexnova-drone-relay-adapter node --test test/component-version.test.js test/fleet-sitl.test.js`。2026-11-11 中继补齐版本回包关联和定向转发后，三架仿真机均已验证：请求端收到成功回执与 `VK_COMP_VERSION` 正文，设备编号及请求编号匹配。记录位于工作区 `.local/diagnostics/drone-version-relay-fixed-20261111.json`。

## 端口及话题

| 名称 | 控制台 / MAVLink TCP | JSON UDP | 状态 HTTP | 相机健康 HTTP |
|---|---|---|---|---|
| medium | 5760 / 5762 | 9002 | 9461 | 9462 |
| small | 5770 / 5772 | 9012 | 9471 | 9472 |
| large | 5780 / 5782 | 9022 | 9481 | 9482 |

状态 HTTP 位于仿真容器共享网络命名空间的回环地址；相机健康 HTTP 位于宿主机回环地址。没有为这些状态接口发布宿主机外网端口。

相机话题依次为 `/simulation/iris/camera/image`、`/simulation/iris_small/camera/image`、`/simulation/iris_large/camera/image`。云台前缀依次为 `/gimbal`、`/gimbal/small`、`/gimbal/large`。相机只隐藏自己的飞机，可看见其他飞机。

参数及任务分别持久化于 `workspace/ardupilot-gazebo/config/fleet/state/<name>/`。中型机从原单机环境迁移原有 EEPROM 和地形缓存；新增飞机使用独立存储。停止、切换模式或调整视觉尺寸不会删除这些存储。

视频沿用现有媒体服务和私有凭据，发布路径按设备编号隔离。私有凭据仍仅在服务器原始 `platform-camera/camera-config.json` 中，未复制到本地交付文件。屏保监听同时观察所有活动飞机。

## 验证及回退

### 桌面观测配置

`deploy/fleet-view.json` 独立配置观测界面。默认 `layout=split`，按 `order=[small,medium,large]` 从左到右平铺；每个窗口只跟随指定模型。窗口自动均分当前显示器宽度，当前 3840×2160 显示器每列 1280×2160；只启用一架时自动占满屏幕。

- `fps`：每路外部视角的帧率上限，默认 20，可设 5..30。
- `follow_offset_per_scale_m`：观察相机在世界坐标下相对目标的东、北、高偏移，按模型尺寸缩放。默认 `[-1.4,-1.8,1.0]`，转向时画面不随机身急转。
- `horizontal_fov_deg`：水平视野角，默认 38 度，越小机身越大。
- `follow_gain` / `track_gain`：位置和视线跟随平滑系数，范围 .01..1。
- `layout=overview`：恢复原有单窗口总览。

修改此观测配置后，执行 `bash /srv/apexnova/drone-sim/deploy/desktop.sh reload`。这只重启 GUI 容器，不调用机队 `apply`，不重启物理仿真或 SITL，也不发送飞行指令。关闭一个分屏会关闭整组分屏；重新打开用 `desktop.sh start`。

源码位于 `deploy/fleet-view/` 和 `deploy/fleet-gui.py`。GUI 首次启动会仅编译跟随插件，产物和各窗口日志保存在 `desktop/cache/fleet-view/`。三个 GUI 共享原有仿真数据，各自持有渲染场景，不显示编辑器。`desktop-overview.py` 保留原总览逻辑，升级前的脚本备份在服务器 `backups/view-20261104/`。

2026-11-11 在三个跟随窗口右下角加入对应飞机的机载云台画面。使用 Gazebo `ImageDisplay` 直接订阅各机的 `camera_topic`，显示 640×480、15 FPS 的现有相机流，按小型、中型、大型分别绑定。预览框随窗口配置生成并记录到 `desktop/cache/fleet-view/views.json` 的 `gimbal_camera` 字段；重开桌面时自动恢复。原有小型机跟随目标覆盖配置继续生效。此次仅重载 GUI，物理仿真和三个飞控适配器保持原进程。服务器脚本备份位于 `backups/gimbal-insets-20261111/`。

只读性能采样：`python3 /srv/apexnova/drone-sim/deploy/view-performance.py`，生成 `evidence/view-performance.json`；同时检查三路目标绑定、实际渲染帧率及跟随误差。

三分屏现场约 15 秒采样：三路各约 19.98 FPS；总 GPU 利用率 38.3% → 39.0%，总显存 1861 → 3202 MiB，GUI 内存 712.2 MiB → 1.796 GiB；仿真实时倍率 0.9627 → 0.9543。该结果为本次场景的短时观测，非长时间飞行负载测试。验证中只操作 GUI，未向飞控发送指令。

2026-11-04 验收结果：

- 4 项配置/模型检查及 2 项 MAVLink 隔离测试通过。
- 三机分别完成约 3 米起飞、短暂停留、降落及上锁；每次测试时另外两机保持上锁，未出现串机控制。
- 已实际切换至仅 small 的单机模式，确认飞控编号 2、独立相机及桌面跟随目标正确，随后恢复三机。
- 三路并发 RTSP 均读到 H.264、640×480、标称 15 FPS；30 秒采样实际每路约 14.36 帧/秒，仿真速度 0.956 倍实时。结束观看需求后，三路编码器均正常停止。
- 最终三机在线且上锁；重复 `start` 保持原进程，不重新启动机队。
- 原部署的验收数据位于 `evidence/fleet-*.json` 及适配器 `fleet/flight-validation.json`。

针对性检查：`python3 deploy/test_fleet.py -v`；适配器测试：`docker exec apexnova-drone-relay-adapter node --test test/fleet-sitl.test.js`。

三机起降验收脚本为适配器中的 `fleet-smoke.mjs --flight`，它会通过各自中继依次执行约 3 米起飞与降落，检查其他飞机保持上锁；该命令会实际控制这三台 SITL，手动验收时再运行。

传感器与性能采样脚本：`docker exec apexnova-drone-sim bash -lc 'source /opt/server-deploy/env.server.sh; python3 /opt/server-deploy/fleet-observe.py'`。

原部署备份：`backups/fleet-20261104-115802/`。若只需恢复单机，使用配置 `mode=single`、`single_vehicle=medium` 并应用即可，无需还原源码。原始单机源码和配置归档保留在备份目录，媒体凭据包含在服务器备份中，勿公开分发。
