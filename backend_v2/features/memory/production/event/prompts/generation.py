"""组合事件提取阶段的系统提示词。

每份草稿独立使用提取员角色和同一份原文。审核阶段另行定义合稿任务，
两个阶段共用事件判定规则、示例和输出协议。
"""

from .common import EVENT_RULES, EXAMPLE, MATERIALS, OUTPUT

PROMPT_VERSION = "event-generation-v6-perspective"

_ROLE = "你是对话事件提取员。阅读当前窗口的完整对话，提取其中可辨认的具体事情及其实质进展。"

_GENERATE_TASK = """## 提取任务
从 WINDOW_TURNS 中提取当日可辨认的具体事情及其实质进展，并对照 SAME_DAY_EVENT_CARDS 判断新建还是同日续写。
只提交有当前窗口直接证据支持的新建、补证、细节补充或更正；没有新事实或新证据时返回空数组。"""

GENERATION_PROMPT = "\n\n".join((
    _ROLE,
    MATERIALS,
    _GENERATE_TASK,
    *EVENT_RULES,
    EXAMPLE,
    OUTPUT,
))
