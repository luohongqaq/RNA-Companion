"""回复任务的阶段、领取结果、收尾结果和状态转移。

表按阶段 × 运行态 × 事件写全：执行器只跑当前阶段，推进到下一段由这张表决定。
"""

from dataclasses import dataclass
from enum import StrEnum

from shared.jobs import JobEvent, Phase, RetryPolicy, TransitionTable

from contracts.conversation import ConversationEvent


class ReplyStage(StrEnum):
    """回复任务走到哪一段。

    召回 → 组装 → 生成 → 采用，四段各是一条可以单独重试的路：召回失败不必重跑
    组装，组装超预算不必重跑召回，采用失败也不必再调一次模型。
    """

    RECALL = "recall"
    PREPARE = "prepare"
    GENERATE = "generate"
    ADOPT = "adopt"


@dataclass(frozen=True)
class ClaimedReplyJob:
    """领取到的一条回复任务。

    两个版本都是领取那一刻的快照，采用结果时都要比对：

    - 回合的 input_version 变了，说明用户又发了消息；
    - retry_count 变了，说明任务已被租约过期重领。

    任一条不成立，这份结果就作废。阶段也来自同一份快照：执行器从这一段开始，
    推进之后要自己记住走到哪一段。

    Attributes:
        job_id: 任务标识。
        turn_id: 所属回合。
        conversation_id: 所属对话，也是派发的串行键。
        expected_input_version: 这条任务对应的输入版本。
        retry_count: 领取时的领取代次，每次领取 +1。
        stage: 执行到哪一段，取值见 `ReplyStage`。
        character_id: 所属角色标识，供用量统计按角色记账。
    """

    job_id: str
    turn_id: str
    conversation_id: str
    expected_input_version: int
    retry_count: int
    stage: str
    character_id: str = ""


@dataclass(frozen=True)
class AdoptedReply:
    """一条被采用进对话的回复。

    Attributes:
        message_id: 写入的消息。
        turn_id: 所属回合。
        window_id: 所属窗口。
        event_id: 同一笔事务里写的事件；重复采用时为 None。
    """

    message_id: str
    turn_id: str
    window_id: str
    event_id: int | None


@dataclass(frozen=True)
class ReplyFailure:
    """一次执行失败的收尾结果。

    Attributes:
        retrying: 是否已经排进下一次重试。
        event: 终态时写下的事件；还会重试时为 None。
    """

    retrying: bool
    event: ConversationEvent | None


# 回复任务最多失败几次（含第一次）。到上限就转 failed，不再自动重试。
REPLY_RETRY = RetryPolicy(delays=(2, 4))
MAX_ATTEMPTS = 1 + len(REPLY_RETRY.delays)


REPLY_TRANSITIONS = TransitionTable({
    # 领取：任何阶段都从待领进入执行。
    (ReplyStage.RECALL, Phase.READY, JobEvent.CLAIMED): (ReplyStage.RECALL, Phase.RUNNING),
    (ReplyStage.PREPARE, Phase.READY, JobEvent.CLAIMED): (ReplyStage.PREPARE, Phase.RUNNING),
    (ReplyStage.GENERATE, Phase.READY, JobEvent.CLAIMED): (ReplyStage.GENERATE, Phase.RUNNING),
    (ReplyStage.ADOPT, Phase.READY, JobEvent.CLAIMED): (ReplyStage.ADOPT, Phase.RUNNING),
    # 成功：四段依次推进，采用之后结束。
    (ReplyStage.RECALL, Phase.RUNNING, JobEvent.DONE): (ReplyStage.PREPARE, Phase.RUNNING),
    (ReplyStage.PREPARE, Phase.RUNNING, JobEvent.DONE): (ReplyStage.GENERATE, Phase.RUNNING),
    (ReplyStage.GENERATE, Phase.RUNNING, JobEvent.DONE): (ReplyStage.ADOPT, Phase.RUNNING),
    (ReplyStage.ADOPT, Phase.RUNNING, JobEvent.DONE): (ReplyStage.ADOPT, Phase.DONE),
    # 失败与租约回收都退回本阶段的待领：阶段列留着，下次从这一段继续。
    (ReplyStage.RECALL, Phase.RUNNING, JobEvent.FAILED): (ReplyStage.RECALL, Phase.READY),
    (ReplyStage.PREPARE, Phase.RUNNING, JobEvent.FAILED): (ReplyStage.PREPARE, Phase.READY),
    (ReplyStage.GENERATE, Phase.RUNNING, JobEvent.FAILED): (ReplyStage.GENERATE, Phase.READY),
    (ReplyStage.ADOPT, Phase.RUNNING, JobEvent.FAILED): (ReplyStage.ADOPT, Phase.READY),
    (ReplyStage.RECALL, Phase.RUNNING, JobEvent.EXPIRED): (ReplyStage.RECALL, Phase.READY),
    (ReplyStage.PREPARE, Phase.RUNNING, JobEvent.EXPIRED): (ReplyStage.PREPARE, Phase.READY),
    (ReplyStage.GENERATE, Phase.RUNNING, JobEvent.EXPIRED): (ReplyStage.GENERATE, Phase.READY),
    (ReplyStage.ADOPT, Phase.RUNNING, JobEvent.EXPIRED): (ReplyStage.ADOPT, Phase.READY),
    # 重试也不会好：停在本阶段的终态。
    (ReplyStage.RECALL, Phase.RUNNING, JobEvent.PERMANENT): (ReplyStage.RECALL, Phase.FAILED),
    (ReplyStage.PREPARE, Phase.RUNNING, JobEvent.PERMANENT): (ReplyStage.PREPARE, Phase.FAILED),
    (ReplyStage.GENERATE, Phase.RUNNING, JobEvent.PERMANENT): (ReplyStage.GENERATE, Phase.FAILED),
    (ReplyStage.ADOPT, Phase.RUNNING, JobEvent.PERMANENT): (ReplyStage.ADOPT, Phase.FAILED),
    # 取消：采用提交之后任务已经是 done，取消找不到可取消的行。
    (ReplyStage.RECALL, Phase.READY, JobEvent.CANCELLED): (ReplyStage.RECALL, Phase.CANCELLED),
    (ReplyStage.RECALL, Phase.RUNNING, JobEvent.CANCELLED): (ReplyStage.RECALL, Phase.CANCELLED),
    (ReplyStage.PREPARE, Phase.READY, JobEvent.CANCELLED): (ReplyStage.PREPARE, Phase.CANCELLED),
    (ReplyStage.PREPARE, Phase.RUNNING, JobEvent.CANCELLED): (ReplyStage.PREPARE, Phase.CANCELLED),
    (ReplyStage.GENERATE, Phase.READY, JobEvent.CANCELLED): (ReplyStage.GENERATE, Phase.CANCELLED),
    (ReplyStage.GENERATE, Phase.RUNNING, JobEvent.CANCELLED): (ReplyStage.GENERATE, Phase.CANCELLED),
    (ReplyStage.ADOPT, Phase.READY, JobEvent.CANCELLED): (ReplyStage.ADOPT, Phase.CANCELLED),
    (ReplyStage.ADOPT, Phase.RUNNING, JobEvent.CANCELLED): (ReplyStage.ADOPT, Phase.CANCELLED),
    # 取消后的重新生成保留已有准备工作，但不能采用上一次已生成的原文。
    (ReplyStage.RECALL, Phase.CANCELLED, JobEvent.REOPENED): (ReplyStage.RECALL, Phase.READY),
    (ReplyStage.PREPARE, Phase.CANCELLED, JobEvent.REOPENED): (ReplyStage.PREPARE, Phase.READY),
    (ReplyStage.GENERATE, Phase.CANCELLED, JobEvent.REOPENED): (ReplyStage.GENERATE, Phase.READY),
    (ReplyStage.ADOPT, Phase.CANCELLED, JobEvent.REOPENED): (ReplyStage.GENERATE, Phase.READY),
    # 失败重试保留阶段，包括采用时对已生成原文的重放。
    (ReplyStage.RECALL, Phase.FAILED, JobEvent.REOPENED): (ReplyStage.RECALL, Phase.READY),
    (ReplyStage.PREPARE, Phase.FAILED, JobEvent.REOPENED): (ReplyStage.PREPARE, Phase.READY),
    (ReplyStage.GENERATE, Phase.FAILED, JobEvent.REOPENED): (ReplyStage.GENERATE, Phase.READY),
    (ReplyStage.ADOPT, Phase.FAILED, JobEvent.REOPENED): (ReplyStage.ADOPT, Phase.READY),
})


def next_reply_state(
    stage: str | ReplyStage, phase: str | Phase, event: str | JobEvent,
) -> tuple[ReplyStage, Phase]:
    """返回回复任务发生这件事之后所处的阶段和运行态。

    Args:
        stage: 当前阶段。
        phase: 当前运行态。
        event: 执行器观察到的事件。

    Returns:
        下一阶段和下一运行态。

    Raises:
        KeyError: 这个组合没有定义。
    """

    next_stage, next_phase = REPLY_TRANSITIONS.next(ReplyStage(stage), phase, event)
    return ReplyStage(next_stage), next_phase
