"""为对话、窗口和消息的读写开启 SQLite 会话及事务。

服务按业务操作调用仓储，仓储将同一事务的会话传给 store 下的脚本。
脚本完成多表读写后由仓储统一提交，服务在提交后处理通知。
"""

from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import select

from infrastructure.sqlite import SQLiteDatabase
from shared.time import BackendTime
from shared.tokens import TokenCounter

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
from .conversation_store import ConversationStore
from .store.context.list_recent_adopted_turns import RecentAdoptedTurnsListing
from .store.context.list_user_active_days import UserActiveDayListing
from .store.context.read_inherited_context import InheritedContextReading
from .store.context.read_window_source import WindowSourceReading
from .store.context.turn_context import TurnContextLoading
from .store.conversation.get_conversation import ConversationLoading
from .store.conversation.last_chats import LastChatLookup
from .store.conversation.list_conversations import ConversationListing
from .store.event.list_events import ConversationEventListing
from .store.mappers import ConversationMapper
from .store.message.accept_message import MessageAcceptance
from .store.message.list_messages import MessageListing
from .store.message.read_message import MessageReading
from .store.orm_models import ConversationRow, WindowRow
from .store.seal.begin_seal import SealBeginning
from .store.seal.cancel_seal import SealCancellation
from .store.seal.complete_conversation_seal import ConversationSealCompletion
from .store.seal.complete_window_seal import WindowSealCompletion
from .store.seal.read_seal_state import SealStateReading
from .store.window.list_windows import WindowListing
from .store.window.sealed_events import SealedEvents
from .store.window.list_sealed_windows import SealedWindowListing
from .store.window.rename_window import WindowRenaming
from .store.window.window_usage import WindowUsageReading
from .store.window.switch_window import WindowSwitching


class SQLiteConversationStore(ConversationStore):
    """为对话、窗口和消息的读写开启 SQLite 会话及事务。"""

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        counter: TokenCounter | None = None,
        turn_input_limit: int | None = None,
    ) -> None:
        """绑定已经打开的业务库和收消息的拒绝条件。

        Args:
            database: 应用启动时打开的 SQLite。
            counter: 统计本轮用户输入的计数器；不传时不检查单轮上限。
            turn_input_limit: 一轮累计的用户输入上限。
        """
        self._database = database
        self._counter = counter
        self._turn_input_limit = turn_input_limit

    async def get_or_create_conversation(self, character_id: str) -> OpenConversationResult:
        """按角色取得对话，没有就创建一条。

        Args:
            character_id: 角色标识。

        Returns:
            对话，以及这次是否新建。
        """
        # 写事务一进来就取得写锁，所以"先查再插"不会被另一个请求插队；
        # 部分唯一索引（每个角色最多一条未归档对话）是最后一道保险，不是主要手段。
        async with self._database.transaction() as session:
            existing = await session.scalar(
                select(ConversationRow).where(
                    ConversationRow.character_id == character_id,
                    ConversationRow.sealed_at.is_(None),
                )
            )
            if existing is not None:
                return OpenConversationResult(ConversationMapper.from_row(existing), created=False)

            row = ConversationRow.start(character_id, BackendTime.now())
            session.add(row)
            # 需要拿到写入后的值（时间戳的归一化形式），所以在这里落一次。
            await session.flush()
            return OpenConversationResult(ConversationMapper.from_row(row), created=True)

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
        # 事务提交由 transaction() 在退出时完成，所以 202 一定对应已提交的行。
        async with self._database.transaction() as session:
            return await MessageAcceptance(
                session,
                counter=self._counter,
                turn_input_limit=self._turn_input_limit,
            ).run(conversation_id, command, payload_hash)

    async def get_last_chat_times(self, character_ids: Sequence[str]) -> dict[str, datetime]:
        """查每个角色最近一次说话的时间。

        Args:
            character_ids: 要查的角色。

        Returns:
            角色标识到最近一条消息时间的映射。
        """

        async with self._database.db_session() as session:
            return await LastChatLookup(session).run(character_ids)

    async def list_windows(
        self, conversation_id: str, cursor: int | None, limit: int,
    ) -> WindowPage:
        """按序号从新到旧取一页窗口。

        只读，所以不占写锁：列表刷新不会把写请求挡在后面。

        Args:
            conversation_id: 对话标识。
            cursor: 上一页最后一条的序号；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页窗口和下一页游标。
        """
        async with self._database.db_session() as session:
            return await WindowListing(session).run(conversation_id, cursor, limit)

    async def rename_window(
        self, conversation_id: str, window_id: str, title: str | None,
    ) -> Window:
        """给一个窗口起名字。

        Args:
            conversation_id: 对话标识。
            window_id: 窗口标识。
            title: 名字；None 表示没有名字。

        Returns:
            改完之后的窗口。
        """
        async with self._database.transaction() as session:
            return await WindowRenaming(session).run(conversation_id, window_id, title)

    async def list_messages(
        self,
        conversation_id: str,
        window_id: str | None,
        cursor: MessageCursor | None,
        limit: int,
    ) -> MessagePage:
        """按整条对话或单个窗口取一页消息。

        只读，不占写锁：主界面滚动加载历史时不该挡住正在发的消息。

        Args:
            conversation_id: 对话标识。
            window_id: 只读这一段窗口；None 表示整条对话。
            cursor: 上一页最旧一条的游标；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页消息，以及相邻窗口的标识。
        """
        async with self._database.db_session() as session:
            return await MessageListing(session).run(conversation_id, window_id, cursor, limit)

    async def get_conversation(self, conversation_id: str) -> Conversation:
        """按标识取回一条对话。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话。

        Raises:
            NotFoundError: 对话不存在。
        """
        async with self._database.db_session() as session:
            return await ConversationLoading(session).run(conversation_id)

    async def list_conversations(self, character_id: str) -> tuple[ConversationSummary, ...]:
        """列出一个角色的全部对话，从新到旧。

        只读：对话列表随时可能刷新，不占写锁。

        Args:
            character_id: 角色标识。

        Returns:
            对话列表；这个角色还没有对话时为空。
        """
        async with self._database.db_session() as session:
            return await ConversationListing(session).run(character_id)

    async def read_conversation_summary(self, conversation_id: str) -> ConversationSummary:
        """读一条对话的概览。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话列表项。

        Raises:
            NotFoundError: 对话不存在。
        """
        async with self._database.db_session() as session:
            return await ConversationListing(session).one(conversation_id)

    async def get_turn_context(self, conversation_id: str, turn_id: str) -> ConversationContext:
        """取某一回合的上下文。

        Args:
            conversation_id: 对话标识。
            turn_id: 要回复的回合。

        Returns:
            历史与当前输入。

        Raises:
            NotFoundError: 对话不存在。
        """

        async with self._database.db_session() as session:
            return await TurnContextLoading(session).run(conversation_id, turn_id)

    async def read_message(self, message_id: str) -> MessageRecord | None:
        """按消息标识读取单条消息及其所属对话和角色标识。

        Args:
            message_id: 消息唯一标识。

        Returns:
            消息只读视图；不存在时返回 None。
        """
        async with self._database.db_session() as session:
            return await MessageReading(session).run(message_id)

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
        async with self._database.db_session() as session:
            return await RecentAdoptedTurnsListing(session).run(
                conversation_id, before_turn_id=before_turn_id, limit=limit,
            )

    async def list_events(
        self, conversation_id: str, after_event_id: int, limit: int,
    ) -> list[ConversationEvent]:
        """按游标读事件。

        只读：SSE 每隔几百毫秒读一次，不能占写锁。

        Args:
            conversation_id: 对话标识。
            after_event_id: 只返回这个标识之后的事件；0 表示从头。
            limit: 最多返回几条。

        Returns:
            事件列表，按 event_id 递增。
        """
        async with self._database.db_session() as session:
            return await ConversationEventListing(session).run(conversation_id, after_event_id, limit)

    async def read_window_usage(self, window_id: str) -> WindowUsage:
        """读一个窗口已经用掉的对话空间。

        只算完整轮：进行中的那一轮还没有最终台词。

        Args:
            window_id: 窗口标识。

        Returns:
            完整轮的轮数与对话 token 数。
        """
        async with self._database.db_session() as session:
            return await WindowUsageReading(session).run(window_id)

    async def is_sealed_window(self, conversation_id: str, window_id: str) -> bool:
        """仅核对窗口归属和封存状态，无需读取对话正文。"""
        async with self._database.db_session() as session:
            return await session.scalar(select(WindowRow.window_id).where(
                WindowRow.window_id == window_id, WindowRow.conversation_id == conversation_id,
                WindowRow.sealed_at.is_not(None),
            )) is not None

    async def read_window_conversation_ids(self, window_ids: tuple[str, ...]) -> dict[str, str]:
        """按窗口批量取得对话标识，供后台派发按对话串行。

        Args:
            window_ids: 需要确定所属对话的窗口标识。

        Returns:
            窗口标识到对话标识的映射，忽略不存在的窗口。
        """
        async with self._database.db_session() as session:
            rows = await session.execute(
                select(WindowRow.window_id, WindowRow.conversation_id).where(WindowRow.window_id.in_(window_ids))
            )
            return {window_id: conversation_id for window_id, conversation_id in rows}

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
        async with self._database.db_session() as session:
            facts = await SealedWindowListing(session).read_one(window_id)
            if facts is None or facts.character_id != character_id or not facts.is_intact():
                return None
            turns = await WindowSourceReading(session).run(window_id, facts.through_turn_seq)
            if len(turns) != facts.turn_total:
                return None
            return WindowSource(
                conversation_id=facts.conversation_id,
                turns=turns,
                inherited=await InheritedContextReading(session).read_predecessor(
                    facts.predecessor_window_id,
                ),
            )

    async def read_window_source(self, window_id: str, through_turn_seq: int) -> WindowSource:
        """一次读取一个窗口的原文、对话归属和前驱材料。

        Args:
            window_id: 待查询的窗口标识。
            through_turn_seq: 读取截止的回合序号，包含这一轮。

        Returns:
            窗口所属对话、截至指定序号的完整回合及前驱材料。
        """
        async with self._database.db_session() as session:
            window = await session.get(WindowRow, window_id)
            if window is None:
                return WindowSource(conversation_id="", turns=(), inherited=None)
            return WindowSource(
                conversation_id=window.conversation_id,
                turns=await WindowSourceReading(session).run(window_id, through_turn_seq),
                inherited=await InheritedContextReading(session).run(window_id),
            )

    async def switch_window(
        self, window_id: str, *, summary_through_turn_seq: int | None, window_tokens: int | None,
    ) -> dict | None:
        """在完整轮边界封存窗口并开后继窗口。

        Args:
            window_id: 要封存的窗口。
            summary_through_turn_seq: 摘要覆盖到第几轮；None 表示没有摘要。
            window_tokens: 窗口额度；给定时核对尾部放得下。

        Returns:
            后继窗口、继承起点和尾部 token 数；条件不满足时返回 None。
        """
        async with self._database.transaction() as session:
            return await WindowSwitching(session, window_tokens=window_tokens).run(
                window_id,
                summary_through_turn_seq=summary_through_turn_seq,
                now=BackendTime.now(),
            )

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
        async with self._database.transaction() as session:
            return await SealBeginning(session).run(
                conversation_id, request_id, target, BackendTime.now(),
            )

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
        async with self._database.transaction() as session:
            return await ConversationSealCompletion(session).run(
                request_id, summary_through_turn_seq, BackendTime.now(),
            )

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
        async with self._database.transaction() as session:
            return await WindowSealCompletion(session, window_tokens=window_tokens).run(
                request_id, summary_through_turn_seq, BackendTime.now(),
            )

    async def cancel_seal(self, request_id: str) -> SealRequest | None:
        """取消一次还在等的封存。

        只改请求状态，窗口、消息、摘要都不动。

        Args:
            request_id: 封存请求标识。

        Returns:
            取消后的请求；请求不存在或已经不在等时为 None。
        """
        async with self._database.transaction() as session:
            return await SealCancellation(session).run(request_id, BackendTime.now())

    async def read_seal_state(self, conversation_id: str) -> SealRequest | None:
        """读一条对话最近一次封存请求。

        Args:
            conversation_id: 对话标识。

        Returns:
            最近一次请求；一次都没发起过时为 None。
        """
        async with self._database.db_session() as session:
            return await SealStateReading(session).run(conversation_id)

    async def list_pending_seals(self) -> tuple[SealRequest, ...]:
        """读取启动时仍在等待摘要的手动封存请求。"""
        async with self._database.db_session() as session:
            return await SealStateReading(session).list_pending()

    async def read_pending_seal(self, window_id: str) -> SealRequest | None:
        """读一个窗口正在等的封存请求。

        Args:
            window_id: 窗口标识。

        Returns:
            还在等的请求；没有时为 None。
        """
        async with self._database.db_session() as session:
            return await SealStateReading(session).pending(window_id)

    async def read_seal_request(self, request_id: str) -> SealRequest | None:
        """按标识读一条封存请求。

        Args:
            request_id: 封存请求标识。

        Returns:
            封存请求；不存在时为 None。
        """
        async with self._database.db_session() as session:
            return await SealStateReading(session).one(request_id)

    async def list_sealed_windows(
        self, after: tuple[datetime, str] | None, limit: int,
    ) -> tuple[SealedWindowFacts, ...]:
        """按封存时间翻页读取已封存窗口的登记事实。

        只读查询，供历史核对使用。

        Args:
            after: 上一页末项的 (sealed_at, window_id)；从头开始时为 None。
            limit: 本页最多几条。

        Returns:
            按封存时间和窗口标识升序的窗口事实；没有更多时为空元组。
        """
        async with self._database.db_session() as session:
            return await SealedWindowListing(session).run(after, limit)

    async def list_pending_events(self, limit: int) -> tuple[WindowSealedEvent, ...]:
        """读取到期的封存事件。

        Args:
            limit: 本批最多返回的事件数。

        Returns:
            按可交付顺序排列的事件，每个角色最多返回最早的一条。
        """
        async with self._database.db_session() as session:
            return await SealedEvents(session).pending(BackendTime.now(), limit)

    async def ensure_event(self, event_id: str) -> None:
        """确认已经完成登记的窗口。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
        """
        async with self._database.transaction() as session:
            return await SealedEvents(session).ensure(event_id, BackendTime.now())

    async def defer_event(self, event_id: str, error_code: str) -> None:
        """按错误类型记录交付失败并退避。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
            error_code: 本次交付失败的错误类型。
        """
        async with self._database.transaction() as session:
            return await SealedEvents(session).defer(event_id, error_code, BackendTime.now())

    async def list_user_active_days(
        self, character_id: str, until: date, limit: int,
    ) -> tuple[date, ...]:
        """在只读会话内按单角色倒序跳查用户发言的后端当地日期。

        Args:
            character_id: 目标角色标识。
            until: 查询截止的后端当地日期（含当天）。
            limit: 最多返回的活跃日数。

        Returns:
            按日期升序排列、已去重的当地日期元组。
        """
        async with self._database.db_session() as session:
            return await UserActiveDayListing(session).run(character_id, until, limit)
