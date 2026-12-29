"""定义对话任务请求生成回复时的定位信息和候选结果。

对话执行器用 ReplyRequest 指定对话、回合与输入版本。回复服务将组装结果冻结为文本，
生成与原文重放都返回 ReplyDraft。模型协议和冻结格式留在回复模块，采用决定由对话模块作出。
"""

import json
from dataclasses import dataclass
from typing import Any


__all__ = ["ReplyRequest", "ReplyDraft"]


@dataclass(frozen=True)
class ReplyRequest:
    """一次生成请求：只带定位信息，材料由 reply 自己按需索取。

    Attributes:
        conversation_id: 所属对话。
        turn_id: 要回复的回合。
        input_version: 这次要回复的输入版本。
    """

    conversation_id: str
    turn_id: str
    input_version: int


@dataclass(frozen=True)
class ReplyDraft:
    """一条候选回复，还没被采用。

    先生成、后采用：生成不碰数据库，采用在一个事务里写消息、回合、任务和事件。

    Attributes:
        content: 回复正文（中文，展示在对话界面）。
        pose_name: 模型选的姿势名；没有可用选项时为 None。
        expression_name: 模型选的表情名；没有可用选项时为 None。
        raw_output: 模型返回的原文；占位实现没有原文时为 None。
        response_ja: 可选的日语配音台词；仅启用日语语音双语模式时由模型同步生成。
    """

    content: str
    pose_name: str | None = None
    expression_name: str | None = None
    raw_output: str | None = None
    response_ja: str | None = None

    @classmethod
    def from_content(
        cls,
        content: str,
        pose_name: str | None = None,
        expression_name: str | None = None,
        *,
        response_ja: str | None = None,
    ) -> "ReplyDraft":
        """按输出契约把一段台词写成草稿：原文就是同一份内容的 JSON。

        占位实现和测试用这个造草稿；采用阶段从原文重新解析，和真实模型走同一条路。

        Args:
            content: 台词。
            pose_name: 姿势名；None 表示让采用阶段回退到角色默认值。
            expression_name: 表情名；None 表示让采用阶段回退到角色默认值。
            response_ja: 可选的日语配音台词。

        Returns:
            带原文的草稿。
        """
        payload: dict[str, Any] = {"response_zh": content}
        if response_ja is not None and response_ja.strip():
            payload["response_ja"] = response_ja.strip()
        if pose_name is not None or expression_name is not None:
            payload["visual"] = {
                "pose_name": pose_name or "",
                "expression_name": expression_name or "",
            }
        return cls(
            content=content,
            pose_name=pose_name,
            expression_name=expression_name,
            raw_output=json.dumps(payload, ensure_ascii=False),
            response_ja=payload.get("response_ja"),
        )
