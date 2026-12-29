"""定义窗口列表、命名与记忆生产的 HTTP 数据。

窗口只展示汇总状态和重试结果，任务编号和模型数据留在后端。
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from features.conversation import ConversationService
from contracts.memory import WindowMemoryState


class WindowResponse(BaseModel):
    """一段窗口的读视图。

    Attributes:
        window_id: 窗口唯一标识。
        window_seq: 窗口在对话内的递增序号。
        status: 窗口当前状态。
        title: 用户设置的窗口标题；未设置时为 None。
        created_at: 窗口创建时间。
        sealed_at: 窗口封存时间；未封存时为 None。
    """

    window_id: str
    window_seq: int
    status: str
    title: str | None
    created_at: datetime
    sealed_at: datetime | None


class WindowPageResponse(BaseModel):
    """一页窗口，从新到旧。

    Attributes:
        items: 当前页窗口列表。
        next_cursor: 下一页翻页游标；已到末尾时为 None。
    """

    items: list[WindowResponse]
    next_cursor: int | None


class RenameWindowRequest(BaseModel):
    """给窗口起名字；传 null 表示清掉名字。

    Attributes:
        title: 新的窗口标题；传 null 表示恢复按时间区间显示。
    """

    model_config = ConfigDict(extra="forbid")

    # 字段必须出现：区分"没提交这个字段"和"提交了一个 null"，
    # 前者是漏参数（422），后者是明确要求恢复按时间显示。
    title: str | None = Field(max_length=ConversationService.MAX_WINDOW_TITLE_LENGTH)


class WindowMemoryResponse(BaseModel):
    """窗口记忆汇总状态，失败时可展示重试按钮。

    Attributes:
        state: 汇总后的窗口记忆生产状态枚举。
    """

    state: WindowMemoryState


class RetryWindowMemoryResponse(BaseModel):
    """本次重试实际重开的任务数。

    Attributes:
        reopened: 本次重试重新打开的记忆任务数量。
    """

    reopened: int
