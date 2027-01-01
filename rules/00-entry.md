# 00 · 长任务入口

> 作用：判断当前请求是否进入「长任务模式」。
> 未进入长任务模式时，不要滥用 `LongRunAgent`；简单问答直接回答。

## 判定条件

满足任意一条，即进入长任务模式：

- 用户明示「长任务 / 务必完成 / 分阶段 / 继续上次 / 断点续传」
- 预计需要多轮工具调用，或单轮可能撞到 token 上限
- 需要修改 2 个及以上历史文件
- 涉及「调研 → 设计 → 实施 → 验证」完整链路
- 需要跨会话、跨机器接着做

## 进入后必须做的五件事

1. **确认项目根**：`LongRunAgent(root=项目根)`，状态与记忆都绑定它
2. **先检索**：调用 `search_memory`，或 `LongRunAgent.start_task()`（内部已强制先检索）
3. **建状态**：任务进入 `in_progress`，读写门禁默认 `read_only`；
   `start_task()` 不接受 `access_mode`，不存在启动即写
4. **固化目标**：长任务的目标不是一句话，而是多轮只读对齐沉淀出的**精确导向**，
   落在 `<state_dir>/goal.json`（细则见 `skills/goal-oriented/SKILL.md`）：
   - 对齐阶段（只读）：每轮回复末尾输出 `【对齐结论】` 块，Stop hook 自动累积进
     `decisions`（带轮次溯源）；每轮 UserPromptSubmit 回灌已确认结论
   - 用户确认完整导向后：输出 `【目标固化】` 块（`导向：`/`约束：`/`验收：`）或
     用户 `/longrun-goal set|freeze` 固化；固化后模型不能改写导向/验收项
   - 执行阶段：每轮回复末尾必须输出 `【目标复核】` 逐条覆盖所有验收项，`done`
     必须带可复现证据；缺块/缺条目/缺证据会被 Stop hook 拦截
   - 上下文被压缩后以 hook 回灌的 brief 为准，不得凭聊天记忆重述目标
5. **再动手**：任何写操作前确认门禁已通过 `enable_writes(原因)` 解锁；
   只有 `in_progress` 状态可以解锁

项目根决定两处数据：

```text
<项目根>/.longrun/state.json             热状态（唯一权威）
<项目根>/.longrun/checkpoint_journal.json 待归档凭证（post-commit）
<项目根>/.longrun/<profile>/goal.json    精确导向 + 对齐结论 + 验收清单
<项目根>/memory.db                      冷记忆索引
<项目根>/raw_data/<id>/raw.txt          冷记忆原文
```

## 禁止

- 没确认项目根就开始长任务
- 没检索记忆就宣称「没有历史方案」
- 没建状态就开始多阶段改造
- 长任务没固化精确导向（目标 + 约束 + 验收清单）就动手
- 固化后用模型输出块偷换导向、删除或弱化验收项
- 用「基本完成 / 改了 N 个文件」这类代理指标代替可验证验收证据
- 用聊天里的自然语言断点，代替 `save_memory` 落盘
- 在 `start_task()` 里指定 `access_mode=writable`（会直接报错）

## 与其它规则的关系

| 规则 | 负责 |
|------|------|
| `01-memory-first.md` | 任务开始前查什么、怎么查 |
| `02-checkpoint-archive.md` | 中断/阶段完成时写什么、什么顺序 |
| `03-execution-boundary.md` | 状态机与读写门禁 |
| `skills/goal-oriented/SKILL.md` | 目标导向：精确导向 / 对齐结论 / 目标复核 |
