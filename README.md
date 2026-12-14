# ApexNova PCB 链路仿真

PCB 调度服务接收平台提交的 mission_pack，结合飞控遥测判断到点并调度云台拍照。独立观测页读取任务运行记录，展示命令、遥测、云台动作和成片结果。

- [PCB 完整架构与 ADR 参考](apexnova-ssh/fleet-adaptation/pcb-sim/adr.md)，按模块查阅接口、任务、C12、J14、日志、天枢对接、部署与排障。
- [PCB 调度服务与观测页](apexnova-ssh/fleet-adaptation/pcb-sim/)
- [飞控与云台仿真部署说明](apexnova-ssh/fleet-adaptation/README.md)
- [分类资料索引](资料/修改报告/00_文档索引.md)，架构设计、协议核对、联调验收、部署运维与业务修改报告。
- [PCB 总调度仿真方案](资料/修改报告/01_架构设计/04_PCB总调度仿真方案_20261204.md)
- [26 航点任务运行记录](资料/修改报告/03_联调与验收记录/05_PCB仿真26航点运行记录_20261204.md)
- [VKFly 消息和命令定义](资料/VKFly_doc/)

部署脚本面向已有的 ArduPilot SITL、Gazebo Harmonic 和 Docker 仿真环境。飞控适配需要原环境的基础适配模块、MAVLink 编解码模块及 Node.js 依赖。PCB 服务使用仿真环境的 Python、pymavlink、Gazebo Python 绑定和 Pillow。平台、媒体和中继配置由部署环境提供，观测页由 PCB 侧单独安装。

## 本地 PCB 仿真观测台

在 `pcb-sim` 目录运行 `python dashboard.py`，打开 `http://127.0.0.1:5196/`。Windows 上运行观测台的账户须能用已配置的 OpenSSH 密钥执行 `ssh apexnova@192.168.1.44`。可以加 `--ssh` 更换 SSH 目标，或在 PCB 主机上用 `--data <运行目录> --config <配置文件>` 直接读取本地实例。

任务链路按运行 ID 聚合接包、飞控启动、指点应答、到点、云台姿态、快门、原图和收尾事件。日志可以按来源过滤，查看任务记录、飞控报文和服务日志。飞控采样由带本地观测日志的新版本 PCB 服务生成，历史运行按已经保存的事件和照片展示。

参数页读取选中实例的配置文件。数值可直接编辑，保存时校验整数、范围、微调内外圈和 C12 行程。保存写入配置文件，在 PCB 下次启动时生效。标准仿真旧版支持编辑航点上限，混合实例还支持到点、飞控和 C12 调度参数。

## 任务包 `mission_pack`

平台 API 将任务作为 JSON 提交到 PCB 的 `POST /runs`，请求体顶层为 `{"mission_pack": {...}}`。请求携带 `Content-Type: application/json` 和 `Authorization: Bearer <token>`，请求体最大 128 KiB。使用 `GET /device` 查询当前 PCB 绑定的设备 ID 和起飞原点。

| 任务包字段 | 类型 | 定义 |
| --- | --- | --- |
| `version` | 整数 | 必填，当前为 `1`。 |
| `run_id` | 字符串 | 必填，使用带连字符的小写 UUID。每次新执行使用新 ID。同一 ID 重交相同任务包会返回已有记录，提交不同任务包会收到 HTTP 409。 |
| `device_id` | 字符串 | 必填，须与当前 PCB 绑定的仿真设备 ID 一致。 |
| `flight` | 对象 | 必填，定义起飞、有序航点和收尾动作。 |
| `payload` | 对象 | 必填，定义云台角度基准和拍照动作。 |

### 飞行部分 `flight`

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `takeoff.height_m` | 数值 | 必填，起飞目标高度，2～50 m。 |
| `takeoff.height_ref` | 字符串 | 必填，固定为 `HOME_RELATIVE`，表示相对飞控 Home 的高度。 |
| `points` | 数组 | 必填，按飞行顺序排列。至少 1 个航点，上限由 PCB 的 `config.json` 中的 `max_waypoints` 决定，默认 100。 |
| `points[].id` | 字符串 | 必填，同一任务内唯一，长度为 1～32 个字符。 |
| `points[].lat`、`points[].lon` | 数值 | 必填，WGS84 经纬度，单位为十进制度。纬度为 −89.99～89.99，经度为 −180～180。 |
| `points[].height_ref`、`points[].height_m` | 字符串、数值 | 必填。`HOME_RELATIVE` 表示相对 Home 高度，范围 2～50 m。`MSL` 表示海拔高度，范围 −400～5000 m。 |
| `points[].speed_mps` | 数值 | 必填，指点飞行速度，0.3～8 m/s。 |
| `points[].hold_s` | 数值 | 可选，默认 `0`。到点和点位拍照动作之后的停留时间，0～32767 秒。 |
| `finish` | 字符串 | 必填，正常收尾动作。`RTL` 返航、`HOLD` 悬停、`LAND` 原地降落。 |
| `failure_finish` | 字符串 | 可选，异常时的收尾动作，可选值同 `finish`，默认 `RTL`。 |

### 吊舱部分 `payload`

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `yaw_ref` | 字符串 | 必填，固定为 `TRUE_NORTH`。航向角以真北为 0°，顺时针增加，范围 0～360°。 |
| `pitch_convention` | 字符串 | 必填，固定为 `DOWN_POSITIVE`。俯仰角以水平为 0°，向下为正，范围 −90～90°。 |
| `actions` | 数组 | 必填，可传空数组。PCB 根据点位和航段与飞行顺序关联动作。 |

| 动作 `type` | 字段 | 执行方式 |
| --- | --- | --- |
| `SINGLE` | `at`、`yaw_deg`、`pitch_deg` | `at` 是航点 ID。同一航点最多配置一个单拍动作。PCB 确认到点和云台稳定后触发。 |
| `DISTANCE` | `from`、`to`、`interval_m`、`pose` 或 `pose_from` | `from` 和 `to` 须对应飞行顺序中的两个相邻航点，同一航段最多配置一个定距动作。PCB 在飞行途中按累计水平里程触发，间隔为 0.5～100 m。 |

定距航段的两点水平距离须大于 0 m、至多 500 m，且水平距离除以拍照间隔的比值须不超过 250。使用 `pose` 时，传入带 `yaw_deg` 和 `pitch_deg` 的对象。使用 `pose_from` 时，填写 `from` 对应的起点 ID，并为该起点配置 `SINGLE` 动作，PCB 会复用其云台角度。

### A → B → C 请求示例

无人机在 A 起飞至相对 Home 20 m。B 点以真北航向角 50°、下视 45° 单拍，B → C 飞行途中复用 B 点云台角度，每累计 2 m 触发拍照。C 点以真北航向角 40°、下视 45° 单拍，随后返航。联调时按仿真场景替换坐标和设备 ID。

~~~json
{
  "mission_pack": {
    "version": 1,
    "run_id": "6c5be7fe-ec12-4aa6-b3bb-f0880d1d08f3",
    "device_id": "SIM00000000000000001",
    "flight": {
      "takeoff": { "height_m": 20, "height_ref": "HOME_RELATIVE" },
      "points": [
        {
          "id": "B",
          "lat": 22.7706869,
          "lon": 108.3715888,
          "height_ref": "HOME_RELATIVE",
          "height_m": 20,
          "speed_mps": 2
        },
        {
          "id": "C",
          "lat": 22.7707869,
          "lon": 108.3715888,
          "height_ref": "HOME_RELATIVE",
          "height_m": 20,
          "speed_mps": 2
        }
      ],
      "finish": "RTL",
      "failure_finish": "RTL"
    },
    "payload": {
      "yaw_ref": "TRUE_NORTH",
      "pitch_convention": "DOWN_POSITIVE",
      "actions": [
        { "type": "SINGLE", "at": "B", "yaw_deg": 50, "pitch_deg": 45 },
        { "type": "DISTANCE", "from": "B", "to": "C", "interval_m": 2, "pose_from": "B" },
        { "type": "SINGLE", "at": "C", "yaw_deg": 40, "pitch_deg": 45 }
      ]
    }
  }
}
~~~

提交成功后，PCB 返回运行记录。使用 `GET /runs/{run_id}` 查询状态、事件和成片清单，通过 `GET /runs/{run_id}/photos/{capture_id}` 获取照片。
