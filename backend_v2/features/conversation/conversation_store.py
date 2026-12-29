"""对话、窗口和消息的持久化端口。

服务通过此端口提交业务操作，封存目标沿用对话公开契约。数据库会话管理和多表提交由仓储实现负责。
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import date, datetime

from contracts.conversation import (
    AcceptedMessage,
    Conversation,
    ConversationContext,
    ConversationEvent,
    ConversationSummary,
    MessageCommand,
    MessagePage,
    MessageRecord,
    OpenConversationResult,
    SealRequest,
    SealTarget,
    SealedWindowFacts,
    WindowSealedEvent,
    WindowPage,
    WindowUsage,
    Window,
    WindowSource,
)
from .domain.message import MessageCursor


class ConversationStore(ABC):
    """对话、窗口和消息的持久化端口。"""

    @abstractmethod
    async def get_or_create_conversation(self, character_id: str) -> OpenConversationResult:
        """按角色取得对话，没有就创建一条。

        Args:
            character_id: 角色标识。

        Returns:
            对话，以及这次是否新建。
        """

    @abstractmethod
    async def accept_message(
        self, conversation_id: str, command: MessageCommand, payload_hash: str,
    ) -> AcceptedMessage:
        """在一个事务里写入一条用户消息，并返回回执。

        Args:
            conversation_id: 对话标识。
            command: 收消息请求。
            payload_hash: 请求内容指纹。

        Returns:
            收消息结果；同一请求重放时与上次一致。
        """

    @abstractmethod
    async def list_windows(
        self, conversation_id: str, cursor: int | None, limit: int,
    ) -> WindowPage:
        """按序号从新到旧取一页窗口。

        Args:
            conversation_id: 对话标识。
            cursor: 上一页最后一条的序号；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页窗口和下一页游标。
        """

    @abstractmethod
    async def rename_window(
        self, conversation_id: str, window_id: str, title: str | None,
    ) -> Window:
        """给一个窗口起名字，名字由调用方规范好。

        Args:
            conversation_id: 对话标识。
            window_id: 窗口标识。
            title: 名字；None 表示没有名字。

        Returns:
            改完之后的窗口。
        """

    @abstractmethod
    async def list_messages(
        self,
        conversation_id: str,
        window_id: str | None,
        cursor: MessageCursor | None,
        limit: int,
    ) -> MessagePage:
        """按整条对话或单个窗口取一页消息。

        Args:
            conversation_id: 对话标识。
            window_id: 只读这一段窗口；None 表示整条对话。
            cursor: 上一页最旧一条的游标；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页消息，以及相邻窗口的标识。
        """

    @abstractmethod
    async def get_last_chat_times(self, character_ids: Sequence[str]) -> dict[str, datetime]:
        """查每个角色最近一次说话的时间。

        角色列表按"最近聊天"排序要用它。没聊过天的角色不出现在结果里，
        调用方按"没有"处理，不要补一个默认时间。

        Args:
            character_ids: 要查的角色。

        Returns:
            角色标识到最近一条消息时间的映射。
        """

    @abstractmethod
    async def get_conversation(self, conversation_id: str) -> Conversation:
        """按标识取回一条对话。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话。

        Raises:
            NotFoundError: 对话不存在。
        """

    @abstractmethod
    async def list_conversations(self, character_id: str) -> tuple[ConversationSummary, ...]:
        """列出一个角色的全部对话，从新到旧。

        Args:
            character_id: 角色标识。

        Returns:
            对话列表；这个角色还没有对话时为空。
        """

    @abstractmethod
    async def read_conversation_summary(self, conversation_id: str) -> ConversationSummary:
        """读一条对话的概览：在不在用、当前窗口在哪、最近一次说话在什么时候。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话列表项。

        Raises:
            NotFoundError: 对话不存在。
        """

    @abstractmethod
    async def get_turn_context(self, conversation_id: str, turn_id: str) -> ConversationContext:
        """取某一回合的上下文。

        history 只包含已经完成的回合；当前回合的消息单独给出，候选回复不在其中。

        Args:
            conversation_id: 对话标识。
            turn_id: 要回复的回合。

        Returns:
            历史与当前输入。

        Raises:
            NotFoundError: 对话不存在。
        """

    @abstractmethod
    async def read_message(self, message_id: str) -> MessageRecord | None:
        """按消息标识读取单条消息及其所属对话和角色标识；不存在时返回 None。"""

    @abstractmethod
    async def list_recent_adopted_turn_ids(
        self,
        conversation_id: str,
        *,
        before_turn_id: str | None = None,
        limit: int = 3,
    ) -> tuple[str, ...]:
        """读取指定对话下最近若干个已正式采用的回合标识（从旧到新）。

        Args:
            conversation_id: 所属对话标识。
            before_turn_id: 可选排除的当前回合标识。
            limit: 最多返回的回合数，默认 3。

        Returns:
            按从旧到新排列的已采用回合标识元组。
        """

    @abstractmethod
    async def list_events(
        self, conversation_id: str, after_event_id: int, limit: int,
    ) -> list[ConversationEvent]:
        """按游标读事件。

        Args:
            conversation_id: 对话标识。
            after_event_id: 只返回这个标识之后的事件；0 表示从头。
            limit: 最多返回几条。

        Returns:
            事件列表，按 event_id 递增。
        """

    @abstractmethod
    async def read_window_usage(self, window_id: str) -> WindowUsage:
        """读一个窗口已经用掉的对话空间。

        只算完整轮：进行中的那一轮还没有最终台词。

        Args:
            window_id: 窗口标识。

        Returns:
            完整轮的轮数与对话 token 数。
        """

    @abstractmethod
    async def is_sealed_window(self, conversation_id: str, window_id: str) -> bool:
        """检查指定对话下是否存在这个已封存窗口。"""

    @abstractmethod
    async def read_window_conversation_ids(self, window_ids: tuple[str, ...]) -> dict[str, str]:
        """按窗口批量取得对话标识，供后台派发按对话串行。

        Args:
            window_ids: 需要确定所属对话的窗口标识。

        Returns:
            窗口标识到对话标识的映射，忽略不存在的窗口。
        """

    @abstractmethod
    async def begin_seal(
        self, conversation_id: str, request_id: str, target: SealTarget,
    ) -> tuple[SealRequest, bool]:
        """登记一次封存请求：封一个窗口，或者封整条对话。

        校验放在写入之前：对话已归档、窗口里有进行中的回合、已经有一次封存在等、
        或者还没有完整的一轮，都不留下任何行。

        Args:
            conversation_id: 对话标识。
            request_id: 客户端生成的幂等标识。
            target: 封一个窗口，还是封整条对话。

        Returns:
            封存请求，以及这次是不是新登记的。

        Raises:
            NotFoundError: 对话不存在。
            ConversationSealed: 这条对话已经归档。
            NothingToSeal: 窗口里还没有完整的一轮。
            TurnInProgress: 这一轮还在生成。
            SealInProgress: 这个窗口已经有一次封存在等。
        """

    @abstractmethod
    async def complete_window_seal(
        self, request_id: str, summary_through_turn_seq: int, window_tokens: int | None,
    ) -> dict | None:
        """摘要覆盖整窗之后换窗，并把请求标成完成。

        Args:
            request_id: 封存请求标识。
            summary_through_turn_seq: 摘要覆盖到的最后一轮。
            window_tokens: 窗口额度；给定时核对尾部放得下。

        Returns:
            新窗口、继承起点和尾部 token 数；请求不在等或换不了窗时为 None。
        """

    @abstractmethod
    async def complete_conversation_seal(
        self, request_id: str, summary_through_turn_seq: int,
    ) -> dict | None:
        """摘要覆盖整窗之后归档整条对话并开一条新对话。

        新对话的首窗口指回旧窗口，但不继承原文；请求在同一笔事务里标成完成。

        Args:
            request_id: 封存请求标识。
            summary_through_turn_seq: 摘要覆盖到的最后一轮。

        Returns:
            新对话、新窗口和继承关系；请求不在等、目标不是整条对话，或者条件不满足时
            返回 None。
        """

    @abstractmethod
    async def cancel_seal(self, request_id: str) -> SealRequest | None:
        """取消一次还在等的封存。

        只改请求状态，窗口、消息、摘要都不动。

        Args:
            request_id: 封存请求标识。

        Returns:
            取消后的请求；请求不存在或已经不在等时为 None。
        """

    @abstractmethod
    async def read_seal_state(self, conversation_id: str) -> SealRequest | None:
        """读一条对话最近一次封存请求。

        Args:
            conversation_id: 对话标识。

        Returns:
            最近一次请求；一次都没发起过时为 None。
        """

    @abstractmethod
    async def list_pending_seals(self) -> tuple[SealRequest, ...]:
        """读取启动时仍在等待摘要的手动封存请求。"""

    @abstractmethod
    async def read_pending_seal(self, window_id: str) -> SealRequest | None:
        """读一个窗口正在等的封存请求。

        Args:
            window_id: 窗口标识。

        Returns:
            还在等的请求；没有时为 None。
        """

    @abstractmethod
    async def read_seal_request(self, request_id: str) -> SealRequest | None:
        """按标识读一条封存请求。

        Args:
            request_id: 封存请求标识。

        Returns:
            封存请求；不存在时为 None。
        """

    @abstractmethod
    async def read_sealed_window_source(
        self, window_id: str, character_id: str,
    ) -> WindowSource | None:
        """核实封存事实并读取完整原文和前驱材料。

        Args:
            window_id: 待查询的窗口标识。
            character_id: 预期拥有该窗口的角色标识。

        Returns:
            已核实的窗口材料，未封存、角色不符或原文残缺时返回 None。
        """

    @abstractmethod
    async def read_window_source(self, window_id: str, through_turn_seq: int) -> WindowSource:
        """读取一个窗口的原文、对话归属和前驱材料。

        Args:
            window_id: 待查询的窗口标识。
            through_turn_seq: 读取截止的回合序号，包含这一轮。

        Returns:
            窗口所属对话、截至指定序号的完整回合及前驱材料。
        """

    @abstractmethod
    async def switch_window(
        self, window_id: str, *, summary_through_turn_seq: int | None, window_tokens: int | None,
    ) -> dict | None:
        """在完整轮边界封存窗口并开后继窗口。

        Args:
            window_id: 要封存的窗口。
            summary_through_turn_seq: 摘要覆盖到第几轮；None 表示没有摘要，整窗原文都带走。
            window_tokens: 窗口额度；给定时核对尾部放得下。

        Returns:
            后继窗口、继承起点和尾部 token 数；条件不满足时返回 None。
        """

    @abstractmethod
    async def list_sealed_windows(
        self, after: tuple[datetime, str] | None, limit: int,
    ) -> tuple[SealedWindowFacts, ...]:
        """按封存时间翻页读取已封存窗口的登记事实。

        包含已归档对话的窗口；只按封存顺序分页，不按角色过滤，也不记录扫描进度。

        Args:
            after: 上一页末项的 (sealed_at, window_id)；从头开始时为 None。
            limit: 本页最多几条。

        Returns:
            按封存时间和窗口标识升序的窗口事实；没有更多时为空元组。
        """

    @abstractmethod
    async def list_pending_events(self, limit: int) -> tuple[WindowSealedEvent, ...]:
        """读取到期的封存事件。

        Args:
            limit: 本批最多返回的事件数。

        Returns:
            按可交付顺序排列的事件，每个角色最多返回最早的一条。
        """

    @abstractmethod
    async def ensure_event(self, event_id: str) -> None:
        """确认已经完成登记的窗口。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
        """

    @abstractmethod
    async def defer_event(self, event_id: str, error_code: str) -> None:
        """按错误类型记录交付失败并退避。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
            error_code: 本次交付失败的错误类型。
        """

    @abstractmethod
    async def list_user_active_days(
        self, character_id: str, until: date, limit: int,
    ) -> tuple[date, ...]:
        """按单角色倒序跳查截至指定日期最近的用户发言当地日期。

        Args:
            character_id: 目标角色标识。
            until: 查询截止的后端当地日期（含当天）。
            limit: 最多返回的活跃日数。

        Returns:
            按日期升序排列、已去重的当地日期元组。
        """
