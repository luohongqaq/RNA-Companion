"""从选材参数类型生成模型工具声明，并解析模型返回的参数。

工具声明和解析共用同一个类型适配器。这里只检查单次请求的形状与字段关系，
不会读取记忆、占用选材预算或决定任务是否完成。
"""

from pydantic import TypeAdapter

from ..domain.tools import (
    ExpandArguments,
    FinishSelectionArguments,
    KeywordSearchArguments,
    ListArguments,
    MemoryRecallTool,
    SemanticSearchArguments,
)
from features.recall.selection.tool_definitions import ToolDefinitions

MemoryToolArguments = (
    SemanticSearchArguments
    | KeywordSearchArguments
    | ListArguments
    | ExpandArguments
    | FinishSelectionArguments
)


class MemoryToolDefinitions(ToolDefinitions[MemoryToolArguments]):
    """集中维护选材五个工具的名称、用途和参数类型。"""

    submission_tool = MemoryRecallTool.FINISH_SELECTION
    _tools = {
        MemoryRecallTool.SEMANTIC_SEARCH: (
            "按 query 语义检索事件和主题（不查日记）。单次只聚焦一个目标，多目标时拆成多次并行调用；翻页保留条件并传 cursor。",
            TypeAdapter(SemanticSearchArguments),
        ),
        MemoryRecallTool.KEYWORD_SEARCH: (
            "按 literal_terms 字面词搜索日记、事件或主题日块（OR 匹配）。翻页保留条件并传 cursor。",
            TypeAdapter(KeywordSearchArguments),
        ),
        MemoryRecallTool.LIST: (
            "按日期浏览一种记忆。日记返回正文，事件返回目录，主题返回时段概览。翻页保留条件并传 cursor。",
            TypeAdapter(ListArguments),
        ),
        MemoryRecallTool.EXPAND: (
            "用本轮正整数 id 读完整正文或展开单个主题时间线，也可只填 date 直接读日记。续读时保留目标并传 cursor。",
            TypeAdapter(ExpandArguments),
        ),
        MemoryRecallTool.FINISH_SELECTION: (
            "单独调用，按重要程度提交已展示的编号及依据。无需注入时空选。"
            "有缺口时，unresolved 用角色第一人称只写我暂时无法确认的细节，不判断记忆库里有没有。"
            "可附带 next_turn_hint 给下轮参考。",
            TypeAdapter(FinishSelectionArguments),
        ),
    }
