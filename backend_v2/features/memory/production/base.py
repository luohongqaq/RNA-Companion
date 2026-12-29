"""定义记忆生成器提供的业务阶段。

执行器按领取到的任务类型选择生成器，逐阶段请求产物。阶段返回完整的业务进度，
公共生成器先独立保存模型用量，再把正文交给各阶段解析。仓储核对领取代次。
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import replace
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from shared.llm_output import LlmOutputError
from shared.usage import bind_usage_character

from ..domain.execution import MemoryJobExecutionContext
from ..domain.job import MemoryTaskKind
from ..domain.job_progress import MemoryJobProgress
from ..domain.llm_progress import LlmSample, LlmTurn
from ..writer import MemoryWriter


logger = logging.getLogger("rna_companion.memory")
StageResult = MemoryJobProgress
AppendUsage = Callable[[str, int, Mapping[str, Any], LlmSample], Awaitable[bool]]


MemoryStageHandler = Callable[[MemoryJobExecutionContext], Awaitable[StageResult]]


class MissingMemoryStage(NotImplementedError):
    """生成器未接入所需的业务阶段。"""


class MemoryLeaseLost(Exception):
    """保存候选版本或记录模型用量时发现当前领取代次已失效。"""


class MemoryGenerator(ABC):
    """一种记忆的业务流程，可以负责多个任务类型。"""

    def __init__(
        self, *, writer: MemoryWriter, append_usage: AppendUsage,
    ) -> None:
        """接入生成模型和用量记录能力。

        Args:
            writer: 当前生成器默认使用的模型写入器。
            append_usage: 按任务标识和领取代次追加单次调用用量的方法。
        """
        self.writer = writer
        self.append_usage = append_usage

    async def call_model(
        self, job_context: MemoryJobExecutionContext, sample: LlmSample, feedback: str = "",
        *, writer: MemoryWriter | None = None,
    ) -> str:
        """先重放已有响应，缺少响应时才调用模型并原子保存正文和用量。

        Args:
            job_context: 本次执行的任务快照和调用计数。
            sample: 当前采样的原始请求、已返回的正文和重放位置。
            feedback: 针对上一轮输出的纠错指令。
            writer: 阶段专用客户端，省略时使用生成客户端。

        Returns:
            待解析的非空正文。

        Raises:
            MemoryLeaseLost: 仓储拒绝已失效的领取代次。
            JobExecutionError: 模型请求失败或响应无法使用。
        """
        # 外层纠错循环每次只取一份响应。重领时游标从零开始，每次前进一步，
        # 让同一解析器按原顺序重建结果。重放消耗原来的输出机会，但不会再次调用模型或记账。
        if sample.cursor < len(sample.turns):
            turn = sample.turns[sample.cursor]
            sample.cursor += 1
            return self._check_output(turn)

        job = job_context.job
        # 走到这里说明历史响应已用完。若上一份输出需要纠错，先把反馈附到它上面，
        # 这样下一次网络请求失败后仍能还原当时的对话。
        if sample.turns and not sample.turns[-1].feedback:
            sample.turns = (*sample.turns[:-1], replace(sample.turns[-1], feedback=feedback))
            save = job_context.save_feedback
            if save is not None and not await save(job.job_id, job.attempt, sample):
                raise MemoryLeaseLost

        # 在等待模型前分配序号，调用顺序不受响应先后影响。
        call_seq = job_context.next_call_seq()
        client = self.writer if writer is None else writer
        result = await client.write(sample.build_messages())
        turn = LlmTurn(result.content or "", result.finish_reason)
        sample.turns = (*sample.turns, turn)
        sample.cursor += 1
        counts = result.usage
        usage = {
            "stage": job.stage,
            "call_seq": call_seq,
            "model": result.model,
            "input_tokens": counts.input_tokens if counts else None,
            "output_tokens": counts.output_tokens if counts else None,
        }
        if counts and counts.cache_hit_tokens is not None:
            usage["cache_hit_tokens"] = counts.cache_hit_tokens
        if counts and counts.cache_miss_tokens is not None:
            usage["cache_miss_tokens"] = counts.cache_miss_tokens
        # 响应和用量先一起保存，之后调用方才解析正文、提交阶段产物。
        # 因此数据库有模型响应不代表该阶段已完成，也不代表响应一定有错。
        if not await self.append_usage(job.job_id, job.attempt, usage, sample):
            raise MemoryLeaseLost
        logger.info(
            "memory.usage model=%s prompt_tokens=%s completion_tokens=%s",
            result.model, usage["input_tokens"], usage["output_tokens"],
        )

        return self._check_output(turn, result.model)

    @staticmethod
    def _check_output(result: LlmTurn, model: str | None = None) -> str:
        """对重放和新响应使用相同的截断与空正文检查。

        Args:
            result: 本次调用或从任务进度恢复的模型响应。
            model: 记录输出错误时使用的模型名。

        Returns:
            可交给业务解析器的正文。

        Raises:
            LlmOutputError: 输出截断、异常结束或正文为空，需要反馈纠错。
        """
        if result.finish_reason == "length":
            raise LlmOutputError(
                "输出达到长度上限，请精简内容并返回完整 JSON。", error_type="TruncatedOutput",
                model=model,
            )
        if result.finish_reason not in (None, "stop"):
            raise LlmOutputError(
                "生成未正常结束，请返回完整 JSON。", error_type="UnfinishedOutput",
                model=model,
            )
        if not isinstance(result.content, str) or not result.content.strip():
            raise LlmOutputError("记忆模型返回了空正文。", error_type="EmptyOutput", model=model)
        return result.content

    @abstractmethod
    def stages_for(self, kind: MemoryTaskKind) -> Mapping[str, MemoryStageHandler]:
        """返回该任务各阶段的处理方法，不支持的任务类型返回空映射。

        Args:
            kind: 记忆任务类型。

        Returns:
            阶段名到处理方法的映射，不支持该类型时返回空映射。
        """

    async def execute_stage(self, job_context: MemoryJobExecutionContext) -> StageResult:
        """按已持久化的恢复点执行一个阶段。

        Args:
            job_context: 本次领取的执行状态。

        Returns:
            执行本阶段后要提交的完整业务进度。

        Raises:
            MissingMemoryStage: 该类型未绑定当前阶段的处理方法。
        """
        job = job_context.job
        handler = self.stages_for(job.kind).get(job.stage)
        if handler is None:
            raise MissingMemoryStage(f"记忆任务 {job.kind.value} 的阶段 {job.stage} 没有执行器。")
        with bind_usage_character(job.character_id):
            return await handler(job_context)
