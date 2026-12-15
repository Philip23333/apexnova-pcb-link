# 工作区约定

本文件适用于本仓库及其子目录。

## 工作区入口

- 本仓库路径为 `C:/workspace/wmf_wksc/apexnova-pcb-link`，所属工作区容器为 `C:/workspace/wmf_wksc/StageRobot`。
- 在本机处理该项目时，读取并遵循 `C:/workspace/wmf_wksc/StageRobot/AGENTS.md` 中的公共约定、本机环境配置和最小测试范围。
- 本仓库独立管理 Git 历史，当前本地 `master` 跟踪 `origin/master`，远端为 `https://github.com/Philip23333/apexnova-pcb-link.git`。

## 合并与冲突决策

- 拉取前保留未提交改动，优先快进，分叉时合并并保留双方提交历史。
- 不涉及业务取舍的机械冲突可直接处理。涉及业务取舍的部分交给用户决定，包括飞行控制、板端协议、任务流程、补传和日志保留策略。
- 提供具体文件、双方行为差异、可选方案及影响，保留合并现场，并继续完成不依赖该决定的工作。
- 按用户已授权的范围完成相关检查、提交和推送，已明确的环境配置直接使用。

## 本机运行入口

- PCB 源码位于 `apexnova-ssh/fleet-adaptation/pcb-sim`，本机观测页为 `http://127.0.0.1:5196/`，启动入口为源码目录下的 `dashboard.py`。
- 板端 SSH 使用 WSL Ubuntu 中的 `/home/ubuntu/.ssh/c12/config` 和别名 `c12-board`。
- 本机部署辅助文件位于 `C:/workspace/wmf_wksc/StageRobot/.local/pcb-migrate`，凭据内容留在本机配置文件中。

## 实施文档维护

- 从 [README](README.md) 进入 docs 下七份现行文档。架构、接口、日志和部署变化随代码更新对应专题，重要决策记录原因及影响。
- 配置变更同步检查默认值、中文用途、单位、允许范围、覆盖顺序和生效方式。跨端对应关系集中维护在 [三端配置指南](docs/02_三端配置指南.md)。示例使用占位符，凭据保存在运行环境。
- 重要验收追加至 [测试与验收](docs/07_测试与验收.md)，写明日期、设备、环境、版本、结果和待验证项。分别记录仿真、隔离、台架及实飞证据。
- 日常修改通过 Git 追溯。移除过时说明前迁移有效结论，检查仓库内及跨仓库引用。历史证据使用固定提交链接。
