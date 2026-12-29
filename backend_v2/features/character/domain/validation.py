"""汇总角色包校验中发现的问题，判断能否登记。

各项资源检查产生 Issue，整包校验按发现顺序汇成 Report。只有错误会阻止登记，
警告仍返回给调用方。问题属于向导的哪一步，由 wizard/character/steps.py 决定。
"""

from dataclasses import dataclass

from contracts.character import Issue


ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Report:
    """一次校验的结果，问题按发现顺序排列。

    Attributes:
        issues: 全部问题，含 warning。
    """

    issues: tuple[Issue, ...] = ()

    @property
    def codes(self) -> tuple[str, ...]:
        """列出全部问题码，便于断言和前端分类。

        Returns:
            与 issues 同序的问题码。
        """

        return tuple(issue.code for issue in self.issues)

    @property
    def errors(self) -> tuple[Issue, ...]:
        """列出阻断登记的问题。

        Returns:
            level 为 error 的问题。
        """

        return tuple(issue for issue in self.issues if issue.level == ERROR)

    @property
    def ok(self) -> bool:
        """判断这个包能不能登记。

        Returns:
            True 表示没有阻断问题；warning 不影响结果。
        """

        return not self.errors
