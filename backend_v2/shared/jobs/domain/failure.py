"""将任务异常转换为可保存和读取的失败记录。

执行器提供当前阶段和领取代次，仓储将记录写入 failure_json。历史记录缺少
失败类型和时间，读取时保留未知值，不能据此决定是否重试。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self

from shared.errors import JobExecutionError, PermanentFailure, StoredPayloadError, TemporaryFailure
from shared.llm_output import LlmOutputError
from shared.time import BackendTime


class FailureType(StrEnum):
    """记录异常本身的分类，任务耗尽重试次数也不改变原分类。"""

    TEMPORARY = "temporary"
    PERMANENT = "permanent"


@dataclass(frozen=True)
class JobFailure:
    """一次任务失败的诊断快照，kind 沿用旧记忆任务的任务类型字段。

    Attributes:
        failure_type: 失败分类（临时或永久）；旧历史记录缺失时为 None。
        error: 错误类型名称。
        detail: 安全的失败说明文本；旧历史记录缺失时为 None。
        occurred_at: 失败发生的 UTC 时间；旧历史记录缺失时为 None。
        kind: 任务类型标识；未提供时为 None。
        stage: 失败时任务所处的执行阶段；未提供时为 None。
        attempt: 本次失败对应的领取代次；未提供时为 None。
        model: 相关模型名称；不涉及模型时为 None。
        status_code: 上游返回的 HTTP 状态码；不适用时为 None。
        provider_code: 厂商返回的错误码；不适用时为 None。
    """

    failure_type: FailureType | None
    error: str
    detail: str | None
    occurred_at: datetime | None
    kind: str | None = None
    stage: str | None = None
    attempt: int | None = None
    model: str | None = None
    status_code: int | None = None
    provider_code: str | None = None

    def __post_init__(self) -> None:
        """核对字段类型，防止损坏的新记录被降级为旧格式。

        Raises:
            ValueError: 分类、发生时间或诊断字段不符合约定。
        """
        if not isinstance(self.error, str) or not self.error.strip():
            raise ValueError("缺少错误名称。")
        if self.failure_type is None:
            if self.occurred_at is not None:
                raise ValueError("历史记录不能只有发生时间。")
        elif (
            not isinstance(self.failure_type, FailureType)
            or not isinstance(self.occurred_at, datetime)
            or self.occurred_at.utcoffset() is None
            or self.detail is None
        ):
            raise ValueError("失败分类、时间或说明不完整。")
        for value in (self.detail, self.kind, self.stage, self.model, self.provider_code):
            if value is not None and not isinstance(value, str):
                raise ValueError("失败说明与标识必须为文本。")
        if self.attempt is not None and (type(self.attempt) is not int or self.attempt < 0):
            raise ValueError("领取代次必须为非负整数。")
        if self.status_code is not None and (
            type(self.status_code) is not int or not 100 <= self.status_code <= 599
        ):
            raise ValueError("无效的 HTTP 状态码。")

    @property
    def is_permanent(self) -> bool:
        """判断已分类的失败是否应停止重试。

        Raises:
            StoredPayloadError: 旧记录没有分类，无法推断重试策略。
        """
        if self.failure_type is None:
            raise StoredPayloadError("历史失败记录未保存失败类型。")
        return self.failure_type is FailureType.PERMANENT

    @classmethod
    def from_execution_error(
        cls, exc: Exception, *, kind: str, stage: str, attempt: int,
    ) -> Self:
        """在任务执行边界统一整理失败信息，保留厂商分类和安全诊断。

        输出校验异常可能包含模型正文，未知异常可能带有请求参数。两者仅记录类型和
        固定说明，原异常由执行器继续处理。任务的退避与终止条件留给各自仓储。

        Args:
            exc: 当前操作抛出的异常。
            kind: 任务类型。
            stage: 失败时实际执行的阶段。
            attempt: 领取代次。

        Returns:
            可保存到任务行的失败记录。
        """
        match exc:
            case LlmOutputError():
                error = TemporaryFailure(
                    "模型输出未通过校验。", error_type=exc.error_type or type(exc).__name__,
                    model=exc.model,
                )
            case TemporaryFailure() | PermanentFailure():
                error = exc
            case TimeoutError():
                error = TemporaryFailure("任务执行超时。", error_type="TimeoutError")
            case _:
                error = TemporaryFailure("任务执行失败。", error_type=type(exc).__name__)
        return cls.from_exception(error, kind=kind, stage=stage, attempt=attempt)

    @classmethod
    def from_exception(
        cls, error: JobExecutionError, *, kind: str | None = None,
        stage: str | None = None, attempt: int | None = None,
    ) -> Self:
        """从已分类异常提取诊断字段，不读取异常链或原始响应。

        Args:
            error: 业务模块或适配器已分类的异常。
            kind: 任务类型。
            stage: 失败发生时的实际阶段。
            attempt: 本次领取代次。

        Returns:
            带有发生时间的失败记录。

        Raises:
            TypeError: 异常尚未分类。
        """
        match error:
            case TemporaryFailure():
                failure_type = FailureType.TEMPORARY
            case PermanentFailure():
                failure_type = FailureType.PERMANENT
            case _:
                raise TypeError("任务异常必须先明确分类。")
        return cls(
            failure_type=failure_type, error=error.error_type or type(error).__name__,
            detail=str(error), occurred_at=BackendTime.now(), kind=kind, stage=stage,
            attempt=attempt, model=error.model, status_code=error.status_code,
            provider_code=error.provider_code,
        )

    def to_json(self) -> dict[str, object]:
        """生成数据库记录，旧格式不补造发生时间和失败类型。

        Returns:
            可直接写入 failure_json 的字典。
        """
        data: dict[str, object] = {"error": self.error}
        if self.failure_type is not None and self.occurred_at is not None:
            data.update(
                schema_version=1, failure_type=self.failure_type.value,
                occurred_at=BackendTime.utc(self.occurred_at).isoformat(),
            )
        for name in ("detail", "kind", "stage", "attempt", "model", "status_code", "provider_code"):
            value = getattr(self, name)
            if value is not None:
                data[name] = value
        return data

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> Self:
        """读取当前格式及历史任务的无版本失败记录。

        Args:
            data: 数据库中的失败记录。

        Returns:
            恢复的失败快照。

        Raises:
            StoredPayloadError: 版本未知、字段损坏或存在无法保留的字段。
        """
        if not isinstance(data, Mapping):
            raise StoredPayloadError("失败记录必须是对象。")
        values = dict(data)
        try:
            if "schema_version" in values:
                version = values.pop("schema_version")
                if type(version) is not int or version != 1:
                    raise StoredPayloadError("不支持的失败记录版本。")
                values["failure_type"] = FailureType(values["failure_type"])
                values["occurred_at"] = BackendTime.utc(datetime.fromisoformat(values["occurred_at"]))
            else:
                if "failure_type" in values or "occurred_at" in values:
                    raise StoredPayloadError("失败记录缺少版本号。")
                values.update(failure_type=None, occurred_at=None)
                values.setdefault("detail", None)
            return cls(**values)
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("失败记录字段无法恢复。") from exc
