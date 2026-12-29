"""conversation 的 ORM 模型。

表结构以 module_db_schema.py 的建表脚本为准；这里只描述怎么读写。
两份定义的一致性由 tests/architecture/test_schema_drift.py 校验。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import JSONText, UTCDateTime
from shared.ids import IdGenerator
from shared.jobs import Phase

from contracts.conversation import AcceptedMessage, ConversationEventKind, SealState, SealTarget
from ..domain.message import ACCEPT_MESSAGE_OPERATION
from ..domain.reply_job import ReplyStage


class ConversationRow(Base):
    """对话：一个角色可以有多条，用 sealed_at 区分在用的和已归档的。"""

    __tablename__ = "conversations"
    __table_args__ = (
        # 一个角色同时只能有一条没归档的对话；归档之后才能开新的。
        Index(
            "ux_conversations_open", "character_id", unique=True,
            sqlite_where=text("sealed_at IS NULL"),
        ),
    )

    conversation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    sealed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    predecessor_conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.conversation_id")
    )

    @classmethod
    def start(cls, character_id: str, now: datetime) -> "ConversationRow":
        """为一个角色开一条对话。

        Args:
            character_id: 角色标识。
            now: 当前时间。

        Returns:
            尚未落库的对话行。
        """
        return cls(
            conversation_id=IdGenerator.new("conversation"),
            character_id=character_id,
            created_at=now,
        )


class WindowRow(Base):
    """上下文窗口：对话里的一段。"""

    __tablename__ = "windows"
    __table_args__ = (
        UniqueConstraint("conversation_id", "window_seq"),
        CheckConstraint("status IN ('current', 'sealed')"),
        # 一条对话最多一个可继续推进的窗口。
        Index("ux_windows_current", "conversation_id", unique=True, sqlite_where=text("status = 'current'")),
    )

    window_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id"), nullable=False,
    )
    window_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    sealed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # 用户起的名字。追加在最后一列，和迁移里 ALTER TABLE 的位置一致，漂移测试才比得平。
    title: Mapped[str | None] = mapped_column(Text)
    # 第 15 版追加：这个窗口是从哪个窗口接过来的；第一条窗口为空。
    predecessor_window_id: Mapped[str | None] = mapped_column(Text)
    # 第 16 版追加：从上一窗口的第几轮开始继承原文；空值表示没有继承原文。
    inherited_from_turn_seq: Mapped[int | None] = mapped_column(Integer)

    @classmethod
    def start(cls, conversation_id: str, window_seq: int, now: datetime) -> "WindowRow":
        """开一段新的上下文窗口。

        Args:
            conversation_id: 所属对话。
            window_seq: 对话内序号。
            now: 当前时间。

        Returns:
            尚未落库的窗口行。
        """
        return cls(
            window_id=IdGenerator.new("window"),
            conversation_id=conversation_id,
            window_seq=window_seq,
            status="current",
            created_at=now,
        )


class TurnRow(Base):
    """一个窗口里的回合；同一窗口最多一个进行中。"""

    __tablename__ = "turns"
    __table_args__ = (
        UniqueConstraint("window_id", "turn_seq"),
        CheckConstraint("turn_state IN ('current', 'complete')"),
        Index("ux_turns_current", "window_id", unique=True, sqlite_where=text("turn_state = 'current'")),
    )

    turn_id: Mapped[str] = mapped_column(Text, primary_key=True)
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.window_id"), nullable=False)
    turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    turn_state: Mapped[str] = mapped_column(Text, nullable=False)
    input_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    accepted_message_id: Mapped[str | None] = mapped_column(ForeignKey("messages.message_id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 这一轮写进对话的 token 数；窗口用量按行累加。已有行是 0，从新回合开始记。
    turn_token_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    @classmethod
    def start(cls, window_id: str, turn_seq: int, now: datetime) -> "TurnRow":
        """开一个新的进行中回合。

        Args:
            window_id: 所属窗口。
            turn_seq: 窗口内序号。
            now: 当前时间。

        Returns:
            尚未落库的回合行。
        """
        return cls(
            turn_id=IdGenerator.new("turn"),
            window_id=window_id,
            turn_seq=turn_seq,
            turn_state="current",
            input_version=1,
            row_version=1,
            created_at=now,
            updated_at=now,
        )

    def complete(self, accepted_message_id: str, now: datetime, turn_tokens: int = 0) -> None:
        """结束这个回合，并记下被采用的那条回复。

        Args:
            accepted_message_id: 被采用的回复。
            now: 结束时间。
            turn_tokens: 这一轮写进对话的 token 数。
        """
        self.turn_state = "complete"
        self.accepted_message_id = accepted_message_id
        self.completed_at = now
        self.updated_at = now
        self.turn_token_count = turn_tokens

    def advance_input(self, now: datetime) -> None:
        """追加一次输入：输入版本和行版本各进一格。

        Args:
            now: 当前时间。
        """
        self.input_version += 1
        self.row_version += 1
        self.updated_at = now


class MessageRow(Base):
    """回合里的一条消息；角色回复只有被采用的那条才落库。"""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("turn_id", "message_seq"),
        CheckConstraint("role IN ('user', 'character')"),
    )

    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    turn_id: Mapped[str] = mapped_column(ForeignKey("turns.turn_id"), nullable=False)
    message_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str | None] = mapped_column(Text, unique=True)
    client_created_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    # 回复的视觉选择：只有被采用的角色回复才有，用户消息和旧数据都是 NULL。
    # 放在最后是因为它们是第 7 版用 ALTER TABLE 追加的，列顺序要和迁移结果一致。
    pose_name: Mapped[str | None] = mapped_column(Text)
    expression_name: Mapped[str | None] = mapped_column(Text)
    # 第 25 版追加：可选日语配音台词；启用日语双语回复时由模型同步生成，其余为 NULL。
    response_ja: Mapped[str | None] = mapped_column(Text)

    @classmethod
    def record_character_reply(
        cls,
        turn_id: str,
        message_seq: int,
        content: str,
        now: datetime,
        pose_name: str | None = None,
        expression_name: str | None = None,
        *,
        response_ja: str | None = None,
    ) -> "MessageRow":
        """记下一条被采用的回复。

        Args:
            turn_id: 所属回合。
            message_seq: 回合内序号。
            content: 正文。
            now: 采用时间。
            pose_name: 模型选的姿势名。
            expression_name: 模型选的表情名。
            response_ja: 可选日语配音台词。

        Returns:
            尚未落库的消息行。
        """
        return cls(
            message_id=IdGenerator.new("message"),
            turn_id=turn_id,
            message_seq=message_seq,
            role="character",
            content=content,
            pose_name=pose_name,
            expression_name=expression_name,
            response_ja=response_ja,
            created_at=now,
        )

    @classmethod
    def record_user_input(
        cls,
        turn_id: str,
        message_seq: int,
        content: str,
        request_id: str,
        client_created_at: datetime | None,
        now: datetime,
    ) -> "MessageRow":
        """记下一条用户输入。

        Args:
            turn_id: 所属回合。
            message_seq: 回合内序号。
            content: 正文。
            request_id: 产生它的请求。
            client_created_at: 客户端时间。
            now: 服务端时间。

        Returns:
            尚未落库的消息行。
        """
        return cls(
            message_id=IdGenerator.new("message"),
            turn_id=turn_id,
            message_seq=message_seq,
            role="user",
            content=content,
            request_id=request_id,
            client_created_at=client_created_at,
            created_at=now,
        )


class ReplyJobRow(Base):
    """给一个回合产出一条回复的任务。"""

    __tablename__ = "reply_jobs"
    __table_args__ = (
        UniqueConstraint("turn_id", "expected_input_version"),
        CheckConstraint("state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')"),
        Index("ix_reply_jobs_ready", "state", "available_at", "priority", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    turn_id: Mapped[str] = mapped_column(ForeignKey("turns.turn_id"), nullable=False)
    expected_input_version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    @classmethod
    def schedule(cls, turn_id: str, expected_input_version: int, now: datetime) -> "ReplyJobRow":
        """排一条待领取的回复任务。

        Args:
            turn_id: 所属回合。
            expected_input_version: 对应的输入版本。
            now: 当前时间。

        Returns:
            尚未落库的任务行。
        """
        return cls(
            job_id=IdGenerator.new("job"),
            turn_id=turn_id,
            expected_input_version=expected_input_version,
            state=Phase.READY,
            stage=ReplyStage.RECALL,
            priority=0,
            available_at=now,
            retry_count=0,
            created_at=now,
            updated_at=now,
        )

    # 第 8 版追加：第一次执行时冻结的模型输入，只有文本。
    # 第 9 版追加：模型返回的原文，排查"它到底写了什么"用。
    # 第 10 版追加：失败次数。只由失败收尾推进，判的是"试够了没有"；领取代次另算，
    # 见 retry_count。
    # 第 22 版追加：执行到哪一段。失败重试从这一段继续。
    # 声明写在类尾，表里的列顺序也就在最后，和 ALTER TABLE 追加的顺序一致。
    frozen_input: Mapped[str | None] = mapped_column(Text)
    raw_output: Mapped[str | None] = mapped_column(Text)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    stage: Mapped[str] = mapped_column(Text, nullable=False, server_default="recall")

    def is_running_attempt(self, retry_count: int) -> bool:
        """判断已读取的任务仍在运行且由指定代次领取。

        Args:
            retry_count: 领取任务时记录的重试次数。

        Returns:
            任务仍在运行且重试次数匹配时为 True。
        """
        return self.state == Phase.RUNNING and self.retry_count == retry_count


class RequestReceiptRow(Base):
    """一次写请求的回执；同一 request_id + operation 只受理一次。"""

    __tablename__ = "request_receipts"

    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation: Mapped[str] = mapped_column(Text, primary_key=True)
    payload_hash: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages.message_id"))
    turn_id: Mapped[str | None] = mapped_column(ForeignKey("turns.turn_id"))
    job_id: Mapped[str | None] = mapped_column(ForeignKey("reply_jobs.job_id"))
    input_version: Mapped[int | None] = mapped_column(Integer)
    receipt_state: Mapped[str] = mapped_column(Text, nullable=False)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    @classmethod
    def record(
        cls, accepted: "AcceptedMessage", payload_hash: str, now: datetime,
    ) -> "RequestReceiptRow":
        """记下这次写入的回执。

        Args:
            accepted: 这次写入的结果，会原样存进快照。
            payload_hash: 请求内容指纹。
            now: 写入时间。

        Returns:
            尚未落库的回执行。
        """
        return cls(
            request_id=accepted.request_id,
            operation=ACCEPT_MESSAGE_OPERATION,
            payload_hash=payload_hash,
            message_id=accepted.message_id,
            turn_id=accepted.turn_id,
            job_id=accepted.job_id,
            input_version=accepted.input_version,
            receipt_state="saved",
            result_json=accepted.to_snapshot(),
            created_at=now,
        )

class ConversationEventRow(Base):
    """一条给前端的事件：回复完成或失败。

    和回复写在同一笔事务里，所以提交之后即使进程立刻退出，事件也不会丢。
    """

    __tablename__ = "conversation_events"
    __table_args__ = (Index("ix_conversation_events_conversation", "conversation_id", "event_id"),)

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id"), nullable=False,
    )
    turn_id: Mapped[str | None] = mapped_column(ForeignKey("turns.turn_id"))
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages.message_id"))
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    @classmethod
    def record(
        cls,
        conversation_id: str,
        turn_id: str | None,
        message_id: str | None,
        payload: dict[str, Any],
        now: datetime,
        kind: ConversationEventKind = ConversationEventKind.REPLY_COMPLETED,
    ) -> "ConversationEventRow":
        """记一条事件。

        Args:
            conversation_id: 所属对话。
            turn_id: 所属回合；窗口交接这类事件不对应某一轮。
            message_id: 相关消息；取消这类事件没有消息。
            payload: 事件内容。
            now: 发生时间。
            kind: 事件类型，默认是"回复完成"。

        Returns:
            尚未落库的事件行。
        """
        return cls(
            conversation_id=conversation_id,
            turn_id=turn_id,
            message_id=message_id,
            kind=kind.value,
            payload_json=payload,
            created_at=now,
        )


class SealRequestRow(Base):
    """用户发起的一次封存：封哪个窗口、封到哪一层。

    摘要没写好之前一直是 pending，这期间收消息会被拒绝；完成后 result_window_id
    指向新窗口。取消只把状态改成 cancelled，窗口和消息原样不动。
    """

    __tablename__ = "seal_requests"
    __table_args__ = (
        CheckConstraint("target IN ('window', 'conversation')"),
        CheckConstraint("state IN ('pending', 'done', 'cancelled')"),
        # 一个窗口同时只有一次封存在等。
        Index(
            "ux_seal_requests_pending", "window_id", unique=True,
            sqlite_where=text("state = 'pending'"),
        ),
    )

    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.conversation_id"), nullable=False,
    )
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.window_id"), nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    through_turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    result_window_id: Mapped[str | None] = mapped_column(ForeignKey("windows.window_id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 第 21 版追加：对话级封存开出来的新对话；窗口级为空。
    # 追加在最后一列，和 ALTER TABLE 的位置一致，漂移测试才比得平。
    result_conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.conversation_id")
    )

    @classmethod
    def start(
        cls,
        request_id: str,
        conversation_id: str,
        window_id: str,
        target: SealTarget,
        through_turn_seq: int,
        now: datetime,
    ) -> "SealRequestRow":
        """排一次待等的封存。

        Args:
            request_id: 客户端生成的幂等标识。
            conversation_id: 对话标识。
            window_id: 要封的窗口。
            target: 封窗口还是封整条对话。
            through_turn_seq: 这份摘要要覆盖到的最后一轮。
            now: 发起时间。

        Returns:
            尚未落库的封存请求行。
        """
        return cls(
            request_id=request_id,
            conversation_id=conversation_id,
            window_id=window_id,
            target=target.value,
            state=SealState.PENDING.value,
            through_turn_seq=through_turn_seq,
            created_at=now,
        )


class WindowSealedEventRow(Base):
    """封存事务写入的待交付事件，确认后退出两个待处理索引。"""

    __tablename__ = "window_sealed_events"
    __table_args__ = (
        Index("ix_window_sealed_events_pending", "available_at", "created_at", "window_id",
              sqlite_where=text("acknowledged_at IS NULL")),
        Index("ix_window_sealed_events_order", "character_id", "created_at", "window_id",
              sqlite_where=text("acknowledged_at IS NULL")),
    )

    window_id: Mapped[str] = mapped_column(Text, ForeignKey("windows.window_id"), primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
