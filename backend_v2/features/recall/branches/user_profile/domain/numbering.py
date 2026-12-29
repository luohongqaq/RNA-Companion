"""为本次选材读到的画像分配连续编号。

同一画像重复展示时复用编号，提交后用它还原画像标识和版本。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .tools import RecallUserProfileCategory


@dataclass(frozen=True, kw_only=True)
class NumberedUserProfileItem:
    """用户画像选材分支独立的临时正整数编号到固定快照有效用户画像的映射项。

    Attributes:
        item_id: 本分支分配的 1-based 正整数编号。
        fact_id: 快照中的正式用户画像标识。
        revision: 固定快照锁定的用户画像正文版本号。
        category: 所属 7 大固定栏目枚举。
        name: 展示给模型的简短用户画像标题。
    """

    item_id: int
    fact_id: str
    revision: int
    category: RecallUserProfileCategory
    name: str

    def __post_init__(self) -> None:
        """校验编号与正式用户画像标识的合法性。"""
        if self.item_id <= 0:
            raise ValueError("用户画像临时编号必须为正整数。")
        if not self.fact_id.strip():
            raise ValueError("正式用户画像标识不能为空。")
        if self.revision < 1:
            raise ValueError("正式用户画像版本号必须为正整数。")

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。"""
        return {
            "item_id": self.item_id,
            "fact_id": self.fact_id,
            "revision": self.revision,
            "category": self.category.value,
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> NumberedUserProfileItem:
        """从持久化字典还原编号映射项。"""
        return cls(
            item_id=int(payload["item_id"]),
            fact_id=str(payload["fact_id"]),
            revision=int(payload["revision"]),
            category=RecallUserProfileCategory(payload["category"]),
            name=str(payload["name"]),
        )


@dataclass(frozen=True)
class UserProfileNumbering:
    """用户画像选材分支的不可变编号分配表，与事件选材分支编号互不干扰。"""

    items: tuple[NumberedUserProfileItem, ...] = ()

    def allocate(
        self,
        *,
        fact_id: str,
        revision: int,
        category: RecallUserProfileCategory,
        name: str,
    ) -> tuple[int, UserProfileNumbering]:
        """为一条有效用户画像分配或复用本分支的临时正整数编号。

        Args:
            fact_id: 快照中的正式用户画像标识。
            revision: 锁定的正文版本号。
            category: 所属栏目枚举。
            name: 简短用户画像标题。

        Returns:
            `(分配或复用的正整数编号, 最新编号表)`。
        """
        for existing in self.items:
            if existing.fact_id == fact_id:
                return existing.item_id, self
        next_id = max((item.item_id for item in self.items), default=0) + 1
        created = NumberedUserProfileItem(
            item_id=next_id,
            fact_id=fact_id,
            revision=revision,
            category=category,
            name=name,
        )
        return next_id, UserProfileNumbering(items=(*self.items, created))

    def resolve(self, item_id: int) -> NumberedUserProfileItem | None:
        """按临时编号反查对应的正式用户画像映射项。"""
        for item in self.items:
            if item.item_id == item_id:
                return item
        return None

    def to_list(self) -> list[dict[str, Any]]:
        """序列化为 JSON 列表，供分支进度持久化。"""
        return [item.to_dict() for item in self.items]

    @classmethod
    def from_list(
        cls, payloads: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> UserProfileNumbering:
        """从持久化 JSON 列表还原编号表。"""
        return cls(items=tuple(NumberedUserProfileItem.from_dict(item) for item in payloads))
