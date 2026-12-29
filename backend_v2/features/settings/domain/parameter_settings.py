"""定义用户可覆盖的配置字段与表单值的通用校验规则。

以 UNSET 为默认值的字段才映射到业务 Config。未提交的值沿用启动配置，
显式 null 则交由对应模块决定是否允许。密钥及装配开关单独传入。
"""

from dataclasses import dataclass, fields
from math import isfinite
from typing import ClassVar, Self

from contracts.settings import UNSET
from shared.errors import InvalidInputError


@dataclass(frozen=True)
class ParameterSettings:
    """管理单个业务配置组的可编辑参数。"""

    # 仅控制服务装配的开关允许从表单读取，但不写进业务 Config。
    switches: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def from_values(cls, values: dict, **private_values) -> Self:
        """校验单组表单字段，只有调用方可单独传入密钥等内部值。"""
        allowed = cls.editable_fields() + cls.switches
        if any(name not in allowed for name in values):
            raise InvalidInputError("包含不支持的设置项")
        return cls(**values, **private_values)

    @classmethod
    def editable_fields(cls) -> tuple[str, ...]:
        """从字段声明中提取允许覆盖的业务参数。"""
        return tuple(item.name for item in fields(cls) if item.default is UNSET)

    def _parameters(self) -> dict:
        """只返回用户显式设置的值，保留明确提交的 null。"""
        values = {}
        for name in self.editable_fields():
            value = getattr(self, name)
            if value is not UNSET:
                values[name] = value
        return values

    def __post_init__(self) -> None:
        """检查数值和思考强度的输入类型，具体取值范围由业务配置判断。"""
        for name, value in self._parameters().items():
            if name.endswith("_effort"):
                if value not in ("disabled", "low", "medium", "high", "max", None):
                    raise InvalidInputError("思考强度无效")
            elif value is not None and type(value) is not int:
                if type(value) is not float or not isfinite(value):
                    raise InvalidInputError(f"{name} 必须是有限数值")
