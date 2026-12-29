"""草稿里的图片：加、删、读。

向导服务在编辑草稿时调用这里。图片字节保存在待组装的角色包目录，草稿对象只记录图片标识和路径。
变更后的草稿由向导服务交给 DraftStore 保存。
"""

from dataclasses import replace
from pathlib import Path, PurePosixPath
from uuid import uuid4

from shared.errors import InvalidInputError, NotFoundError

from contracts.character import ASSET_DIRECTORIES, MAX_IMAGE_BYTES, PNG_SIGNATURE, AssetKind
from contracts.wizard import CharacterDraft, DraftAsset


class DraftAssets:
    """草稿的图片文件。

    Args:
        package_for: 从草稿取角色包目录的办法。
    """

    def __init__(self, package_for) -> None:
        """接入按草稿定位角色包目录的方法。"""
        self._package_for = package_for

    def add_asset(
        self,
        draft: CharacterDraft,
        kind: str,
        name: str | None,
        filename: str,
        content: bytes,
        pose_id: str | None = None,
    ) -> CharacterDraft:
        """加一张背景或立绘。

        Args:
            draft: 草稿。
            kind: background 或 expression。
            name: 展示名；立绘的名字是模型选表情时用的。
            filename: 原始文件名，用来给没写名字的图取默认名。
            content: 文件内容。
            pose_id: 立绘所属姿势，旧调用方默认选第一个姿势。

        Returns:
            更新后的草稿（还没落盘）。

        Raises:
            InvalidInputError: 类别不对、不是 PNG 或太大。
        """

        if kind not in ASSET_DIRECTORIES:
            raise InvalidInputError("只接受 background 或 expression。")
        if not content.startswith(PNG_SIGNATURE):
            raise InvalidInputError("图片必须是 PNG。")
        if len(content) > MAX_IMAGE_BYTES:
            raise InvalidInputError("图片太大了。")
        is_background = kind == AssetKind.BACKGROUND
        if is_background and pose_id is not None:
            raise InvalidInputError("背景由所有姿势共用。")
        if not is_background:
            if pose_id is None:
                pose_id = next(iter(draft.poses), None)
            if pose_id not in draft.poses:
                raise InvalidInputError("请先保存立绘所属的姿势。")
        asset_id = f"{'bg' if is_background else 'ex'}_{uuid4().hex[:8]}"
        stem = PurePosixPath(filename).stem.strip()
        index = len(draft.backgrounds if is_background else draft.expressions) + 1
        asset = DraftAsset(
            asset_id=asset_id,
            name=(name or "").strip() or stem or f"{'背景' if is_background else '表情'}{index}",
            file=f"{kind}/{asset_id}.png",
            pose_id=pose_id,
        )
        path = self._package_for(draft) / asset.file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return replace(
            draft,
            backgrounds=draft.backgrounds + (asset,) if is_background else draft.backgrounds,
            expressions=draft.expressions if is_background else draft.expressions + (asset,),
        )

    @staticmethod
    def rename_assets(draft: CharacterDraft, names: dict[str, str]) -> CharacterDraft:
        """只修改展示名，不接受客户端传入的文件路径。"""
        assets = draft.backgrounds + draft.expressions
        if set(names) - {item.asset_id for item in assets}:
            raise InvalidInputError("图片已被移除，请重新加载草稿。")
        renamed = {
            item.asset_id: replace(item, name=names.get(item.asset_id, item.name).strip())
            for item in assets
        }
        return replace(
            draft,
            backgrounds=tuple(renamed[item.asset_id] for item in draft.backgrounds),
            expressions=tuple(renamed[item.asset_id] for item in draft.expressions),
        )

    def remove_asset(self, draft: CharacterDraft, asset_id: str) -> CharacterDraft:
        """删掉一张图。

        Args:
            draft: 草稿。
            asset_id: 图片标识。

        Returns:
            更新后的草稿（还没落盘）。

        Raises:
            NotFoundError: 图片不存在。
        """

        backgrounds = tuple(asset for asset in draft.backgrounds if asset.asset_id != asset_id)
        expressions = tuple(asset for asset in draft.expressions if asset.asset_id != asset_id)
        if len(backgrounds) == len(draft.backgrounds) and len(expressions) == len(draft.expressions):
            raise NotFoundError("图片不存在。")
        for asset in draft.backgrounds + draft.expressions:
            if asset.asset_id == asset_id:
                (self._package_for(draft) / asset.file).unlink(missing_ok=True)
        return replace(draft, backgrounds=backgrounds, expressions=expressions)

    def read_asset(self, draft: CharacterDraft, asset_id: str) -> bytes:
        """读取一张图。

        Args:
            draft: 草稿。
            asset_id: 图片标识。

        Returns:
            图片字节。

        Raises:
            NotFoundError: 图片不存在。
        """

        for asset in draft.backgrounds + draft.expressions:
            if asset.asset_id != asset_id:
                continue
            try:
                return (self._package_for(draft) / asset.file).read_bytes()
            except OSError as exc:
                raise NotFoundError("图片不存在。") from exc
        raise NotFoundError("图片不存在。")
