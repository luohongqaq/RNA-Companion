"""定义跨记忆类型共用的枚举、公开异常与同包格式化辅助。

供 daily.py、event.py、topic.py 和 operations.py 共同引用；包外调用方通过
contracts.memory 统一导入其中的公开枚举与异常。
"""

from datetime import date
from enum import StrEnum

from shared.errors import BusinessError, PermanentFailure


class MemoryDocumentKind(StrEnum):
    """对外公开查询的正式记忆文档类型。"""

    DAILY = "daily"
    TOPIC = "topic"


class DateFilterKind(StrEnum):
    """事件与主题按日期筛选时的日期口径。"""

    ACQUIRE = "acquire"  # 按聊到该事的获知日期筛选。
    OCCURRENCE = "occurrence"  # 按事件明确记录的实际发生日期筛选。


class SnapshotUnavailableError(BusinessError):
    """请求的目录快照版本已清理、尚未提交或对应历史正文缺失。"""

    code = "memory_snapshot_unavailable"


class MemorySourceChanged(PermanentFailure):
    """窗口原文或前驱摘要不满足取材要求。"""

    code = "memory_source_changed"


# 独立事件与主题条目渲染用的中文主体和计划状态标签。
_FACT_ACTOR_LABELS = {"user": "对方", "assistant": "我", "other": "其他人"}
_PLAN_RESOLUTION_LABELS = {"open": "待跟进", "done": "已完成", "dropped": "已放弃"}


def _date_in_range(target_date: date | None, start_date: date | None, end_date: date | None) -> bool:
    """判断可选日期是否落在闭区间 [start_date, end_date] 内。

    Args:
        target_date: 待检查的日期；缺失时在有区间约束下不匹配。
        start_date: 区间起始日期（含当天），为 None 表示不限下界。
        end_date: 区间结束日期（含当天），为 None 表示不限上界。

    Returns:
        无日期范围约束或日期落在区间内时返回 True。
    """
    if start_date is None and end_date is None:
        return True
    if target_date is None:
        return False
    if start_date is not None and target_date < start_date:
        return False
    if end_date is not None and target_date > end_date:
        return False
    return True


def _format_fact_entry(entry: object, *, user_appellation: str = "对方") -> str:
    """将单条事件或计划记录格式化为不含内部证据的公开文本行。

    Args:
        entry: 公开的事件卡或主题条目视图（具备 kind、actor、statement 等只读属性）。
        user_appellation: 角色对用户的称呼；主体为 `user` 时替换默认的“对方”。

    Returns:
        带主体、时间与计划状态的单行文本。
    """
    actor = getattr(entry, "actor")
    kind = getattr(entry, "kind")
    statement = getattr(entry, "statement")
    occurrence_time = getattr(entry, "occurrence_time", None)
    target_time = getattr(entry, "target_time", None)
    resolution = getattr(entry, "resolution", None)

    if actor == "user":
        actor_label = user_appellation.strip() or "对方"
    else:
        actor_label = _FACT_ACTOR_LABELS.get(actor, actor)
    tags: list[str] = []
    if kind == "event":
        if occurrence_time is not None:
            tags.append(f"发生日：{occurrence_time}")
    else:
        if resolution is not None:
            tags.append(_PLAN_RESOLUTION_LABELS.get(resolution, resolution))
        if target_time is not None:
            tags.append(f"目标日：{target_time}")
    suffix = f"（{'，'.join(tags)}）" if tags else ""
    prefix = "计划" if kind == "plan" else "事件"
    return f"- [{prefix}｜{actor_label}] {statement}{suffix}"
