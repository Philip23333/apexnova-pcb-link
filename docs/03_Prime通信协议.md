# Prime 通信协议

## 会话与路由

[设备遥测](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/prime.py) 在 prime.json 的 url 上注册。启用 business 后，[业务客户端](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/prime_business.py) 分别连接该地址下的 control 和 data。平台复用 OS 控制连接，另建数据连接。Prime 按角色、身份和通道路由，设备须在平台授权列表内。

业务握手依次为 `pcb.open → pcb.challenge → pcb.auth → pcb.ready`。双方按通道和本次挑战派生会话密钥，后续 `pcb.frame` 承载加密消息。重连后重新握手。请求使用 device_id 指定注册号，request_id 关联本次应答，run_id 标识业务运行。消息动作与路由限制见 [Prime 路由器](https://github.com/jieduanzhe/apexnova-prime/blob/main/server/pcb-router.js)。

| 通道 | 发起端与动作 | 接收结果与关键字段 |
| --- | --- | --- |
| control | API `pcb.device.query` | `pcb.device.info` 返回 mode、active、home |
| control | API `pcb.run.submit` | 携带 run_id、mission_pack，`pcb.run.ack` 带 status 和 snapshot 或 error |
| control | API `pcb.run.query` | `pcb.run.snapshot` 返回运行、事件与照片清单 |
| control | PCB `pcb.run.event` | run_id、event，断线或事件缺失时重新查询快照 |
| control | API `pcb.config.request` | PCB 返回 `pcb.config.result`，沿用 `request_id` |
| data | API `pcb.photo.request` | run_id、capture_id、字节 offset，`pcb.photo.chunk` 回传同一 offset 与 Base64 bytes |
| data | PCB `pcb.log.batch` | batches 内为同会话批次，`pcb.log.ack` 逐批确认，见 [日志协议](05_日志模块设计.md) |

业务状态 200 表示本次请求成功，400 表示输入错误，404 表示运行或原图缺失，409 包括冲突、占用和预检不可用。应结合 error 判断。板端兼容 HTTP 接口对 Unavailable 返回 503。HTTP 的 `POST /runs` 和 `GET /runs/{run_id}` 用于本地兼容联调。

## 板端配置

配置请求复用控制通道和 `pcb.frame`。Prime 只按方向放行 `pcb.config.request` 和 `pcb.config.result`，不解释 `op`。天枢 API 校验设备范围和操作权限，C12 调度器校验参数并执行。

| 请求字段 `op` | 用途 | 业务字段 |
| --- | --- | --- |
| `view` | 读取生效配置 | `tenant` |
| `probe` | 测试板端录像取流 | `rtsp_url` |
| `apply` | 应用修改或回退 | `tenant`、`actor`、`operation_id`、`version`；修改传 `module` 与 `changes`，回退传 `rollback` |
| `status` | 按操作编号查回执 | `tenant`、`actor`、`operation_id` |

回复包含 `status`，成功时返回 `result`，失败时返回 `error`。每次请求用 `request_id` 匹配应答；应用结果待确认时，跨请求使用同一个 `operation_id` 查询或重试。

## 原图归档

API 从偏移 0 开始，按实际收到的字节数推进。拒绝偏移不符、空块或超出剩余长度的数据。整图长度与 SHA-256 均匹配后写入对象存储并登记元数据。以 run_id 和 capture_id 核对已归档照片，失败时保留 ARCHIVING 状态。见 [平台派发器](https://github.com/jieduanzhe/apexnova-tianshu-api/blob/master/src/main/java/com/tianshu/platform/api/customer/tasks/drone/PcbTaskDispatch.java)。

## 普通任务包字段

| 任务包字段 | 类型 | 定义 |
| --- | --- | --- |
| `version` | 整数 | 新任务使用 `2`。板端继续接收 `1`。 |
| `run_id` | 字符串 | 必填，使用带连字符的小写 UUID。每次新执行使用新 ID。同一 ID 重交相同任务包会返回已有记录，提交不同任务包会收到 状态 409。 |
| `device_id` | 字符串 | 必填，须与当前 PCB 绑定的设备注册号 一致。 |
| `flight` | 对象 | 必填，定义起飞、有序航点和收尾动作。 |
| `payload` | 对象 | 必填，定义云台角度基准、拍照动作和全任务录像。 |

### 飞行部分 `flight`

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `takeoff.height_m` | 数值 | 必填，起飞目标高度，2～50 m。 |
| `takeoff.pitch_deg` | 数值 | V2 必填，首段默认云台俯仰，协议下视为正。 |
| `takeoff.height_ref` | 字符串 | 必填，固定为 `HOME_RELATIVE`，表示相对飞控 Home 的高度。 |
| `points` | 数组 | 必填，按飞行顺序排列。至少 1 个航点，上限由 PCB 的 `config.json` 中的 `max_waypoints` 决定，默认 100。 |
| `points[].id` | 字符串 | 必填，同一任务内唯一，长度为 1～32 个字符。 |
| `points[].lat`、`points[].lon` | 数值 | 必填，WGS84 经纬度，单位为十进制度。纬度为 −89.99～89.99，经度为 −180～180。 |
| `points[].height_ref`、`points[].height_m` | 字符串、数值 | V2 固定 `HOME_RELATIVE`，范围 2～50 m。V1 也接受 `MSL` 海拔高度 −400～5000 m。 |
| `points[].aircraft_heading_deg` | 数值 | V2 必填，飞入该点时使用的机头真北航向，范围 0～359.99°。 |
| `points[].departure_pitch_deg` | 数值 | V2 必填，从该点离开时使用的云台俯仰，末点使用全局值准备返航。 |
| `points[].speed_mps` | 数值 | 必填，指点飞行速度，0.3～8 m/s。 |
| `points[].hold_s` | 数值 | 可选，默认 `0`。到点拍照及离点俯仰恢复之后的停留时间，0～32767 秒。值为 0 时仍执行到点稳停。 |
| `finish` | 字符串 | 必填，V2 固定 `RTL`，返航至飞控 HOME。V1 也接受 `HOLD` 悬停及 `LAND` 原地降落。 |
| `failure_finish` | 字符串 | 可选，异常时的收尾动作，可选值同 `finish`，默认 `RTL`。 |

### 吊舱部分 `payload`

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `yaw_ref` | 字符串 | 必填，固定为 `TRUE_NORTH`。航向角以真北为 0°，顺时针增加，范围 0～360°。 |
| `pitch_convention` | 字符串 | 必填，固定为 `DOWN_POSITIVE`。俯仰角以水平为 0°，向下为正，范围 −90～90°。 |
| `record` | 布尔 | V2 必填。启用后起飞前开始板端录像，落地后结束。 |
| `actions` | 数组 | 必填，可传空数组。PCB 根据点位和航段与飞行顺序关联动作。 |

| 动作 `type` | 字段 | 执行方式 |
| --- | --- | --- |
| `SINGLE` | `at`、`yaw_deg`、`pitch_deg`，可选 `aircraft_heading_deg` | `at` 是航点 ID。同一航点最多配置一个单拍动作。PCB 确认到点和云台稳定后触发。 |
| `DISTANCE` | `from`、`to`、`interval_m`、`pose` 或 `pose_from` | `from` 和 `to` 须对应飞行顺序中的两个相邻航点，同一航段最多配置一个定距动作。PCB 在飞行途中按累计水平里程触发，间隔为 0.5～100 m。 |

`TIME` 使用 `from`、`to`、`interval_s` 和 `pose` 或 `pose_from`。`interval_s` 的范围为 1～65,535 秒。从航段开始累计时间，首张在经过一个完整间隔后触发。同一航段只能配置一个连续拍摄动作。

V2 将目标航点的 `aircraft_heading_deg` 随指点发送。起点飞向 A 时使用 A 的航向，A 飞向 B 时使用 B 的航向，修正指点复用原航向。C12 的 `body_yaw_deg` 为 0°。单拍使用该航点独立的 `SINGLE.pitch_deg`，动作结束后恢复 `departure_pitch_deg`。连续拍摄的姿态采用离点俯仰。

V1 的 `SINGLE.aircraft_heading_deg` 为真北 0°、顺时针为正。VKFly 实飞配置此字段时，PCB 将航向角随指点 `192` 写入 `COMMAND_INT.param4`，修正指点也携带同一航向角。省略字段时沿用原指点编码，显式填 `0` 时请求朝向真北。仿真仍在到点后设置拍照航向。航向误差不超过 3°、偏航角速度不超过 5°/s 且持续 0.5 秒后，满足云台稳态条件才触发快门。修正位置或姿态样本间隔达到 0.5 秒会重新计时。目标固件对 `192.param4` 的多旋翼航向支持及转向时机待实机核验。部署时需配套更新 PCB 调度器和 J14 服务目录中的 `j14_commands.py`。


定距航段的两点水平距离须大于 0 m、至多 500 m，且水平距离除以拍照间隔的比值须不超过 250。使用 `pose` 时，传入带 `yaw_deg` 和 `pitch_deg` 的对象。使用 `pose_from` 时，填写 `from` 对应的起点 ID，并为该起点配置 `SINGLE` 动作，PCB 会复用其云台角度。

### C12 拍摄角度兼容字段

VKFly 实飞的 `DISTANCE` 要求真实 C12，直接指定或引用的姿态必须包含 `body_yaw_deg`。V2 在出发前设置离点俯仰，途中达到累计水平间隔时复查云台反馈与导航。机头相对角跟随机身，不承诺相机固定真北方位。V1 仿真保留航段转向与航向误差不超过 3° 的检查。上一次拍照未完成或云台不稳定时，在 [定距等待窗口](02_三端配置指南.md) 内等待后续采样。达到窗口上限或航段结束仍未触发则记录 `MISSED`。默认窗口为一个拍照间隔，板端配置不改变任务包格式。

SINGLE、DISTANCE.pose 和 TIME.pose 可附带 `body_yaw_deg`。C12 预检和执行优先使用该有符号轴角，约定安装零位对齐机头，左负右正，反馈同名。仿真及未提供该字段的旧包继续使用 `yaw_deg` 真北角。`pitch_deg` 下视为正，C12 取反。先校验设备行程再舍入，禁止截断。安装零位和方向需现场确认。

## 2026-12-15 任务拒绝和原图归档回执

只有提交被明确拒绝、该运行不存在且板端空闲时，`pcb.run.ack` 才同时返回相同 `run_id` 和 `not_started=true`。超时、查无记录和同 ID 冲突均不能单独作为未启动证据。`pcb.device.query` 返回 `active`，空闲时为 JSON null；任务互斥由板端活动运行和 API 执行锁控制。

平台确认存储成功后通过 `pcb.photo.request` 携带 `run_id`、`capture_id`、`offset=size_bytes` 和 `archive_sha256`。板端检查任务、照片清单和本地文件后，以 `pcb.photo.chunk` 返回 `retained=true`。重复回执保留第一次确认时间。旧平台没有回执时一直保留副本。板端不操作相机卡内文件。

## V2 媒体结果

板端将单拍、定时和定距漏拍、云台和相机错误、录像缺段写入本地运行记录。结束时通过终态快照的 `media_issues` 返回。每项包含类型、时间和原因，有对应航点或航段时附位置标识，连续拍照附间隔计数位置。媒体异常继续执行剩余航点和返航，飞行状态与成果归档分别显示。

录像打开后，终态快照的 `videos` 包含 `capture_id`、`segment_index`、`started_at`、`ended_at`、`duration_s`、`size_bytes` 和 `sha256`。平台继续使用 `pcb.photo.request` 和 `pcb.photo.chunk`，请求补充 `media_type: "video"`。平台按字节偏移续传，核对完整长度和 SHA-256 后上传对象存储并登记任务录像。收到匹配的归档回执后，PCB 删除已归档分段的本地文件。重复回执幂等。失联时保留未归档分段。

## 设备飞行状态与禁飞恢复

2026-12-17，对应提交 61da402。[业务处理器](../apexnova-ssh/fleet-adaptation/pcb-sim/pcb/prime_business.py) 接收 pcb.device.query 后返回 pcb.device.info，沿用请求 request_id，成功 status=200。

| 返回字段 | 类型 | 含义 |
| --- | --- | --- |
| mode | 字符串 | 当前调度模式 |
| active | 字符串或 null | 活动运行 ID，空闲为 null |
| home | 对象或 null | 当前设备 home 信息 |
| flight_inhibited | 布尔 | 兼容字段，固定 false，不再持久化禁飞标记 |
| ground_confirmed | 布尔 | 本轮地面状态累计是否达到确认时长 |
| mission_pack_version | 整数 | 板端支持的最高任务包版本 |
| task_recording | 布尔 | 已配置板端 RTSP 且服务进程可找到 FFmpeg |

查询不发送飞行指令，地面状态仅用于展示，不控制 API 执行锁的释放。PCB 保留活动运行互斥，不再创建或读取持久化禁飞标记。历史机制见 2026-12-17 提交记录。

## API 单层执行锁及停止协议（2026-12-21）

标准链路为 API → Prime → PCB，任务包使用 mission_pack。Prime 允许透传 `pcb.run.stop`，请求携带 `run_id`；PCB 返回 `pcb.run.snapshot` 和原运行快照。重复停止请求幂等，不新建运行。请求回执说明停止请求已登记；API 持续查询原运行直到终态。

PCB 在航点、采样及等待等协作检查点处理取消，复用现有异常退出和返航/落地收尾。正在等待飞控或取照片的调用可能延迟到下一个检查点。终态 FAILED 快照顶层的 `stop_confirmed=true` 表示停止请求已处理且未起飞或收尾结果已确认落地；否则为 false。API 收到确认后释放占用。

API 使用设备会话单层锁：ACTIVE → STOPPING → RELEASED；停止 15 秒未确认可手动重置。下发后失败、连续失联 15 秒进入 NEEDS_RESET。成功不等待照片归档即可释放。重置检查租户、设备控制权限、ownerId 和 generation，在同一事务中终结旧任务、取消旧发送资格、清除占用并递增 generation，保留历史和照片；重置不发飞控控制指令。设备接口为 POST /api/v1/customer/drone-sessions/{device}/stop 和 /reset，请求体为 {ownerId,generation}，操作写审计日志。
