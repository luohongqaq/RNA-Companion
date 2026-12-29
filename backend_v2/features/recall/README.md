# 回复前的记忆召回

想知道一次对话实际会查哪些记忆，先看 [runtime.py](runtime.py) 装了哪些服务，再看 [RecallService.recall()](recall_service.py) 怎么调用它们。当前正式回复通过 [RecallContextInputProcessor](input_processors/context.py) 准备共用执行上下文 `RecallExecutionContext`，并发调用 [MemoryRecallService](branches/memory/memory_recall_service.py) 与 [UserProfileRecallService](branches/user_profile/user_profile_recall_service.py)，各自独立降级后合并送入同一次总结。

## 等多久，超时后交付什么

双路选材并行，共享 10 秒搜索时限。强制交卷、总结和数据库提交都要在召回入口起算的 30 秒内完成。总结首答与纠错共享 10 秒。硅基流动国际版 Gemma 4 26B 预设只分配日记和聊天回复。召回总结未单独分配时沿用默认连接，默认模型为 `glm-5.3-flashx`。

总结失败时优先保留已交卷且确实选中了材料的 `selection_summary` 和对应缺口。没有可用判断就交付未完成，模型明确返回 `null` 则尊重空选。回复按回合和输入版本回读结果，所以降级成功同样保存为 `READY`，诊断原因单独记录。数据库也超时时允许直接进入回复准备，遗留快照由过期回收任务释放。

## 停机后如何恢复

正常停机时，派发器把 `job_runner_stopped` 传给正在执行的阶段。未完成的召回释放快照，并记录停机原因。只有相同输入版本、相同任务且领取代次增加时，才会重新取得快照并从头召回。已完成的召回直接复用，用户取消的召回不会因重启自动恢复。进程突然中断时，仍在运行态的进度沿用原有快照和搜索期限。

## 如何排查一次慢召回

在日志库按 `turn_id` 找到回合，再用 `input_version`、`recall_id` 和 `epoch` 区分追加消息与任务恢复。两条选材分支共用模型时，按 `branch` 区分请求。看到 `recall.summary_fallback` 后，还要核对 `delivered_branches` 和后续的 `recall.completed`，确认有几份判断进入了已提交的结果。两条分支如何交卷见[双路选材与总结](../../../docs/wiki/13-在线召回/双路与总结.md)。

## 从哪一条业务开始读

[branches/](branches) 下的每个目录都是一条独立选材流程。以“上次面试我卡在哪了？先说结论”为例，两路会查不同的材料。

| 想弄清的问题 | 分支入口 | 继续往下看 |
| --- | --- | --- |
| 上次面试发生了什么 | [长期记忆召回服务](branches/memory/memory_recall_service.py) | [首屏预检索](branches/memory/preflight_service.py) 与 [选材循环](branches/memory/selection_service.py) 调用搜索、列表和展开工具，最终提交日记、事件卡或主题材料 |
| 用户平时希望怎样沟通 | [用户画像召回服务](branches/user_profile/user_profile_recall_service.py) | [画像选材循环](branches/user_profile/selection_service.py) 与 [首屏目录](branches/user_profile/input_processor.py) 决定直出目录或由[栏目工具](branches/user_profile/tools/read_category_handler.py)按需翻页 |

两个分支都可能把一条材料编号为 1。编号只在本分支、本轮选材中有意义。查看模型究竟见过哪条材料时，先找到对应分支的 `domain/numbering.py`，再按正式标识和快照版本读正文。

## 根目录负责什么

- [domain/](domain) 维护跨分支共用的主任务进度、执行上下文、通用步骤模型与短游标表；各分支自有状态保存在各自 `branches/<分支>/domain/progress.py` 中，通过 `recall_branch_progress.progress_json` 与 `recall_steps(recall_id, branch, step_index)` 独立持久化与断点重放。
- [selection/](selection) 统一生成工具声明和剩余时间提示。模型能使用哪些工具、如何验证交卷，由各分支自己的 `tools/` 决定。
- [召回进度服务](recall_progress_service.py) 管理任务、分支进度、步骤和恢复。[store/](store) 只管理召回自己的数据。记忆正文由 Memory 模块提供。
- [总结服务](recall_summary_service.py) 与 [总结输入处理器](input_processors/summary.py) 负责两路正文装填（独立容错降级）、自动附带去重日记并生成给回复模型的总结。提示词在根目录的 [prompts/](prompts) 下。
- 选材模型用 `unresolved` 记录还不能确认的细节。总结模型只整理已选材料，后端在总结成功后将有选材的分支提交的缺口附在正文末尾，一起保存到 `summary_text`。这样回复重试能读到相同的说明。空选分支的降级原因不进入回复，超出总字数上限的缺口整条跳过。

增加选材分支时，在 `branches/` 下放自己的召回服务、领域类型、提示词和所需工具。随后检查装配、进度恢复和总结输入。单独增加一个目录不会让正式回复自动调用新分支。
