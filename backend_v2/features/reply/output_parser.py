"""解析并校验模型返回的回复。

生成与采用共用相同的正文和视觉选项规则，解析失败时保留原文供任务诊断。
"""

from contracts.reply import ReplyDraft
from shared.llm_output import LlmOutputParser

from .domain.llm import ReplyOutputError, ReplyTruncatedError
from .domain.reply_input import CharacterMaterial


class ReplyOutputParser:
    """将模型响应还原为可采用的回复草稿。"""

    @staticmethod
    def read_reply(
        raw: str | None, material: CharacterMaterial, *,
        finish_reason: str | None = None, model: str | None = None,
    ) -> ReplyDraft:
        """把模型的返回读成一条候选回复。

        能兜的就兜：代码围栏剥掉、视觉名字不合法回退默认；只有真的说不清内容时才报错。
        撞到输出上限单独报截断，交给任务层重试；台词本身是否"说完"不在这里判断。

        Args:
            raw: 模型正文，采用阶段直接读取已保存原文。
            finish_reason: 本次生成的结束标记，重放时省略。
            model: 本次响应的模型名，供失败诊断使用。
            material: 当前角色的材料，提供可选项和默认值。

        Returns:
            候选回复。

        Raises:
            ReplyTruncatedError: 被输出上限截断。
            ReplyOutputError: 不是 JSON、不是对象、或缺少可用的正文。
        """

        try:
            ReplyOutputParser._require_finished(finish_reason)
            if not raw or not raw.strip():
                raise ReplyOutputError("模型没有返回有效正文。", error_type="EmptyOutput")
            content, pose_name, expression_name, response_ja = ReplyOutputParser._parse_reply(
                raw, material,
            )
        except ReplyOutputError as exc:
            # 解析不出来的那份原文恰恰最该留下：挂到异常上，任务层会记进任务行。
            exc.raw_output = raw
            exc.model = model
            raise
        return ReplyDraft(
            content=content,
            pose_name=pose_name,
            expression_name=expression_name,
            raw_output=raw,
            response_ja=response_ja,
        )

    @staticmethod
    def _parse_reply(
        content: str, material: CharacterMaterial,
    ) -> tuple[str, str | None, str | None, str | None]:
        """解析模型返回的 JSON。

        Args:
            content: 模型返回的原文。
            material: 当前角色的材料。

        Returns:
            正文、姿势名、表情名与可选日语配音台词。

        Raises:
            ReplyOutputError: 不是 JSON、不是对象、或缺少可用的正文。
        """

        try:
            data = LlmOutputParser.load_json_object(content)
        except (TypeError, ValueError) as exc:
            raise ReplyOutputError("模型返回的不是合法 JSON。") from exc
        text = data.get("response_zh")
        if not isinstance(text, str) or not text.strip():
            raise ReplyOutputError("模型返回缺少 response_zh。")

        raw_ja = data.get("response_ja")
        response_ja = raw_ja.strip() if isinstance(raw_ja, str) and raw_ja.strip() else None

        visual = data.get("visual")
        visual_fields = visual if isinstance(visual, dict) else {}
        pose, expression = material.resolve_visuals(
            visual_fields.get("pose_name"), visual_fields.get("expression_name"),
        )
        return text.strip(), pose, expression, response_ja

    @staticmethod
    def _require_finished(finish_reason: str | None) -> None:
        """检查模型是不是正常收尾。

        Args:
            finish_reason: 模型给的结束原因。

        Raises:
            ReplyTruncatedError: 撞到输出上限。
            ReplyOutputError: 其他非正常结束。
        """

        if finish_reason == "length":
            raise ReplyTruncatedError("回复达到输出上限，没说完。")
        if finish_reason not in (None, "stop"):
            raise ReplyOutputError(f"模型没有正常结束回复（{finish_reason}）。")

