"""定义消息提交、历史查询和当前回复状态的公开契约。

路由将已校验的请求构造成命令，消息服务按对话标识和命令计算幂等指纹。
仓储用回执快照重放已提交的结果，快照格式独立于 HTTP 响应。
拿到回执表示消息已保存，回复仍由后台任务生成。历史页只公开可回传的游标，
取消结果只公开本次操作是否写入取消事件及其标识。
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
from typing import Any

from shared.time import BackendTime


class ReplyStatus(StrEnum):
    """界面可以展示的当前回复状态，自动退避期间仍可取消。"""

    IDLE = "idle"
    READY = "ready"
    RUNNING = "running"
    RETRYING = "retrying"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class ReplyStatusView:
    """当前输入版本对应的回复，已完成或尚无输入时没有任务标识。"""

    state: ReplyStatus
    turn_id: str | None = None
    input_version: int | None = None
    job_id: str | None = None

    @property
    def can_cancel(self) -> bool:
        """判断该回复是否仍可取消。"""
        return self.state in (ReplyStatus.READY, ReplyStatus.RUNNING, ReplyStatus.RETRYING)

    @property
    def can_retry(self) -> bool:
        """失败可续跑，取消可重新生成。"""
        return self.state in (ReplyStatus.FAILED, ReplyStatus.CANCELLED)


@dataclass(frozen=True)
class MessageCommand:
    """一次收消息请求；幂等指纹按这些字段原样计算。

    Attributes:
        request_id: 客户端生成的请求标识，同一标识只受理一次。
        content: 正文。
        client_created_at: 客户端时间；缺省时用服务端时间。HTTP 边界要求带时区。
        character_id: 角色标识；缺省时沿用对话所属角色。
    """

    request_id: str
    content: str
    client_created_at: datetime | None = None
    character_id: str | None = None

    def fingerprint(self, conversation_id: str) -> str:
        """算出幂等指纹。

        只包含请求里出现的字段：正文、对话、角色、客户端时间。
        服务端生成的标识不参与，否则重试就对不上了。

        Args:
            conversation_id: 路径里的对话标识。

        Returns:
            十六进制摘要。
        """
        client_time = self.client_created_at
        if client_time is not None and client_time.tzinfo is None:
            # 没带时区的按 UTC 处理：时区归一化之后才进指纹。
            client_time = client_time.replace(tzinfo=timezone.utc)
        payload = {
            "content": self.content,
            "conversation_id": conversation_id,
            "character_id": self.character_id,
            "client_created_at": (
                None if client_time is None else BackendTime.utc(client_time).isoformat()
            ),
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AcceptedMessage:
    """收消息事务返回的结果。

    Attributes:
        request_id: 客户端提交的幂等请求标识。
        message_id: 落库后的用户消息标识。
        turn_id: 消息所属的回合标识。
        input_version: 该回合当前的输入版本号。
        job_id: 本次提交创建或复用的回复任务标识。
        save_state: 消息持久化状态。
        generation_state: 回复生成任务状态。
    """

    request_id: str
    message_id: str
    turn_id: str
    input_version: int
    job_id: str
    save_state: str
    generation_state: str

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> "AcceptedMessage":
        """从幂等回执的快照还原收消息结果。"""
        return cls(**data)

    def to_snapshot(self) -> dict[str, str | int]:
        """返回幂等回执使用的持久化字段。"""
        return {
            "request_id": self.request_id,
            "message_id": self.message_id,
            "turn_id": self.turn_id,
            "input_version": self.input_version,
            "job_id": self.job_id,
            "save_state": self.save_state,
            "generation_state": self.generation_state,
        }


@dataclass(frozen=True)
class CancelReplyResult:
    """取消回复的结果，只有本次实际取消时才有事件标识。

    Attributes:
        event_id: 本次写入的取消事件标识；无可取消任务时为 None。
    """

    event_id: int | None

    @property
    def cancelled(self) -> bool:
        """本次操作是否产生了取消事件。"""
        return self.event_id is not None


@dataclass(frozen=True)
class ConversationMessage:
    """一条消息的读视图。

    Attributes:
        message_id: 消息唯一标识。
        turn_id: 所属回合标识。
        role: 消息角色，如 user 或 assistant。
        content: 消息正文。
        created_at: 服务端记录的消息创建 UTC 时间。
        client_created_at: 客户端上报的发送时间；未提供时为 None。
        pose_name: 角色消息选用的姿势名称；用户消息或未选择时为 None。
        expression_name: 角色消息选用的表情名称；用户消息或未选择时为 None。
    """

    message_id: str
    turn_id: str
    role: str
    content: str
    created_at: datetime
    client_created_at: datetime | None
    pose_name: str | None = None
    expression_name: str | None = None


@dataclass(frozen=True)
class MessageRecord:
    """按消息标识读取的单条消息公开视图（含所属对话与角色标识）。

    Attributes:
        message_id: 消息唯一标识。
        conversation_id: 所属对话标识。
        character_id: 所属角色标识。
        role: 消息角色（`user` 或 `character`）。
        content: 消息正文。
        pose_name: 角色消息选用的姿势名称；用户消息或未选择时为 None。
        expression_name: 角色消息选用的表情名称；用户消息或未选择时为 None。
        response_ja: 可选的日语配音台词；仅启用日语双语回复时有值。
    """

    message_id: str
    conversation_id: str
    character_id: str
    role: str
    content: str
    pose_name: str | None = None
    expression_name: str | None = None
    response_ja: str | None = None

    @property
    def is_character_message(self) -> bool:
        """判断该消息是否为角色回复消息。"""
        return self.role == "character"


@dataclass(frozen=True)
class MessagePage:
    """一页消息，按时间从旧到新。

    Attributes:
        window_id: 指定窗口时是那个窗口；连续读整条对话时是 None。
        older_window_id: 时间上更旧的一段窗口；它可能是 None。
        newer_window_id: 时间上更新的一段窗口；它可能是 None。
        items: 本页消息，从旧到新。
        next_cursor: 调用方可原样传回的前翻游标；None 表示这个范围到头了。
    """

    window_id: str | None
    older_window_id: str | None
    newer_window_id: str | None
    items: tuple[ConversationMessage, ...]
    next_cursor: str | None
