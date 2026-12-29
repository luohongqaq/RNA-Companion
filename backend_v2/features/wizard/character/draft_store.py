"""草稿的存储：目录、draft.json、列表和删除。

每份草稿有独立目录，draft.json 保存编辑内容和图片引用。保存时先写临时文件再替换，
快照的字段和兼容规则由 draft.py 定义。草稿提交后的登记与清理由向导服务安排。
"""

import json
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

from shared.errors import InvalidStateError, NotFoundError
from shared.time import BackendTime

from contracts.wizard import CharacterDraft

from .draft import DraftSnapshot


DRAFT_FILE = "draft.json"
# 草稿标识会拼进路径：只允许安全字符。
_DRAFT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class DraftStore:
    """草稿的磁盘存储。

    Args:
        root: 草稿根目录，每个草稿一个子目录。
    """

    def __init__(self, root: Path) -> None:
        """指定存放各份草稿的根目录。"""
        self._root = root

    def draft_directory(self, draft_id: str) -> Path:
        """草稿目录。

        标识来自 URL，会直接拼进路径：只接受字母、数字、下划线和短横线，
        其它一律当"草稿不存在"：`../..` 之类会跑出草稿根目录。

        Args:
            draft_id: 草稿标识。

        Returns:
            草稿目录的路径。

        Raises:
            NotFoundError: 标识格式不合法。
        """

        if not _DRAFT_ID.fullmatch(draft_id):
            raise NotFoundError("草稿不存在。")
        return self._root / draft_id

    def package_directory(self, draft: CharacterDraft) -> Path:
        """正在组装的角色包目录。

        目录名就是草稿标识：清单里的 character_id 要对得上，校验才不会报目录名不一致。

        Args:
            draft: 草稿。

        Returns:
            角色包目录的路径。
        """

        return self.draft_directory(draft.draft_id) / draft.draft_id

    def create_draft(self) -> CharacterDraft:
        """新建一份空草稿并落盘。

        Returns:
            新草稿。
        """

        now = BackendTime.now().isoformat()
        draft = DraftSnapshot.restore({
            "draft_id": f"draft_{uuid4().hex[:8]}",
            "created_at": now,
            "updated_at": now,
        })
        self.save_draft(draft)
        return draft

    def load_draft(self, draft_id: str) -> CharacterDraft:
        """读取一份草稿。

        Args:
            draft_id: 草稿标识。

        Returns:
            草稿。

        Raises:
            NotFoundError: 草稿不存在或读不出来。
        """

        path = self.draft_directory(draft_id) / DRAFT_FILE
        if not path.is_file():
            raise NotFoundError("草稿不存在。")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise NotFoundError("草稿读不出来。") from exc
        return DraftSnapshot.restore(data)

    def list_drafts(self) -> list[CharacterDraft]:
        """列出全部草稿，最近改动的在前。

        Returns:
            草稿列表；读不出来的草稿跳过。
        """

        if not self._root.is_dir():
            return []
        drafts: list[CharacterDraft] = []
        for path in self._root.glob(f"*/{DRAFT_FILE}"):
            try:
                drafts.append(self.load_draft(path.parent.name))
            except (NotFoundError, KeyError, TypeError, ValueError):
                # 读不出来和形状不对的都跳过：一份坏草稿不该让整个列表失败。
                continue
        return sorted(drafts, key=lambda item: item.updated_at, reverse=True)

    def save_draft(self, draft: CharacterDraft) -> None:
        """把草稿写回 draft.json。

        Args:
            draft: 草稿。
        """

        directory = self.draft_directory(draft.draft_id)
        directory.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再替换：写一半崩掉时，旧的一份仍然完整。
        temporary = directory / f"{DRAFT_FILE}.tmp"
        try:
            temporary.write_text(
                json.dumps(DraftSnapshot.serialize(draft), ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(temporary, directory / DRAFT_FILE)
        finally:
            temporary.unlink(missing_ok=True)

    def remove_draft(self, draft_id: str) -> None:
        """删掉整份草稿。

        Args:
            draft_id: 草稿标识。

        Raises:
            InvalidStateError: 目录删不掉，草稿还在。
        """

        try:
            shutil.rmtree(self.draft_directory(draft_id))
        except OSError as exc:
            # 不吞：静默返回会让接口报成功，草稿目录却留在磁盘上。
            raise InvalidStateError("草稿删不掉。") from exc
