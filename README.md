# ApexNova PCB 链路仿真

PCB 调度服务接收平台提交的 mission_pack，结合飞控遥测判断到点并调度云台拍照。独立观测页读取任务运行记录，展示命令、遥测、云台动作和成片结果。

- [PCB 调度服务与观测页](apexnova-ssh/fleet-adaptation/pcb-sim/)
- [飞控与云台仿真部署说明](apexnova-ssh/fleet-adaptation/README.md)
- [PCB 总调度仿真方案](资料/修改报告/PCB总调度仿真方案.md)
- [26 航点任务运行记录](资料/修改报告/PCB链路仿真任务26航点运行记录.md)
- [VKFly 消息和命令定义](资料/VKFly_doc/)

部署脚本面向已有的 ArduPilot SITL、Gazebo Harmonic 和 Docker 仿真环境。飞控适配需要原环境的基础适配模块、MAVLink 编解码模块及 Node.js 依赖。PCB 服务使用仿真环境的 Python、pymavlink、Gazebo Python 绑定和 Pillow。平台、媒体和中继配置由部署环境提供，观测页由 PCB 侧单独安装。
