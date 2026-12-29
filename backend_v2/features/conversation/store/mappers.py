"""行与领域对象之间的转换。

仓储脚本通过这里将持久化字段还原为业务值，包括封存目标和内部状态。
查询、写入及事务提交由脚本和仓储负责。
"""

from contracts.conversation import (
    AcceptedMessage,
    Conversation,
    ConversationEvent,
    ConversationEventKind,
    ConversationMessage,
    SealRequest,
    SealState,
    SealTarget,
    Window,
)
from .orm_models import (
    ConversationEventRow, ConversationRow, MessageRow, ReplyJobRow, SealRequestRow, WindowRow, TurnRow,
)


class ConversationMapper:
    """对话的行与领域对象互转。"""

    @staticmethod
    def from_row(row: ConversationRow) -> Conversation:
        """把数据库行转成领域对象。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            对话。
        """
        return Conversation(
            conversation_id=row.conversation_id,
            character_id=row.character_id,
            created_at=row.created_at,
        )

class WindowMapper:
    """窗口的行与领域对象互转。"""

    @staticmethod
    def from_row(row: WindowRow) -> Window:
        """把数据库行转成窗口读视图。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            窗口。
        """
        return Window(
            window_id=row.window_id,
            conversation_id=row.conversation_id,
            window_seq=row.window_seq,
            status=row.status,
            title=row.title,
            created_at=row.created_at,
            sealed_at=row.sealed_at,
        )


class MessageMapper:
    """消息的行与领域对象互转。"""

    @staticmethod
    def from_row(row: MessageRow) -> ConversationMessage:
        """把数据库行转成消息读视图。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            消息。
        """
        return ConversationMessage(
            message_id=row.message_id,
            turn_id=row.turn_id,
            role=row.role,
            content=row.content,
            created_at=row.created_at,
            client_created_at=row.client_created_at,
            pose_name=row.pose_name,
            expression_name=row.expression_name,
        )


class AcceptedMessageMapper:
    """将收消息事务写入的行组装成回执。"""

    @staticmethod
    def assemble(
        request_id: str, message: MessageRow, turn: TurnRow, job: ReplyJobRow,
    ) -> AcceptedMessage:
        """把刚写入的三行组装成结果。

        Args:
            request_id: 请求标识。
            message: 写入的用户消息。
            turn: 写入或推进后的回合。
            job: 登记的任务。

        Returns:
            收消息结果。
        """
        return AcceptedMessage(
            request_id=request_id,
            message_id=message.message_id,
            turn_id=turn.turn_id,
            input_version=turn.input_version,
            job_id=job.job_id,
            save_state="saved",
            generation_state=job.state,
        )

class ConversationEventMapper:
    """事件行与领域对象互转。"""

    @staticmethod
    def from_row(row: ConversationEventRow) -> ConversationEvent:
        """把数据库行转成事件。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            事件。
        """
        payload = dict(row.payload_json)
        # 旧交接事件也通过同一入口补读，保留事件编号与原始存档。
        if row.kind == ConversationEventKind.HANDOFF_READY:
            for old, new in (("session_id", "window_id"), ("predecessor_session_id", "predecessor_window_id")):
                if old in payload:
                    payload.setdefault(new, payload.pop(old))
        return ConversationEvent(
            event_id=row.event_id,
            conversation_id=row.conversation_id,
            turn_id=row.turn_id,
            message_id=row.message_id,
            kind=ConversationEventKind(row.kind),
            payload=payload,
            created_at=row.created_at,
        )


class SealRequestMapper:
    """封存请求的行与领域对象互转。"""

    @staticmethod
    def from_row(row: SealRequestRow) -> SealRequest:
        """把数据库行转成封存请求。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            封存请求。
        """
        return SealRequest(
            request_id=row.request_id,
            conversation_id=row.conversation_id,
            window_id=row.window_id,
            target=SealTarget(row.target),
            state=SealState(row.state),
            through_turn_seq=row.through_turn_seq,
            result_window_id=row.result_window_id,
            result_conversation_id=row.result_conversation_id,
            created_at=row.created_at,
            finished_at=row.finished_at,
        )
