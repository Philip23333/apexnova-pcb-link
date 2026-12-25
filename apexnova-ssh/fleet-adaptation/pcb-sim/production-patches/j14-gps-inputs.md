# J14 多路 GPS 配置

在已运行 UART4 的 C12 J14 服务源码上应用 `j14-gps-inputs.patch`。部署前后核对 `/usr/local/lib/j14-gpio/j14_service.py` 的 SHA-256。

- 补丁前 `bbc7b2d7e0337da5120647c45275efcbdca60249f36a7138b5016b3b8f4591c7`
- 补丁后 `9db6737be978ae4b8b2dfc1186e8493f644b09f167f2710f34ced917dac1579b`

将 `c12-gps-inputs.json` 中的 `flight.j14` 字段合并到调度启动使用的 `conf/task-scheduler.json`。

```json
{
  "_说明_gps_input_ids": "GPS_INPUT 实例优先顺序，首个有效定位用于任务校验",
  "gps_input_ids": [1, 2]
}
```

编号是 0–255 的不重复整数。按数组顺序选择报文有效、帧龄符合当前阶段限制、`fix_type` 为 3–6 的首路。设备覆盖配置优先，省略字段或使用空数组时沿用原有单帧读取方式。J14 状态快照的 `gps_inputs` 保存每路最新记录，原有 `latest` 字段继续提供给其他消费者。

同时更新 J14 服务和 PCB 调度代码，重启 `j14-gpio.service` 和 `apexnova-pcb-scheduler.service` 后生效。核对 J14 快照包含配置的实例，再检查调度优先使用主路，主路失效时使用备选，两路失效时拒绝导航校验。
