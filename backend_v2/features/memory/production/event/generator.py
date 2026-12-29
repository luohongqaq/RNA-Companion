"""组织事件记忆的并行提取、审核合稿、索引与激活阶段。

多份提取共用一次取材，各自纠错。审核从已提交的快照恢复材料，
只把审核通过的变更合并到原卡，随后交给索引和激活阶段。
"""

import asyncio
from collections.abc import Callable, Mapping
from typing import TypeVar

from shared.errors import PermanentFailure, StoredPayloadError, TemporaryFailure
from shared.llm_output import LlmOutputError

from ...domain.event.extraction import EventExtractionResult, EventOutputError
from ...domain.event.generation import EventGenerationRequest, EventReviewSource
from ...domain.llm_progress import LlmCallProgress, LlmSample
from ...domain.event.progress import EventJobProgress
from ...domain.execution import MemoryJobExecutionContext
from ...domain.index_representation import EventIndexDocument
from ...domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind
from ...vector.index_store import MemoryIndexStore
from .input_processor import EventInputProcessor
from .output_parser import EventOutputParser
from ...writer import MemoryWriter
from ..base import AppendUsage, MemoryGenerator, MemoryStageHandler


MAX_LLM_OUTPUT_ATTEMPTS = 3
Output = TypeVar("Output")


class EventGenerator(MemoryGenerator):
    """事件提取按获知日取材，在有限次数纠错内生成候选卡片。"""

    def __init__(
        self,
        input_processor: EventInputProcessor,
        parser: EventOutputParser,
        index_store: MemoryIndexStore,
        *,
        writer: MemoryWriter,
        review_writer: MemoryWriter,
        append_usage: AppendUsage,
        generation_count: int = 3,
    ) -> None:
        """装配事件取材、解析、向量索引与审核所需的依赖。

        Args:
            input_processor: 按获知日取材并组装请求的事件输入处理器。
            parser: 事件输出解析器。
            index_store: 负责编码并确认写入事件卡向量的索引仓储。
            writer: 事件提取使用的模型写入器。
            review_writer: 合并候选使用的独立审核客户端。
            append_usage: 保存单次模型调用用量的方法。
            generation_count: 同一份材料并行提取的份数。
        """
        super().__init__(writer=writer, append_usage=append_usage)
        self.parser = parser
        self.review_writer = review_writer
        self.generation_count = generation_count
        self.input_processor = input_processor
        self.index_store = index_store

    def stages_for(self, kind: MemoryTaskKind) -> Mapping[str, MemoryStageHandler]:
        """按任务类型提供事件处理阶段。

        Args:
            kind: 记忆任务类型。

        Returns:
            阶段名到处理方法的映射，不支持该类型时返回空映射。
        """
        if kind != MemoryTaskKind.EXTRACT_EVENTS:
            return {}
        return {"generate": self.generate, "review": self.review, "index": self.index, "activate": self.activate}

    async def index(self, job_context: MemoryJobExecutionContext) -> EventJobProgress:
        """为新建和正文升版的事件卡写入并确认向量索引。

        仅补证、仅调整淡忘属性或零卡变更时直接跳过外部索引调用。

        Args:
            job_context: 当前索引阶段的执行上下文。

        Returns:
            原样返回审核后的进度，供激活阶段原子落库。

        Raises:
            StoredPayloadError: 缺少已提交的生成快照或审核结果。
        """
        progress = job_context.job.event_progress
        if progress.review_source is None or progress.cards is None:
            raise StoredPayloadError("事件索引缺少已提交的生成快照或审核结果")
        # 对照生成时的同日卡底稿筛出需要写索引的正文。仅补充证据时可直接进入激活。
        documents = EventIndexDocument.build_batch(
            progress.cards, progress.review_source.same_day_cards, progress.review_source.acquire_date,
            progress.candidate_revisions,
        )
        if documents:
            await self.index_store.index_event_cards(documents)
        return progress

    async def activate(self, job_context: MemoryJobExecutionContext) -> EventJobProgress:
        """将已确认索引的进度原样交给仓储在同一写事务内发布。

        Args:
            job_context: 当前激活阶段的执行上下文。

        Returns:
            待原子落库的完整事件进度。
        """
        # 正式写入与窗口完成标记由 EventJobPolicy 在阶段提交事务内原子完成。
        return job_context.job.event_progress

    async def generate(self, job_context: MemoryJobExecutionContext) -> EventJobProgress:
        """读取同日待处理窗口和正式卡，生成并通过校验后返回事件进度。

        Args:
            job_context: 本次执行的任务快照和调用计数。

        Returns:
            包含原始材料与全部有效草稿的进度，合法空提取也算一份。

        Raises:
            EventOutputError: 所有提取均耗尽输出纠错机会。
            TemporaryFailure: 没有可用草稿且遇到暂时故障。
            PermanentFailure: 没有可用草稿且遇到永久故障。
        """
        call = job_context.job.llm_call_progress
        if call is None:
            # 多份候选读取同一批窗口和同日卡，只做一次取材。审核时各份候选的卡号、
            # 回合号必须指向相同材料，才能把互相补充的事实合成一份变更。
            event_input = await self.input_processor.prepare_event(job_context.job)
            request = self.input_processor.build_event_request(event_input)
            call = LlmCallProgress.start(
                request.system_prompt, request.payload, request.review_source().to_json(), self.generation_count,
            )
        else:
            # 采样数量和原始卡片编号随首次响应固定，重启后继续缺失的采样。
            source = EventReviewSource.from_json(call.restore_source())
            request = EventGenerationRequest(
                system_prompt=call.system_prompt, payload=source.payload,
                character_id=source.character_id, acquire_date=source.acquire_date,
                source_window_ids=source.source_window_ids, numbering=source.numbering,
                same_day_cards=source.same_day_cards, candidate_baselines=source.candidate_baselines,
                turn_window_ids=source.turn_window_ids, user_appellation=source.user_appellation,
            )
        # 每个 index 对应独立采样，各自重放响应和纠错。某份的错误反馈不会传给其他份。
        # 只有模型调用失败可以按份隔离。租约失效、取消和程序异常要停止整批。
        tasks = [
            asyncio.create_task(self._extract_candidate(job_context, request, LlmSample(call, index)))
            for index in range(call.sample_count)
        ]
        try:
            outputs = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # gather 按提交顺序返回。只要有一份合法草稿就可以审核，无需为失败的采样重跑整批。
        # 全部失败时优先处理永久故障，再判断是否有值得退避的网络故障。
        candidates = tuple(output for output in outputs if isinstance(output, str))
        if not candidates:
            for failure in outputs:
                if isinstance(failure, PermanentFailure):
                    raise failure
            for failure in outputs:
                if isinstance(failure, TemporaryFailure) and not isinstance(failure, LlmOutputError):
                    raise failure
            raise EventOutputError("所有事件提取均纠错耗尽", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)
        return EventJobProgress(
            acquire_date=request.acquire_date, review_source=request.review_source(), candidates=candidates,
        )

    async def _extract_candidate(
        self, job_context: MemoryJobExecutionContext, request: EventGenerationRequest, sample: LlmSample,
    ) -> str | TemporaryFailure | PermanentFailure:
        """独立校验一份草稿，保留模型的原始编号供审核使用。

        Args:
            job_context: 同批共享的领取快照和调用计数。
            request: 未附加纠错反馈的生成材料。
            sample: 该采样独立的响应历史。

        Returns:
            合法的候选文本或本份采样的模型故障。
        """
        def validate(content: str) -> str:
            """校验草稿但不合并底稿，避免每份草稿各自生成新卡标识。

            Args:
                content: 单次提取的原始正文。

            Returns:
                通过校验的原文。
            """
            self.parser.parse_event(content, request)
            return content

        try:
            return await self._call_with_correction(job_context, request, self.writer, validate, sample)
        except StoredPayloadError:
            # 进度或用量记录损坏会影响整批，不能按单份模型故障降级。
            raise
        except (TemporaryFailure, PermanentFailure) as error:
            return error

    async def review(self, job_context: MemoryJobExecutionContext) -> EventJobProgress:
        """从生成快照恢复审核材料，核验合稿后一次性合并同日卡。

        Args:
            job_context: 当前审核阶段的执行上下文。

        Returns:
            供索引和发布使用的候选卡、变更摘要与取舍说明。

        Raises:
            StoredPayloadError: 缺少已经提交的原始请求或候选。
            EventOutputError: 审核输出纠错次数耗尽。
        """
        progress = job_context.job.event_progress
        if progress.review_source is None or not progress.candidates:
            raise StoredPayloadError("事件审核缺少已提交的生成材料或候选")
        request = self.input_processor.build_review_request(progress.review_source, progress.candidates)

        def apply_reviewed_changes(content: str) -> EventExtractionResult:
            """在同一次纠错范围内校验审核输出和底稿合并结果。

            Args:
                content: 审核模型返回的完整变更。

            Returns:
                按原卡合并后的结果。
            """
            # 模型先将多份草稿核实成一套操作，后端再把操作应用到同日正式卡的副本。
            # 合并冲突也反馈给审核模型，避免重新执行前一阶段的多份提取。
            extraction = self.parser.parse_event(content, request)
            return extraction.apply_to_base_cards(request)

        result = await self._call_with_correction(job_context, request, self.review_writer, apply_reviewed_changes)
        return progress.with_review(result)

    async def _call_with_correction(
        self, job_context: MemoryJobExecutionContext, request: EventGenerationRequest,
        writer: MemoryWriter, parse: Callable[[str], Output],
        sample: LlmSample | None = None,
    ) -> Output:
        """在当前租约内调用模型并最多执行两次整批输出纠错。

        Args:
            job_context: 本次领取的任务和调用计数。
            request: 尚未附加纠错信息的原始事件提取请求。
            writer: 当前阶段的模型客户端。
            parse: 本阶段的校验与结果转换方法。
            sample: 提取时按份传入，审核时只需恢复一份合稿历史。

        Returns:
            当前阶段校验通过的草稿或审核合并结果。

        Raises:
            EventOutputError: 所有输出机会均已用尽，任务停止自动重试。
        """
        sample = sample or LlmSample(job_context.job.llm_call_progress or LlmCallProgress.start(
            request.system_prompt, request.payload,
        ))
        feedback = ""
        for llm_output_attempt in range(1, MAX_LLM_OUTPUT_ATTEMPTS + 1):
            try:
                content = await self.call_model(job_context, sample, feedback, writer=writer)
                return parse(content)
            except LlmOutputError as error:
                if llm_output_attempt == MAX_LLM_OUTPUT_ATTEMPTS:
                    break
                feedback = self.input_processor.build_correction_feedback(error.errors)
        raise EventOutputError("事件模型输出纠错次数已用完", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)
