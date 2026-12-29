"""声明按栏目读取和提交用户画像的工具。

画像选材只向模型提供本分支的工具，参数由公共工具定义统一校验。
"""

from pydantic import TypeAdapter

from features.recall.selection.tool_definitions import ToolDefinitions
from ..domain.tools import (
    FinishUserProfileSelectionArguments,
    ReadUserProfileCategoryArguments,
    UserProfileRecallTool,
)

UserProfileToolArguments = (
    ReadUserProfileCategoryArguments | FinishUserProfileSelectionArguments
)


class UserProfileToolDefinitions(ToolDefinitions[UserProfileToolArguments]):
    """集中维护用户画像选材两个工具的名称、说明和参数 Schema。"""

    submission_tool = UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION
    _tools = {
        UserProfileRecallTool.READ_USER_PROFILE_CATEGORY: (
            "按 7 大固定栏目之一读取当前有效的用户画像列表。翻页时保持同一 category 并原样传回上一页的 cursor。",
            TypeAdapter(ReadUserProfileCategoryArguments),
        ),
        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION: (
            "单独调用，按重要程度提交本轮回复最需要参考的已展示用户画像编号（最多 8 条）及理由；无需参考时以空列表提交。",
            TypeAdapter(FinishUserProfileSelectionArguments),
        ),
    }
