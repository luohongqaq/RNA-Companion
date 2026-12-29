# Memory 模块导读

## 从调用方找入口

| 要查的问题 | 服务 | 调用入口 |
| --- | --- | --- |
| 窗口封存后谁登记任务，失败后怎么重试 | [MemoryProductionService](memory_production_service.py) | [运行时轮询](runtime.py)和[窗口接口](../../app/routes/windows.py) |
| 用户能看到哪一版日记或主题 | [MemoryQueryService](memory_query_service.py) | [正式记忆接口](../../app/routes/memories.py) |
| 召回如何按固定版本翻页、展开和保护历史 | [MemorySnapshotService](memory_snapshot_service.py) | [快照读取和清理](store/snapshot) |
| 在线语义检索如何限制精排费用 | [MemorySemanticSearchService](memory_semantic_search_service.py) | [两路快照检索](vector/qdrant_snapshot_search.py) |
| 向量库如何从正式数据恢复 | [MemoryIndexRebuildService](memory_index_rebuild_service.py) | [MemoryRuntime.rebuild_indexes](runtime.py) |

各服务共享记忆模块的仓储规则。查询服务在启动时单独装配，关闭生产仍可读取正式内容。重建服务按需创建，需要已启用的向量仓储。

## 沿一次生产任务读代码

1. [生产服务](memory_production_service.py)消费封存事件，通过[窗口任务构造器](window_task_builder.py)按日期登记 Daily 和 EventCard，按窗口登记用户画像。事件发布后，按角色登记有待结算增量的 Topic 任务。
2. [运行时](runtime.py)装配轮询器、派发器和生成器。[任务执行器](memory_processing.py)负责领取、续租、推进阶段和失败退避。
3. 在 [日记](production/daily)、[事件卡](production/event)、[主题](production/topic) 或[用户画像](production/user_profile) 中打开 `generator.py`。同目录的 `input_processor.py` 准备材料和编号，`prompts/` 定义模型协议，`output_parser.py` 还原编号并检查结果。共用的模型调用与中断恢复见 [production/base.py](production/base.py)。
4. [领域模型](domain)维护进度、正文和合并规则。[SQLite 仓储](memory_store_sqlite.py)管理事务，[事务脚本](store)按任务、日记、事件和主题划分。应用使用[公开契约](../../contracts/memory)。

## 向量索引与关联检索

[vector/](vector) 管理文档与查询的向量编码、索引写入、查询和清理。[retrieval/](retrieval) 通过 [MemoryIndexStore](vector/index_store.py) 获取命中，再核对正式版本、合并候选和精排。具体客户端在 [runtime.py](runtime.py) 装配。

事件卡命中与正式记录见 [domain/event/retrieval.py](domain/event/retrieval.py)，主题命中与绑定导航见 [domain/topic/retrieval.py](domain/topic/retrieval.py)。两类候选共用的精排输入与结果见 [domain/retrieval.py](domain/retrieval.py)。

- 正常发布由 EventCard 和 Topic 生成器写入候选索引，激活时切换 SQLite 正式版本。
- [关联检索](retrieval/related_retrieval.py)为 Topic 生产寻找相关卡和主题，按正式版本过滤向量，再对候选排序。
- [索引重建](memory_index_rebuild_service.py)读取已经发布的内容，重新写入向量库，不重新生成记忆。
