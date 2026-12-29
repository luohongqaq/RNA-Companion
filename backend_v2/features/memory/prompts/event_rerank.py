"""事件与主题关联检索的重排指令：名称、正文或主题能否判为同一件事。

千问重排适配器按场景使用实验验证的短英文指令：事件卡匹配用
`DEFAULT_EVENT_RERANK_INSTRUCT`，主题归属匹配用 `DEFAULT_TOPIC_RERANK_INSTRUCT`；
另两条长指令保留供离线名称和正文对照实验。
"""

PROMPT_VERSION = "event-rerank-v2"

# 整卡精排时，判断历史事件卡是否属于同一件持续发生的事或其后续进展。
DEFAULT_EVENT_RERANK_INSTRUCT = (
    "Given a personal event record, retrieve historical records describing "
    "the same ongoing matter or follow-up progress."
)

# 主题精排时，判断已有主题是否追踪同一件持续发生的事或项目。
DEFAULT_TOPIC_RERANK_INSTRUCT = (
    "Given a personal event record, retrieve existing memory topics "
    "tracking the same ongoing affair or project."
)

# 只有名称时：措辞不同、缩写可以算同一件事，共同词和泛化目标不算。
NAME_RERANK_INSTRUCTION = (
    "Determine whether the two titles refer to the same specific affair, project, or event. "
    "Allow different wording or abbreviations for the same affair. Shared words, a person, "
    "an organization, a broad category, or a generic goal alone do not establish identity. "
    "Use only the supplied titles; do not invent missing details or assume that distinct "
    "affairs are identical merely because they are related."
)

# 名称加描述时：同一件事的阶段、进展、补充和更正都算匹配。
CONTENT_RERANK_INSTRUCTION = (
    "Determine whether the two records, each containing a title and a description, concern "
    "the same specific ongoing affair, project, or event. Use the titles to identify the "
    "affair and the descriptions to check its scope and continuity. Different stages, "
    "later progress, changes, supplements, or corrections of the same affair are matches. "
    "Sharing a person, organization, domain, generic goal, or related concerns alone is "
    "insufficient. Do not infer a shared affair from missing context."
)
