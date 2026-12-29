"""组织主题记忆的生成、审核、分段、索引与激活阶段。

主题按角色领取待结算事件增量，在生成阶段调用输入处理器组装本批事件卡、
已绑定主题与关联召回材料，并在最多三次输出机会内完成纠错与硬规则校验，
随后交给审核、分段、索引和激活阶段推进。
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TypeVar

from shared.llm_output import LlmOutputError
from shared.errors import StoredPayloadError

from ...domain.execution import MemoryJobExecutionContext
from ...domain.topic.index_representation import TopicIndexDocument
from ...domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind
from ...domain.llm_progress import LlmCallProgress, LlmSample
from ...domain.topic.generation import (
    TopicOutputError, TopicReviewSource,
)
from ...domain.topic.progress import TopicJobProgress
from ...domain.topic.segmentation import MAX_SEGMENT_BLOCKS, TopicSegmentWindow
from .prompts.segmentation import SEGMENTATION_PROMPT
from ...vector.index_store import MemoryIndexStore
from .input_processor import TopicInputProcessor
from .output_parser import TopicOutputParser
from ...writer import MemoryWriter
from ..base import AppendUsage, MemoryGenerator, MemoryStageHandler


MAX_LLM_OUTPUT_ATTEMPTS = 3
_StageOutput = TypeVar("_StageOutput")


class TopicGenerator(MemoryGenerator):
    """组织同一批主题材料的生成、纠错、审核与发布。"""

    def __init__(
        self,
        input_processor: TopicInputProcessor,
        parser: TopicOutputParser,
        index_store: MemoryIndexStore,
        *,
        writer: MemoryWriter,
        review_writer: MemoryWriter,
        append_usage: AppendUsage,
    ) -> None:
        """装配主题取材、解析、审核、分段、索引与激活所需的依赖。

        Args:
            input_processor: 组装本批事件卡、关联材料与编号表的输入处理器。
            parser: 主题输出解析与硬校验器。
            index_store: 主题向量索引仓储。
            writer: 主题生成使用的模型写入器。
            review_writer: 主题审核使用的独立模型写入器。
            append_usage: 保存单次模型调用用量的方法。
        """
        super().__init__(writer=writer, append_usage=append_usage)
        self.parser = parser
        self.input_processor = input_processor
        self.index_store = index_store
        self.review_writer = review_writer

    def stages_for(self, kind: MemoryTaskKind) -> Mapping[str, MemoryStageHandler]:
        """按任务类型提供主题处理阶段。

        Args:
            kind: 记忆任务类型。

        Returns:
            阶段名到处理方法的映射，不支持该类型时返回空映射。
        """
        if kind != MemoryTaskKind.CONSOLIDATE_TOPIC:
            return {}
        return {
            "generate": self.generate,
            "review": self.review,
            "segment": self.segment,
            "index": self.index,
            "activate": self.activate,
        }

    async def review(self, job_context: MemoryJobExecutionContext) -> TopicJobProgress:
        """使用独立审核模型核对归属、证据和合并后的时间线。

        Args:
            job_context: 包含候选申请和审核材料快照的任务执行上下文。

        Returns:
            已审核的候选或带有返工意见的任务进度。
        """
        progress = job_context.job.topic_progress
        # 审核需要看到合并后的效果。用生成时保存的完整底稿和候选补齐变更日两侧，
        # 即使生成模型只看过局部历史，也能检查重复新增或遗漏旧事实。
        request = self.input_processor.build_review_request(progress)
        call = job_context.job.llm_call_progress or LlmCallProgress.start(request.system_prompt, request.payload)
        return await self._call_with_correction(
            job_context, LlmSample(call), lambda text: self.parser.parse_review(text, request, progress),
            writer=self.review_writer,
        )

    async def segment(self, job_context: MemoryJobExecutionContext) -> TopicJobProgress:
        """只重做审核后受影响的段，超限时先尝试自然切点。

        Args:
            job_context: 进入分段阶段的主题任务执行上下文。

        Returns:
            附带完整布局的候选，暂存和只补证不调用模型。
        """
        progress = job_context.job.topic_progress
        if not progress.review_source or not progress.review_summary or progress.review_feedback:
            raise StoredPayloadError("主题分段缺少审核通过的进度")
        bases = {topic.topic_id: topic.document for topic in progress.review_source.base_topics}
        applications = []
        # 重试从同一审核稿按相同顺序遍历，各局部请求独立重放已取得的响应。
        sample_index = 0
        # 一份申请对应一个主题。暂存卡没有申请，纯补证不会改变正文或分段边界。
        for app in progress.applications:
            if app.is_evidence_only:
                applications.append(app)
                continue
            segments = []
            # 超限窗口已经包含相邻段，整窗只向模型请求一次自然切分。
            for window in TopicSegmentWindow.collect(app.document, bases.get(app.target_topic_id)):
                if not window.entries:
                    for previous in window.previous_segments:
                        segments.append(replace(previous, current_state=None, hidden=previous.cut_end_date is not None))
                    continue
                if not window.affected:
                    segments.extend(window.previous_segments)
                    continue
                block_count = window.block_count(window.entries)
                if block_count <= MAX_SEGMENT_BLOCKS:
                    # 未超限，保留原段边界。开放尾段没有截止日，因此传入 [None]。
                    fixed_cuts = [window.end]
                else:
                    # 超限，先允许模型根据主题变化选择切点。
                    fixed_cuts = None

                while True:
                    payload = self.input_processor.build_segment_payload(app, window, fixed_cuts)
                    call = LlmCallProgress.start(SEGMENTATION_PROMPT, payload)
                    saved = job_context.job.llm_call_progress
                    if saved:
                        call = replace(call, samples=saved.samples)
                    sample = LlmSample(call, index=sample_index)
                    sample_index += 1
                    result = await self._call_with_correction(
                        job_context, sample, lambda text: self.parser.parse_segments(text, window, fixed_cuts),
                    )
                    if result:
                        segments.extend(result)
                        break
                    # 只有自然切点不可用时返回空结果，固定布局后只允许补写描述。
                    fixed_cuts = window.balanced_cuts()
            applications.append(replace(app, document=replace(app.document, segments=tuple(segments))))
        return replace(progress, applications=tuple(applications))

    async def index(self, job_context: MemoryJobExecutionContext) -> TopicJobProgress:
        """写入候选版本，全部暂存的批次跳过外部调用。

        Args:
            job_context: 进入索引阶段的主题任务执行上下文。

        Returns:
            已确认索引写入的进度，仓储据此推进至激活。
        """
        progress = job_context.job.topic_progress
        if progress.applications:
            await self.index_store.index_topics(TopicIndexDocument.build_batch(progress))
        return progress

    async def activate(self, job_context: MemoryJobExecutionContext) -> TopicJobProgress:
        """将已索引的候选交给仓储，在任务完成事务内发布并结算。"""
        return job_context.job.topic_progress

    async def generate(self, job_context: MemoryJobExecutionContext) -> TopicJobProgress:
        """读取本批事件卡和历史关联材料，在有限次纠错内生成主题整合草稿。

        Args:
            job_context: 本次执行的任务快照和调用计数。

        Returns:
            保留原取材范围、附带审核快照与候选申请的任务进度。

        Raises:
            TopicOutputError: 三次输出纠错机会均已用尽。
        """
        source = job_context.job.topic_progress
        call = job_context.job.llm_call_progress
        # source 是跨阶段的业务进度，call 是当前阶段还未提交的模型调用记录。
        if source.review_feedback:
            # 审核已驳回整批申请。返工须带上原材料、旧候选和意见，即使返工途中重领也一样。
            request = self.input_processor.build_regeneration_request(source)
        elif call and call.source:
            # 响应已保存，但生成阶段尚未提交。可能尚未解析首份响应，也可能已进入纠错。
            # call.source 保存编号和底稿等元数据。重新召回可能让相同编号指向另一张卡。
            request = self.input_processor.restore_request(TopicReviewSource.from_json(call.restore_source()))
        else:
            # 没有可恢复的生成材料时才查库和召回，包括原批次被部分接管后重新选卡。
            topic_input = await self.input_processor.prepare_topic(job_context.job)
            request = self.input_processor.build_topic_request(topic_input)
        # 返工附加的上次候选和审核意见只供本次生成，不能混进下一轮审核的原始证据。
        snapshot = source.review_source if source.review_feedback else request.review_source()
        call = call or LlmCallProgress.start(request.system_prompt, request.payload, snapshot.to_json())
        result = await self._call_with_correction(
            job_context, LlmSample(call), lambda text: self.parser.parse_topic_output(text, request),
        )
        # 生成只提出暂存建议。审核确认后才能填入 assessed_delta_ids，正式结算留给激活事务。
        return replace(
            source,
            pending_card_ids=result.pending_card_ids,
            review_source=snapshot, review_feedback="", review_summary="", assessed_delta_ids=(),
            applications=result.applications,
        )

    async def _call_with_correction(
        self, job_context: MemoryJobExecutionContext, sample: LlmSample, parse: Callable[[str], _StageOutput],
        *, writer: MemoryWriter | None = None,
    ) -> _StageOutput:
        """在当前租约内调用模型并最多执行两次整批输出纠错。

        Args:
            job_context: 本次领取的任务与调用计数。
            sample: 当前请求及对应的可恢复响应。
            parse: 当前阶段的输出校验和转换方法。
            writer: 指定审核客户端，省略时沿用生成客户端。

        Returns:
            当前阶段校验通过的结果。

        Raises:
            TopicOutputError: 所有输出机会均已用尽，任务停止自动重试。
        """
        feedback = ""
        for llm_output_attempt in range(1, MAX_LLM_OUTPUT_ATTEMPTS + 1):
            try:
                content = await self.call_model(job_context, sample, feedback, writer=writer)
                return parse(content)
            except LlmOutputError as error:
                if llm_output_attempt == MAX_LLM_OUTPUT_ATTEMPTS:
                    break
                feedback = self.input_processor.build_correction_feedback(error.errors)
        raise TopicOutputError("主题模型输出纠错次数已用完", error_type=LLM_OUTPUT_ATTEMPTS_EXHAUSTED)
