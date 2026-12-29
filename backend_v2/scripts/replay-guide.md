# V2 回放评估指南

单测能保证接口不崩溃、状态机不乱序，但保证不了真实对话里“她还是她”、长期记忆与用户画像能否在正确时机被回忆起来。`scripts/replay_eval.py` 把真实历史对话表（`messages.xlsx`）按原始历史时间轴重放进新版 V2 后端，逐轮记录回复、双路在线召回（长期记忆 + 用户画像）、注入回复提示词的记忆总结、以及四条记忆链（daily / event / topic / profile）的产出与耗时。

本机自用，回放库与产物均放在 `var/` 下，不进版本库。

---

## 一次回放做了什么

1. **读取源表**：按 `session_id` 分组并按 `created_at` 排序，逐条整理用户发言及其紧随其后的原回复时间。
2. **托管隔离 V2 后端**：脚本在进程内启动独立 FastAPI 应用，强制覆盖 `RNA_V2_DATA_ROOT`、`RNA_V2_QDRANT_DIR`、`RNA_V2_LOG_DB_PATH` 并开启 `RNA_V2_MEMORY_ENABLED=1`，绝不碰日常 `memory_record/database`。
3. **自动登记角色**：自动将 `resources/characters/` 中匹配的角色（默认 `char_ae0eda80`，也可传角色名如 `deepseek`）登记到隔离库的 `characters` 表，不移动或改写磁盘上的角色包目录。
4. **保持原始历史时间轴**：仅对业务消息、召回提示词时间锚点、回复当前时间、留存冷却与记忆元数据注入历史时间；任务租约、重试退避、搜索倒计时和 `logs.sqlite3` 仍用真实墙钟时间。
5. **逐轮回放与跨日降冷**：跨入新的历史当地日期时调用 `MemoryRetentionService.cool_character_event_cards(character_id, today=历史日期)` 推进冷热池衰减；每轮发送带 `client_created_at` 的消息并等待回复落地，立即刷盘。
6. **段末手动封存与等待记忆**：每段结束调用 `POST /api/v1/conversations/{conversation_id}/seal`（`target="window"`），等待交接摘要换窗，再等待 `window_sealed_events`、`memory_jobs` 和 `memory_event_deltas` 全部处理完毕后进入下一段，使下一段既继承交接摘要，又能召回上一段产出的记忆与用户画像。

时间注入覆盖位置：

| 位置 | 历史时间处理 |
| --- | --- |
| 用户消息 `messages.created_at` | 源表用户发言时间（转 UTC 落库） |
| 角色回复 `messages.created_at` | 源表对应原回复时间；缺失时退回该轮用户发言时间 |
| 对话 / 窗口 / 回合时间 | 跟随首末消息与段末历史进度 |
| 召回查询生成与记忆选材 | `NOW` / `BACKEND_LOCAL_DATE` / `BACKEND_UTC_OFFSET` 使用本轮用户历史时间；搜索倒计时仍用墙钟 |
| 召回记忆总结 | 附加历史 `NOW` / `BACKEND_LOCAL_DATE` / `DATE_GUIDANCE` |
| 召回完成时间 `turn_recall_progress.completed_at` | 使用本轮用户历史时间，使留存服务的“近期命中防误冷”按历史时间轴比较 |
| 回复提示词当前时间 | V2 原生 `ReplyInputProcessor.render_current_time()` 接收本轮用户历史时间 |
| 记忆正文日期与元数据 | `memory_date`、`acquire_date`、`acquired_at` 自动由历史消息推算；`published_at` / `updated_at` 跟随历史进度 |
| 独立事件卡留存冷却 | 跨历史日期触发且后台轮询默认按当前历史进度日期评估 |

---

## 运行方式

在 `backend_v2/` 目录下运行，务必使用独立的 `--data-root` 和 `--output`：

```powershell
python scripts\replay_eval.py `
  --xlsx ..\backend\var\messages.xlsx `
  --data-root var\replay-v2\db `
  --output var\replay-v2\out
```

快速冒烟（例如跳过第 1 段，只跑段 3 和段 5 共 2 段，或配合 `--max-turns-per-segment` 限制每段轮数）：

```powershell
python scripts\replay_eval.py `
  --xlsx ..\backend\var\messages.xlsx `
  --data-root var\replay-smoke\db `
  --output var\replay-smoke\out `
  --skip 1 --limit 2 --max-turns-per-segment 3
```

### 常用参数

| 参数 | 说明 |
| --- | --- |
| `--xlsx` | 历史对话表路径（`--report-only` 时可省略） |
| `--data-root` | 独立回放库与 Qdrant / 日志目录，禁止指向 `memory_record/database` |
| `--output` | 产物输出目录，默认 `backend_v2/var/replay-out` |
| `--character` | 角色 ID 或角色名，默认 `char_ae0eda80` |
| `--limit N` | 最多回放 N 段，`0` 表示跑到结尾 |
| `--skip N` | 跳过前 N 段，便于分批接力或定点冒烟 |
| `--max-turns-per-segment N` | 每段最多回放前 N 轮，`0` 表示完整回放 |
| `--resume` | 续跑同一份回放库与产物（自动核对清单与已完成前缀） |
| `--report-only` | 仅从已有回放库重算 `replay_memory_readiness.json` |
| `--compare-with <dir>` | 对照组产物目录（兼容旧版与 V2），每轮同步刷新 `compare.html` |
| `--label <name>` | 本次回放在对比页中的展示名称 |
| `--wait-memory-timeout <sec>` | 每段封存后等待四条记忆链完成的最长秒数，默认 300 |
| `--env-file <path>` | 额外的模型覆盖配置（如 `scripts/gemma-local.env`），仅对本次回放进程生效，不改 `.env` |

### 使用本地 Gemma 4-27B 混合链路回放

先复制 `scripts/gemma-local.env.example` 为 `scripts/gemma-local.env`（不入库），填入本地 Gemma 端点地址与云端 GLM 密钥（用于 Compaction 和 Event/Topic/Profile 生成），然后运行：

```powershell
python scripts\replay_eval.py `
  --xlsx ..\backend\var\messages.xlsx `
  --env-file scripts\gemma-local.env `
  --data-root var\replay-gemma4\db `
  --output var\replay-gemma4\out
```

启动时会打印一行 `模型路由：reply=... | recall_summary=... | daily=... | memory=... | compaction=... | review/search=...`，便于确认每一段都走到了预期模型。

### 单独生成并排对比页

```powershell
python scripts\replay_compare.py `
  --a ..\backend\var\replay-baseline\out `
  --b var\replay-v2\out
```

---

## 产物说明

| 文件 | 用途 |
| --- | --- |
| `replay.html` | 可直接在浏览器打开的回放页；顶部可展开已发布的 `daily`/`event`/`topic`/`profile`，每条回复下可展开双路召回明细、工具轨迹与注入正文 |
| `compare.html` | 与 `--compare-with` 指向目录并排的回复对比页 |
| `replay_metrics.csv` | 每轮一行指标（含记忆/画像选中数、召回耗时、称谓统计与回复耗时） |
| `replay_turns.json` | 兼容旧版六列格式的全量轮次 JSON（含 V2 双路召回审计） |
| `replay_memory_readiness.json` | 窗口封存交接耗时与四条记忆链（daily/event/topic/profile）的就绪指标 |
| `replay_transcript.md` | 纯文本 Markdown 对话稿 |
| `replay-conversation.txt` | 当前复用的对话 ID |
| `replay-run.json` | 本次回放配置清单，用于 `--resume` 校验 |
