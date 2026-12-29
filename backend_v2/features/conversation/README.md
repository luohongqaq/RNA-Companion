# conversation

对话模块持有对话、上下文窗口、回合、消息和回复任务。它驱动后台摘要流程，并提供冻结原文。

公开数据在 [contracts/conversation](../../contracts/conversation/__init__.py) 按对话、窗口、消息、事件、封存、回合上下文和窗口原文分组。服务与仓储直接使用同一份契约。调用方统一从 `contracts.conversation` 导入。

## 目录

    conversation/
      __init__.py                 包根公开入口与迁移
      domain/
        conversation.py           归档对话的写入限制
        message.py                输入限制、幂等操作名和游标编解码
        window.py                窗口标题规范化
        seal.py                   封存和收消息时的业务限制
        pagination.py             分页默认值、上限和范围检查
        reply_job.py              回复任务、阶段转移和重试上限
      recall.py                   召回端口
      stub_recall.py              空召回实现
      conversation_service.py     对话服务
      message_service.py          消息读写、重试与取消
      context_service.py          回复与压缩的上下文查询
      event_service.py            事件补读与等待
      runtime.py                  装配仓储、服务与两个派发器
      reply_processing.py         领取、执行和收尾回复任务
      handoff_service.py          完整轮结束后按用量和摘要状态推进换窗
      conversation_store.py       对话仓储端口
      conversation_store_sqlite.py 对话仓储的 SQLite 实现
      reply_job_store.py          回复任务仓储端口
      reply_job_store_sqlite.py    回复任务仓储的 SQLite 实现
      store/
        conversation/             对话查询、列表和最近聊天时间
        message/                  消息保存和历史读取
        window/                  窗口列表、命名、用量和切换
        context/                  回合上下文、窗口原文和继承材料
        event/                    事件补读与 SSE 续传共用的查询
        reply/                    回复任务、冻结输入与采用回复的事务脚本
        seal/                     封存请求的发起、完成、取消和读取
        orm_models.py             共享的 ORM 行
        mappers.py                ORM 行与领域对象的转换
      script/
        module_db_schema.py       建表脚本，按版本递增

## 调用入口

请求和后台派发各自使用自己的入口。

| 入口 | 干什么 | 谁调用 |
| --- | --- | --- |
| `ConversationService`（`conversation_service.py`） | 管理对话与窗口、查询最近聊天时间 | HTTP 路由、`app/container.py` 的装配 |
| `MessageService`（`message_service.py`） | 收消息、读消息、手动重试与取消 | 消息路由 |
| `ContextService`（`context_service.py`） | 读取对话、回合与窗口材料，判断摘要是否可用 | 容器向回复和压缩模块注入的回调 |
| `EventService`（`event_service.py`） | `list_events` 按游标补读，`wait_for_events` 等待通知或轮询超时 | 事件路由、SSE 事件流 |
| `ReplyJobSource` / `ReplyJobExecutor`（`reply_processing.py`） | 找活、领活 / 把领到的活干完：取输入 → 生成 → 采用 | 派发循环 `JobRunner` |
| `HandoffService`（`handoff_service.py`） | 完整轮采用后按用量和摘要状态推进换窗；受理手动封存（封存这一段 / 开新对话）、等摘要、取消 | 回复执行器、压缩执行器的回调、封存路由 |

压缩任务的扫描、领取和执行在 `context_compaction` 模块，本模块只提供它要的回调：窗口归属、冻结原文和"这份摘要还有没有用"。

请求面和派发面各自使用仓储。`MessageService.accept_message()` 在事务提交后叫醒派发器，
但它只握着装配时传进来的三个回调，不知道派发器是谁：`notify`（登记了新任务）、
`invalidate`（这个对话的输入变了）、`events`（有新事件要推给等待中的 SSE 连接）。
`cancel_reply()` 同样是提交之后才发事件通知和作废信号。

`reply_processing.py` 里的两个类对应派发器的两个抽象：找活只要 store，干活才要回复服务、
事件通知器和作废信号。分成两个类是为了让"只扫不执行"的路径不必知道生成，不是为了多一个名字。

- `ReplyJobSource.scan()` 先收回租约过期的任务，再列出可领的；`claim()` 领取一条。
- `ReplyJobExecutor.execute()` 的顺序：先续一次租 → 取输入（任务上有冻结的就用冻结的，没有就调
  `ReplyService.compose_prompt()` 现组一份并冻结到任务上）→ 带心跳地生成（到预算就取消并按超时失败）
  → 记下模型原文 → `adopt_reply()`。两段之间不开事务。失败当场收尾：`PermanentFailure` 直接转终态，
  其余异常走 `fail_reply_job()` 后继续抛出。

看到 `conversation_service.py` 时不要找 `execute`：回复不在请求里生成，它由派发循环驱动。
判据不是"哪个类更像业务"，而是"谁调用它、失败算谁的、它活多久"。

## 术语

- **job**：一条后台待办。回复任务存在 `reply_jobs`，压缩任务存在 `context_jobs`。
- 不叫 task：`asyncio` 里 Task 是协程的调度单位，两者同词会让 `runner.py` 读起来有歧义。
  job 是后台任务的行业词（Celery、Sidekiq、River 都这么叫）。

## 请求面的方法

对话和窗口查询由 `ConversationService` 提供。收消息、读消息、重试和取消由 `MessageService` 提供。

| 方法 | 作用 | 提交后做什么 |
| --- | --- | --- |
| `open_conversation` | 按角色取得或创建它在用的对话 | — |
| `list_conversations` | 列出角色的全部对话，带当前窗口和最后说话时间 | — |
| `read_conversation_summary` | 读一条对话的概览，已归档的也能读 | — |
| `accept_message` | 收一条消息：算指纹，写窗口、回合、消息、任务、回执 | 先 `invalidate`，再 `notify` |
| `get_reply_status` | 查询当前输入版本的回复和可执行操作 | 只读 |
| `retry_reply` | 失败后从原阶段继续，取消后重新生成，保留已有冻结输入 | 有任务被放回时 `notify` |
| `cancel_reply` | 取消当前回合还没落地的回复 | `events.publish`，再 `invalidate` |
| `get_last_chat_times` | 每个角色最近一次说话的时间 | — |
| `list_windows` | 按序号从新到旧取一页窗口 | — |
| `rename_window` | 给窗口起名字（`WindowTitle.parse` 在这里做） | — |
| `list_messages` | 按游标读消息，整条对话或单个窗口 | — |

分页的条数在服务里夹进 `1..PAGE_LIMIT_MAX`；时间用 `BackendTime.now()`。

`services.context` 提供查询回调，不走 HTTP。回复与压缩通过 `get_conversation` 取得对话所属角色，回复通过 `get_turn_context` 取得历史、当前输入和前驱窗口。压缩通过 `read_window_source` 读冻结原文和前驱材料，
`read_window_conversation_ids` 按窗口批量取对话归属。摘要任务的失败重试由压缩模块管理。

## 仓储接口与事务

| 端口 | SQLite 实现 | 脚本分组 | 负责的操作 |
| --- | --- | --- | --- |
| `ConversationStore` | `SQLiteConversationStore` | `store/` 下的 `conversation/`、`message/`、`window/`、`context/`、`seal/` 和 `event/` | 对话、消息、窗口、上下文、封存与事件读写 |
| `ReplyJobStore` | `SQLiteReplyJobStore` | `store/reply/` | 领取、租约、重试与取消、冻结生成输入、记录原文、采用回复和失败收尾 |

两个实现共享对话模块的 SQLite 数据库。读操作用 `db_session()`，写操作用 `transaction()`，仓储把已经开启的会话传给所属脚本。事务归入发起它的业务操作。收消息的脚本一次写入消息、待领回复任务及回执；采用回复的脚本一次写入回复并完成回合、任务和事件。

## 数据流

- 事件路由调用 `EventService`，消息路由调用 `MessageService`，对话和窗口路由调用 `ConversationService`。服务按操作选择仓储，提交后发送任务或事件通知。
- 前台派发器用 `ReplyJobStore` 领取、执行和写回，实际生成通过 `ReplyService`。
- 后台派发器从对话仓储查询窗口归属、冻结和前驱原文，通过压缩服务领取任务、生成摘要和保存结果。

## 表

结构以 `script/module_db_schema.py` 为准，按版本递增。

| 表 | 一行代表什么 |
| --- | --- |
| `conversations` | 一个角色的对话，按 `character_id` 唯一 |
| `windows` | 对话里的一段上下文窗口；最多一个 `current` |
| `turns` | 窗口里的一段回合；最多一个 `current` |
| `messages` | 回合里的一条消息；角色回复只有被采用的那条才落库，带模型选的 `pose_name`、`expression_name` |
| `reply_jobs` | "给这个回合产一条回复"的任务；带租约、`failure_count`、冻结输入 `frozen_input` 和模型原文 `raw_output` |
| `request_receipts` | 一次写请求的回执，保证同一 `request_id` 只受理一次 |
| `conversation_events` | 给前端的通知流水，`event_id` 是 SSE 续传游标 |

压缩任务 `context_jobs` 和快照 `context_snapshots` 由 `context_compaction` 建表和读写。

## 装配

`conversation.build_runtime()` 在同一数据库上装配对话和回复任务仓储。应用容器提供生成服务、压缩服务方法与并发池，通过对话运行时启动两个派发器。`build_runtime()` 返回服务集合与任务运行时。脚本和测试也可以直接用 `services = build(database)`，通过 `services.conversations` 操作对话，通过 `services.messages` 收发消息，通过 `services.events` 补读事件。

启动回复派发器时先收回上一个进程遗留的回复任务。事件通知器在事务提交后唤醒本进程的 SSE 等待者，其他进程写入的事件由轮询补读；它和作废信号都是 `shared/signals.py` 里 `KeyedNotifier` 的实例，由 `runtime.py` 建好传给服务。压缩派发器启动时同样收回上次停在执行中的摘要任务，那部分在 `context_compaction` 里。

## 依赖

- `conversation` → `reply`：只有 `reply_processing.py` 一处，执行器调 `ReplyService.compose_prompt()` 和 `produce_reply()`。
- `conversation` → `context_compaction`：只有 `handoff_service.py` 一处，交接服务读摘要状态、登记摘要并换窗。
- 两条边都是"驱动方拿被驱动方的服务"；需要数据时改传回调（压缩要读的原文和窗口归属由装配处传方法过去），不新增 import。
- 队列和并发槽由 `infrastructure/jobs` 提供。派发器和任务族交换的值、转移表、租约与退避算法在 `shared/jobs`。对话模块决定哪些回复任务可以领取、什么时候作废、怎样收尾。模块分工见[架构设计](../../../docs/wiki/架构设计.md)。
- 角色、对话之间不互相 import：容器把 `conversation_service.get_last_chat_times` 传给角色服务，把 `context_service.get_conversation`、`context_service.get_turn_context` 传给回复组装入口。

## 四条规则

1. **表结构以 `script/module_db_schema.py` 为准**。`store/orm_models.py` 是读写的第二份描述，两者一致性由 `tests/architecture/test_schema_drift.py` 校验。
2. **行对象不出 `store/`**。端口返回 `domain/` 里的领域对象；ORM 行只在包里出现。
3. **通知都在提交之后**。仓储返回时事务已经提交，这时才叫醒派发器、推事件；回滚了就没有通知。
4. **仓储按业务操作分组**。各端口及其 SQLite 实现在包根，事务脚本按操作主题放在 `store/` 或其子目录中。多个目录可以共用一个仓储。
