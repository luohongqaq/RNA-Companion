"""描述一个模块的表结构版本与迁移顺序。

模块提供各版本脚本和旧名，迁移器负责在事务内应用变更并更新台账。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ModuleSchema:
    """一个模块的建表脚本，按版本递增。

    Attributes:
        name: 模块名，作为版本台账里的主键。
        versions: 第 i 项是把版本 i 升到 i+1 的语句。
        rebuilds: 这些版本会重建被别人引用的表。执行到它们时整个升级事务关闭外键检查，
            提交前再核对；同一事务里一起执行的其余版本也在这个范围里。
        former_names: 这个模块用过的旧名字。改过名的老库台账还挂在旧名字下面，
            升级前先认领过来，否则会被当成一个全新的模块从头建表。
    """

    name: str
    versions: tuple[tuple[str, ...], ...]
    rebuilds: tuple[int, ...] = ()
    former_names: tuple[str, ...] = ()

    @property
    def latest(self) -> int:
        """返回该模块的最新版本号。"""
        return len(self.versions)
