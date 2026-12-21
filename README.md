# ApexNova PCB 板端调度程序

天枢 API 通过 Prime 向 PCB 调度器提交任务包、查询运行快照并获取原图。板端负责设备适配、运行记录和日志缓存。SSH 用于部署与观测。支持 SITL 仿真与 VKFly 实飞。NJ535S 四航点单拍已完成一次实飞验收，定距拍照已通过板端预检，详见 [测试与验收](docs/07_测试与验收.md)。

## 从这里开始

1. 进入 [pcb-sim](apexnova-ssh/fleet-adaptation/pcb-sim/README.md)，先执行 `python3 -B -m unittest test_configuration` 检查本地配置加载。板端部署按运维文档核对外部依赖。
2. 使用客户端账号访问 `https://ts.jieduanzhe.com/ct/pcb-dashboard/{设备SN}`。本地开发访问 `http://127.0.0.1:5174/pcb-dashboard/{设备SN}`。
3. 从 [调度器](apexnova-ssh/fleet-adaptation/pcb-sim/pcb/server.py)、[Prime 业务连接](apexnova-ssh/fleet-adaptation/pcb-sim/pcb/prime_business.py)、[板端代理](apexnova-ssh/fleet-adaptation/pcb-sim/pcb_board/) 或 [观测工具](apexnova-ssh/fleet-adaptation/pcb-sim/tools/) 进入源码。仿真机队单独参见 [环境说明](apexnova-ssh/fleet-adaptation/README.md)。

## 实施文档

- [系统架构与ADR](docs/01_系统架构与ADR.md)
- [三端配置指南](docs/02_三端配置指南.md)
- [Prime通信协议](docs/03_Prime通信协议.md)
- [硬件适配与协议](docs/04_硬件适配与协议.md)
- [日志模块设计](docs/05_日志模块设计.md)
- [部署与运维](docs/06_部署与运维.md)
- [测试与验收](docs/07_测试与验收.md)

厂家协议与 XML 见 [VKFly 原始资料](资料/VKFly_doc/)。
