# Tasks-NPC

为工业自动化、机器人和智能物流实践设计的学习 Agent。按可用时间派发一个任务，记录作答和逐项反馈，用最新进度决定下一步。

**[学习进度与任务目录](learning/progress.md)** · [精简上下文](learning/context.json) · [Agent 规则](tasks-npc/SKILL.md)

## 使用

在装有本技能的 Codex 中说：

- `$tasks-npc 下一个任务，梯度 3`：从最新仓库摘要开始，安排约 60 分钟的练习。
- `$tasks-npc 继续当前任务`：按任务编号读取原题、验收标准和最近反馈。
- `$tasks-npc 提交成果：…`：按既定标准验收，更新学习进度和改进建议。

| 梯度 | 预计用时 | 任务范围 |
|---|---:|---|
| 1 | 10 分钟 | 短阅读与一个核心结论 |
| 2 | 30 分钟 | 复习和经验核对 |
| 3 | 60 分钟 | 新知识与小应用 |
| 4 | 90 分钟 | 独立设计与比较 |
| 5 | 120～180 分钟 | 有边界的探索 |

## 记录与换题

任务与反馈归入 `learning/tasks/<任务编号>/`，复盘归入 `learning/reflections/`。每次写入后自动提交脱敏记录，断网时保留本地进度，下次调用再同步。仓库公开，原始答卷、完整 SQLite、个人档案、附件和配置仅在本机保存。

换题先更新 `main`，只读精简摘要、复习点和当前指令。旧题正文、原答和推演不会重新加载。应用中的既有聊天消息仍保留。需要完全空白的聊天窗口时，在新聊天调用同一技能即可。可在仓库根目录的 `NEXT.md` 中写下一阶段的学习偏好（限 400 字）；自动生成的 `learning/` 由主记录端维护。

## 本机配置

依赖 Python 3.10+、Git 和可推送目标仓库的本机 Git 凭据。`tasks-npc/` 是技能包，`config.example.json` 是无凭据模板。在技能目录创建本地 `config.json`，设置 Python 路径、私有数据目录和独立 Git 克隆的绝对路径。默认关闭发布；只有指向自己有写入权限的专用仓库并核实公开范围后才启用 `repository.enabled`。同步使用分支 `main` 和 `origin`，要求至少已有一次代码提交。

首次空档案运行 `python scripts/store.py init`。已有档案直接运行 `python scripts/store.py context --next`，需要补推时运行 `python scripts/store.py sync`。详见[记录与恢复规则](tasks-npc/references/storage.md)。
