# 仿真设备本地媒体

本链路只对显式启用的 `SIM...` Gazebo 设备生效。真机继续使用原有媒体实现。

## 任务航点相机与云台

任务编辑复用航线相机字段，可按航点覆盖到点拍照、定时/定距拍照、云台俯仰和相对机头航向。留空继承任务冻结航线的全局参数；明确选择“无动作”则覆盖全局动作。编辑只更新任务副本，不修改源航线、坐标、高度和顺序。任务继续全程录像，不提供航点启停录像或变焦。

准备运行时，后端把逐航点合并后的拍照和 `gimbal` 配置一并交给媒体代理。代理收到本地 `MISSION_CURRENT` 后设置该航点的云台角度，`FOLLOW` 使用相对机头航向 0°；`MISSION_ITEM_REACHED` 触发拍照。`gimbal-control.py` 复用 Gazebo 的三轴关节位置控制器，等待关节误差小于 2° 且稳定 0.2 秒，再由相机等待一帧新画面。云台失败时记录该张照片的错误，不使用旧角度照片代替；照片元数据携带云台参数。

模型生成器将未使用的飞控云台伺服输出转到独立 `autopilot` 话题，避免持续覆盖任务云台指令；各机的控制和关节反馈话题仍独立。角度执行仅对后端仿真媒体白名单开放。更新此功能需在落地上锁、无活动录制时同步 `fleet.py` 并运行 `deploy/drone.sh apply --desktop`，再安装媒体代理。

## 采集和回传

1. 本地后端在起飞前，将运行 UUID 和冻结的航点拍照配置发送到仿真媒体代理，等待相机准备完成。
2. `device-media.py` 在仿真主机独立订阅 Gazebo RGB，录制 H.264 MP4；到点事件直接触发 JPEG，定时和定距拍照由本地飞控位置驱动。暂停不累计自动拍照，暂停、返航期间录像继续。
3. 实时观测仍复用 `camera-bridge.py`。媒体代理使用独立订阅和进程标识，关闭观测或断开平台连接不影响设备本地采集。
4. 设备落地上锁后停止采集、整理分段，生成大小、时长和 SHA256 清单。文件接口在停止前不提供下载。后端只在清单停止后回传文件。
5. 后端按 Range 续传到 `.part` 文件，校验完整 SHA256，复用图片与录像对象存储、`image_file`、`rtsp_recording`、`rtsp_device_file` 登记，再向设备确认归档。运行详情、计划报告及原有播放器使用同一批记录。

飞行结果和媒体归档分别保存。媒体回传失败自动重试，不将已完成的飞行改为失败；设备照片不进入服务器 RTSP 抓拍队列。设备相机在起飞前准备失败时，本次飞行不启动。

## 安装

将 `platform-camera/device-media.py`、`platform-camera/camera_config.py`、`platform-camera/gimbal-control.py` 和 `deploy/install-device-media.sh` 同步到仿真部署根目录，执行：

```sh
bash /srv/apexnova/drone-sim/deploy/install-device-media.sh
```

脚本核实所有仿真机已落地上锁，从现有 fleet runtime 生成设备白名单和相机参数，生成权限为 `0600` 的随机凭证，并安装用户服务 `apexnova-drone-device-media.service`。凭证与生成配置不入库。

代理仅监听仿真主机 `127.0.0.1:9490`，后端通过 SSH 本地端口转发访问。飞控适配器 API 位于仿真容器的 loopback，代理复用其 `/api/state` 和 `/api/events`，通过持久 Docker exec 管道读取，无需修改或重启飞控适配器。

后端配置示例（默认关闭）：

```yaml
tianshu:
  drone:
    sim-media:
      enabled: true
      base-url: http://172.18.0.1:19490 # 本地 Docker bridge 上的 SSH 转发地址
      token: ${SIM_DEVICE_MEDIA_TOKEN}
      devices: [SIM00000000000000001, SIM00000000000000002, SIM00000000000000003]
```

配置变更仅影响新运行的媒体提供方式。已存在运行按持久化的 `provider` 继续处理；设备录像导入目录为 `recordDir/device-import/{runId}`，不进入公共 RTSP 录像看门狗。

## 分开配置采集源与输出

统一入口为 `deploy/fleet.json` 的 `camera`，当前默认：

```json
{
  "source": {"width": 1920, "height": 1080, "fps": 15},
  "photo": {"width": 1920, "height": 1080, "jpeg_quality": 2},
  "recording": {"width": 1280, "height": 720, "fps": 15, "crf": 20},
  "stream": {"width": 640, "height": 360, "fps": 15, "bitrate_kbps": 1200}
}
```

- `source` 控制 Gazebo 传感器及所有 RGB 订阅的输入尺寸与帧率。
- `photo` 控制设备端 JPEG 输出；`jpeg_quality` 为 FFmpeg 的 q:v，范围 1..31，数值越小质量越高。
- `recording` 控制设备本地 H.264 录像；`crf` 范围 0..51，数值越小质量越高、文件通常越大。
- `stream` 只控制观测 RTSP；码率单位为 kbps，maxrate 和缓冲上限按该值的 1.25 倍生成。平台注册的相机尺寸和帧率也取自此组。

尺寸必须为偶数，输出尺寸和帧率不超过采集源；当前支持的源上限为 1920×1080、30fps。不同宽高比按比例缩放并补黑边，保持完整视野。省略的输出字段沿用源参数；旧平铺 `width/height/fps` 配置继续使用原尺寸、帧率及原编码质量。

修改参数后，先结束现有任务并确认全部仿真机落地上锁；同步 `deploy/fleet.py`、`deploy/fleet.json`、`platform-camera/camera_config.py`、`platform-camera/camera-bridge.py` 和 `platform-camera/device-media.py`，依次执行 `deploy/drone.sh apply` 与 `deploy/install-device-media.sh`。前者重新生成传感器和观测注册信息并重启仿真，后者更新媒体代理配置。配置属于部署级设置，本轮不增加任务页面的分辨率选择。

运行开始时在 manifest 的 `mediaConfig` 保存四组配置，代理重启续录仍使用原输出参数；采集源发生变化时停止旧运行整理并保留已有媒体。旧 manifest 没有快照时按当时部署参数恢复，并写入明确提示。照片和录像清单保存 FFprobe 测得的 `width/height`，录像另有 `frameRate`；回传、归档和播放器沿用现有接口。

## 协议与恢复

接口统一为 `/v1/devices/{deviceNo}/runs/{runId}`，使用 Bearer 凭证。

| 请求 | 功能 |
| --- | --- |
| `POST /` | 下发 `waypoints` 相机配置并准备录像，同一运行与配置幂等 |
| `GET /` | 读取采集状态与文件清单 |
| `POST /finish` | 登记结束意图，确认落地上锁后停止 |
| `GET /files/{filename}` | 停止后的清单文件，支持 Range、SHA256 ETag |
| `POST /ack` | 按文件名及 SHA256 确认服务器已归档 |

manifest 和原始文件保存在 `media/device/{runId}`。服务重启保留旧文件并续录新分段；分段编号留出缺口，让现有回放系统不跨越中断推算连续拍摄时间。过期到点事件记录拍照失败，不拿当前位置画面补拍旧航点。归档后保留设备副本，当前未启用自动清理。

后端保留失败的 `.part`，按 5 秒至 5 分钟间隔重试；已入库文件不重复上传。所有媒体继续使用现有租户、任务运行归属和设备访问校验，不采用设备返回的任意下载地址。

## 最小验证

```sh
python3 platform-camera/test_device_media.py
python3 platform-camera/test_camera_config.py
```

代理测试覆盖幂等、到点与自动拍照、断连继续录制、落地结束、Range、归档确认和重启续录。后端针对 `SimDeviceMediaServiceTest`、`SimDeviceMediaClientTest` 验证准备状态、回传重试、幂等归档、断点续传和完整校验。
