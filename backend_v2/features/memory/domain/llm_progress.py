"""保存一个记忆阶段的公共输入和各份采样的纠错历史。

同一阶段只存一次原始请求。重新领取时按顺序重放已返回的正文，交给原解析器
还原局部修改结果。只有尚未返回的调用需要访问模型。
"""

import json
from dataclasses import asdict, dataclass, field
from typing import Self

from shared.errors import StoredPayloadError
from shared.llm import LlmMessage


@dataclass(frozen=True)
class LlmTurn:
    """一轮已返回的正文、结束标记及下一次纠错所需的反馈。

    Attributes:
        content: 模型本轮返回的原始文本内容。
        finish_reason: 模型结束原因标记；缺失时为 None。
        feedback: 校验失败后追加给下一轮纠错的用户反馈指令。
    """

    content: str
    finish_reason: str | None
    feedback: str = ""


@dataclass(frozen=True)
class LlmCallProgress:
    """同一阶段的请求快照，采样序号从零开始，按 JSON 对象键保存。

    Attributes:
        system_prompt: 首次请求的系统指令文本。
        user_content: 规范化序列化后的原始材料 JSON 字符串。
        source: 与材料分开保存的审核快照元数据与底稿引用。
        sample_count: 该阶段配置的并行采样数量。
        samples: 以采样序号字符串为键、各轮响应元组为值的历史记录。
    """

    system_prompt: str
    user_content: str
    source: dict[str, object] = field(default_factory=dict)
    sample_count: int = 1
    samples: dict[str, tuple[LlmTurn, ...]] = field(default_factory=dict)

    @classmethod
    def start(cls, prompt: str, payload: dict, source: dict | None = None, count: int = 1) -> Self:
        """固定首次请求的序列化结果，编号表和底稿基线单独保存。

        Args:
            prompt: 首次调用的系统指令。
            payload: 原始材料。
            source: 生成时使用的审核快照及底稿引用。
            count: 并行采样数。

        Returns:
            尚无模型响应的阶段快照。
        """
        metadata = dict(source or {})
        metadata.pop("payload", None)
        return cls(prompt, json.dumps(payload, ensure_ascii=False, sort_keys=True), metadata, count)

    def restore_source(self) -> dict:
        """用唯一一份原始材料还原生成时的审核快照。"""
        return {**self.source, "payload": json.loads(self.user_content)}

    @classmethod
    def from_json(cls, data: dict) -> Self:
        """恢复各采样的响应，拒绝无法重放的历史。

        Args:
            data: 任务记录中当前阶段的模型调用快照。

        Returns:
            可按采样编号读取的阶段输入和响应历史。

        Raises:
            StoredPayloadError: 存储格式无法还原为模型调用快照。
        """
        try:
            samples = {
                key: tuple(LlmTurn(**turn) for turn in turns)
                for key, turns in data["samples"].items()
            }
            return cls(**{**data, "samples": samples})
        except (TypeError, KeyError, AttributeError) as exc:
            raise StoredPayloadError("记忆模型调用快照无效") from exc


@dataclass
class LlmSample:
    """单份采样独占的重放游标，生成器每次进入阶段时从头校验。

    Attributes:
        progress: 所属阶段的公共模型调用快照。
        index: 当前采样的从 0 开始序号。
        cursor: 当前重放读取到的轮次下标。
        turns: 本份采样已落库的历史响应轮次元组。
    """

    progress: LlmCallProgress
    index: int = 0
    cursor: int = 0
    turns: tuple[LlmTurn, ...] = field(init=False)

    def __post_init__(self) -> None:
        """只恢复自己的采样历史，不依赖并行请求的完成顺序。"""
        self.turns = self.progress.samples.get(str(self.index), ())

    def build_messages(self) -> tuple[LlmMessage, ...]:
        """在固定前缀后按时间追加模型正文和纠错指令。"""
        messages = [
            LlmMessage("system", self.progress.system_prompt),
            LlmMessage("user", self.progress.user_content),
        ]
        for turn in self.turns:
            if turn.content.strip():
                messages.append(LlmMessage("assistant", turn.content))
            messages.append(LlmMessage("user", turn.feedback))
        return tuple(messages)

    def merge_into(self, saved: dict | None) -> dict:
        """在写事务最新的快照上更新本份采样，保留并行返回的其他候选。

        Args:
            saved: 当前事务读取的快照，首次调用时为空。

        Returns:
            供仓储写入任务 JSON 的新快照。
        """
        data = saved or asdict(self.progress)
        samples = {**data["samples"], str(self.index): [asdict(turn) for turn in self.turns]}
        return {**data, "samples": samples}
