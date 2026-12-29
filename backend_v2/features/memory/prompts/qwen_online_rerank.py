"""为 Qwen Rerank 模型提供在线首屏和主动语义补查共用的精排指令。

该指令面向 Qwen Rerank 系列模型的 `instruct` 字段设计，按对当前查询的帮助程度
混排独立事件条目、主题单日条目与主题概览，不沿用记忆生产时的同一事件归并判断。
"""

QWEN_ONLINE_RERANK_INSTRUCTION = (
    "Rank personal memories by how directly they help answer the query. "
    "Prefer relevant facts, plans and current states over superficial name overlap. "
    "Respect dates, negation and who did what."
)
