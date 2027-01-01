---
name: goal-oriented
description: 目标导向长任务工作流。目标不是一句话，而是多轮只读对齐对话沉淀出的精确导向。先用【对齐结论】逐轮固化结论，再用【目标固化】冻结导向/约束/验收清单，之后每轮必须输出【目标复核】逐条核对；缺块/缺条目/缺证据会被 Stop hook 拦截。防止上下文压缩后目标丢失、幻觉、目标被偷换。
---

# goal-oriented

LongRun 的目标导向层。适用于任何长任务、多阶段改造、跨会话任务、需求需要
“对齐颗粒度”的任务。

**核心命题**：长任务的目标不是一句话，而是**多轮只读对齐对话**里与用户逐条
确认后沉淀出来的**精确导向**。上下文被压缩 / 熔断后，聊天里的导向最先丢失，
模型会转而优化「好测量的局部指标」——本 skill 用 `goal.json` + hook 强制回灌
+ Stop 门禁防止这件事。

## 数据落在哪

```text
<项目根>/.longrun/<profile>/goal.json
  phase       aligning | active | achieved
  direction   精确导向原文（多行：做什么、做成什么样、不做什么）
  constraints 约束 / 非目标 / 禁区
  decisions   对齐结论 [{id: D1, text, session_id, turn_index, at}]   ← 多轮只读对齐沉淀
  criteria    验收清单 [{id: A1, text, status: pending|done, evidence, updated_at}]
  source      固化来源 {session_id, turn_index}
  last_review 最近一次【目标复核】{turn_index, at, done, pending}
  revision    修订号
```

写盘只由 hook（Stop / `/longrun-goal`）或 `LongRunAgent` API 执行；模型在只读
对齐阶段**不需要写权限**，只要在回复里输出结构化块。

## 三阶段

```text
aligning（只读对齐，多轮）
  └─ 每轮回复末尾输出【对齐结论】块 → Stop hook 累积进 decisions（带轮次溯源）
  └─ 每轮 UserPromptSubmit 回灌「已确认结论」到上下文
        │ 用户确认完整精确导向
        ▼
active（已固化）
  └─ 输出【目标固化】块（或用户 /longrun-goal set|freeze）→ phase=active
  └─ 每轮注入：完整精确导向 + 全部对齐结论 + 约束 + 验收清单
  └─ 每轮回复末尾必须输出【目标复核】块（逐条覆盖 + done 带证据）
        │ 全部验收项 done（且有证据）
        ▼
achieved（全部完成，Stop 不再拦截）
```

## 1 · 对齐阶段（aligning，只读）

- 保持**只读**：调研、提问、对齐颗粒度，不写文件、不改代码
- 每轮结束前，把**本轮用户确认的结论**写进回复末尾：

```text
【对齐结论】
- 用户确认：模块只做 X，不做 Y
- 用户确认：验收以量产 BOM 可采购为准，不以走线好看为准
```

- 一行一条；只写**用户明确确认过**的，不要把自己的猜测写成结论
- Stop hook 自动追加进 `decisions`（同文去重，带 `session_id + turn_index`）；
  下一轮起每轮注入的 brief 都会带上这些结论——上下文被压缩也不会丢
- 对齐阶段不要求【目标复核】，也**不要**提前输出【目标固化】

**精确导向至少要覆盖**（对齐时逐项和用户敲定）：

| 要素 | 说明 |
|------|------|
| 做什么 | 交付物是什么、给谁用、做成什么样算“对” |
| 不做什么 | 非目标、禁区、明确排除的方案 |
| 约束 | 平台/成本/工艺/兼容性/时间等硬约束 |
| 验收口径 | 每条验收如何验证（命令、文件、测试、可复现证据） |

## 2 · 固化（对齐完成，用户确认后）

只有**用户明确确认完整导向**后，才在回复末尾输出：

```text
【目标固化】
导向：
<多行精确导向原文：做什么、做成什么样、不做什么；直接写用户确认过的口径>
约束：
- <约束 / 非目标 / 禁区>
验收：
- <可验证的验收标准 1>
- <可验证的验收标准 2>
```

- `导向：` `约束：` `验收：` 三节；`验收：` 至少一条，每条必须**可验证**
- Stop hook 校验：缺导向 / 缺验收 / 占位符（`<...>`）/ 口语化空话 → 拦截一次要求补齐；合格则写入 `goal.json`，`phase → active`，记 `source` 轮次
- 用户也可以直接 `/longrun-goal set`（同样分节格式）或 `/longrun-goal freeze`（把已有草稿固化）
- 固化后**模型不能改写**导向、约束或验收清单

## 3 · 执行阶段（active，强制目标导向）

每轮 `UserPromptSubmit` / `/yes` 都会把下面的 brief 注入上下文（不是摘要一句话）：

```text
【LongRun 目标（已固化 · 1/4 完成）】
精确导向（多轮只读对齐后固化；状态以 goal.json 为准，上下文被压缩后以本段为准，不得凭记忆改写）：
...
约束 / 非目标：
- ...
对齐结论（已确认，不得推翻；共 3 条）：
- D1 ...
验收清单（逐条可验证；不得偷换、删除或弱化验收项）：
- [x] A1 ... —— 证据：...
- [ ] A2 ...
```

**每轮结束前**必须在回复末尾逐条复核：

```text
【目标复核】
A1: done | 证据：pytest tests/test_x.py -q → 12 passed
A2: pending | 原因：Cadence 未安装，尚未跑通仿真
```

规则：

- **逐条覆盖**所有验收项（A1..An），缺任何一条都会被 Stop hook 拦截
- `done` 必须附**可复现证据**（命令输出、测试名、文件路径、截图路径）；
  证据为空 → 拦截；「基本完成」「应该可以」不算证据
- `pending` 写清原因和下一步；如实标记，不要为了过门禁虚报 done
- 复核只能更新 status / evidence；**不能改文字、不能增删条目**
- 全部 `done` → `phase=achieved`，之后 Stop 不再要求复核
- 上下文被压缩 / 换会话后：**以注入的 brief 为准**，不要凭聊天记忆重述目标

## 用户命令：`/longrun-goal`

| 命令 | 作用 |
|------|------|
| `/longrun-goal` | 查看目标 / 对齐结论 / 验收清单 |
| `/longrun-goal set` + 分节正文 | 直接固化（`导向：` / `约束：` / `验收：`） |
| `/longrun-goal freeze` | 把对齐草稿固化为 active |
| `/longrun-goal decision <结论>` | 手动追加一条对齐结论（仅 aligning） |
| `/longrun-goal add <验收标准>` | 追加验收项（A 编号递增） |
| `/longrun-goal done A1 <证据>` | 手动勾选（必须带证据） |
| `/longrun-goal reopen A1` | 重置为 pending |
| `/longrun-goal clear` | 清除目标与验收清单 |

## Python API / CLI

```python
from workflow_manager import LongRunAgent
agent = LongRunAgent(root=项目根)

agent.set_goal(direction, criteria, constraints)   # 固化（phase=active）
agent.get_goal()                                    # 读取 goal dict
agent.check_goal("A1", "pytest -q → 12 passed")     # done 必须带证据
agent.check_goal("A1", done=False)                  # 重置 pending
agent.add_goal_criterion("...")                     # 追加验收项
agent.add_alignment_decision("...", turn_index=3)   # 追加对齐结论（仅 aligning）
agent.freeze_goal()                                 # 固化草稿
agent.clear_goal()
agent.render_goal_brief()                           # 注入用 brief
```

```text
agent-longrun goal set "<精确导向>" --criterion "<验收1>" --criterion "<验收2>" [-r 项目根]
agent-longrun goal show [-r 项目根]
agent-longrun goal check A1 "<证据>" [-r 项目根]
```

## 反模式

- ❌ 把目标写成一句话 / 一个标题，丢掉多轮对齐得出的精确口径
- ❌ 没和用户对齐就输出【目标固化】，或把自己的猜测写进【对齐结论】
- ❌ 对齐阶段就动手改文件（应保持只读）
- ❌ 固化后偷换导向：缩小范围、弱化验收项、用“改了 N 个文件 / 跑通了某脚本”
  这类代理指标替代验收
- ❌ 复核时漏条目、done 不写证据、把 pending 虚报成 done
- ❌ 上下文压缩后凭聊天记忆重述目标，而不是读注入的 brief / `goal.json`
- ❌ 试图用【目标固化】块改写已固化目标（会被 Stop 拦截；变更只能由用户命令/API）
- ❌ 为了“过门禁”在【目标复核】里编造证据

## 验收清单（本 skill 自身）

- [ ] 对齐阶段每轮都有【对齐结论】块，只写用户确认过的结论
- [ ] 固化前用户明确确认过完整导向；【目标固化】含 导向 / 约束 / 验收 三节
- [ ] 每条验收标准都可验证（有可复现证据口径），不是“简单/好用/合理”
- [ ] 执行阶段每轮回复末尾都有【目标复核】，逐条覆盖所有 A 编号
- [ ] 标 done 的条目都带可复现证据；pending 写明原因与下一步
- [ ] 没有改写导向、删除或弱化验收项；变更都经用户 `/longrun-goal`
- [ ] 上下文压缩 / 换会话后，汇报内容与注入的 brief 一致
