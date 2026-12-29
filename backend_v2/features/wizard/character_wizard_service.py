"""串联角色创建向导的草稿编辑、预览和正式提交。

路由传入草稿标识和编辑内容。修改时用同一把锁保护读取、变更与保存，避免并发编辑覆盖图片清单。
提交时先检查并组装角色包，再由 CharacterService 登记。只有登记成功后才清理草稿。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from contracts.character import MAX_IMAGE_BYTES, Character, DraftPreview
from contracts.wizard import CharacterDraft, DraftCheck, DraftIssue, DraftPatch, WizardSchema
from shared.errors import InvalidInputError
from shared.time import BackendTime

from .character.assets import DraftAssets
from .character.compose import DraftComposer
from .character.draft_store import DraftStore
from .character.review import CheckPackage, DraftReview, PreviewPackage
from .character.steps import CharacterWizardSteps


class CharacterWizardService:
    """创建角色的向导服务。

    草稿可以随时保存、随时废弃；提交时把组装好的目录交给 CharacterService.create_character()，
    和手放的包走同一道校验。

    Args:
        find_character: 查询名称占用情况。
        create_character: 提交已组装的角色包。
        check_package: 使用角色模块的资源检查规则。
        preview_package: 渲染角色卡与提示词。
        drafts_root: 草稿根目录，每个草稿一个子目录。
    """

    def __init__(
        self, drafts_root: Path, *,
        find_character: Callable[[str], Awaitable[Character | None]],
        create_character: Callable[[Path], Awaitable[Character]],
        check_package: CheckPackage,
        preview_package: PreviewPackage,
    ) -> None:
        """接入正式角色服务并在草稿根目录下装配向导组件。"""
        self._find_character = find_character
        self._create_character = create_character
        self._store = DraftStore(drafts_root)
        self._assets = DraftAssets(self._store.package_directory)
        self._composer = DraftComposer(self._store)
        self._review = DraftReview(self._composer, check_package, preview_package)
        # 草稿是"读-改-写"：两个请求同时给同一份草稿传图，后写的会覆盖前一份的清单，
        # 前一份的图片文件留在包里却没人认领。整段串行化，代价只是单份草稿的写变慢。
        self._lock = asyncio.Lock()

    @staticmethod
    def get_schema() -> WizardSchema:
        """返回向导的步骤和字段定义。

        Returns:
            步骤列表；每一步带字段、类型、是否必填和提示。
        """

        return CharacterWizardSteps.get_schema()

    async def create_draft(self) -> CharacterDraft:
        """新建一份空草稿。

        Returns:
            新草稿。
        """

        return await asyncio.to_thread(self._store.create_draft)

    async def list_drafts(self) -> list[CharacterDraft]:
        """列出全部草稿，最近改动的在前。

        Returns:
            草稿列表。
        """

        return await asyncio.to_thread(self._store.list_drafts)

    async def get_draft(self, draft_id: str) -> CharacterDraft:
        """读取一份草稿。

        Args:
            draft_id: 草稿标识。

        Returns:
            草稿。

        Raises:
            NotFoundError: 草稿不存在。
        """

        return await asyncio.to_thread(self._store.load_draft, draft_id)

    async def update_draft(self, draft_id: str, patch: DraftPatch) -> CharacterDraft:
        """更新草稿里允许改的字段。

        Args:
            draft_id: 草稿标识。
            patch: 要改的字段；只认 name、user_appellation、sections、extra、system_prompt。

        Returns:
            更新后的草稿。

        Raises:
            NotFoundError: 草稿不存在。
            InvalidInputError: 提交了不允许改的字段。
        """

        allowed = DraftPatch.__optional_keys__
        unknown = set(patch) - allowed
        if unknown:
            raise InvalidInputError(f"这些字段不能改：{'、'.join(sorted(unknown))}")
        async with self._lock:
            draft = await asyncio.to_thread(self._store.load_draft, draft_id)
            patch = patch.copy()
            if patch.keys() & {"poses", "outfits", "pose_outfits"}:
                patch["pose_outfits"] = self._resolve_pose_outfits(draft, patch)
            if "asset_names" in patch:
                draft = self._assets.rename_assets(draft, patch.pop("asset_names"))
            if "sections" in patch:
                # 按节合并：没提交的节保持原样，否则前端只改一节会把其余五节清空。
                patch = {**patch, "sections": {**draft.sections, **patch["sections"]}}
            updated = replace(draft, **patch, updated_at=self._current_time())
            await self._persist(updated)
            return updated

    async def add_asset(
        self, draft_id: str, kind: str, name: str | None, filename: str,
        content: bytes | Callable[[int], Awaitable[bytes]],
        pose_id: str | None = None,
    ) -> CharacterDraft:
        """给草稿加一张背景或立绘。

        Args:
            draft_id: 草稿标识。
            kind: background 或 expression。
            name: 展示名；立绘的名字是模型选表情时用的。
            filename: 原始文件名，用来给没写名字的图取默认名。
            content: 图片字节，或接受最大读取字节数的异步读取方法。
            pose_id: 立绘所属姿势。

        Returns:
            更新后的草稿。

        Raises:
            NotFoundError: 草稿不存在。
            InvalidInputError: 类别不对、不是 PNG 或太大。
        """

        image = await content(MAX_IMAGE_BYTES + 1) if callable(content) else content
        async with self._lock:
            draft = await asyncio.to_thread(self._store.load_draft, draft_id)
            updated = await asyncio.to_thread(
                self._assets.add_asset, draft, kind, name, filename, image, pose_id,
            )
            updated = replace(updated, updated_at=self._current_time())
            await self._persist(updated)
            return updated

    async def remove_asset(self, draft_id: str, asset_id: str) -> CharacterDraft:
        """删掉草稿里的一张图。

        Args:
            draft_id: 草稿标识。
            asset_id: 图片标识。

        Returns:
            更新后的草稿。

        Raises:
            NotFoundError: 草稿或图片不存在。
        """

        async with self._lock:
            draft = await asyncio.to_thread(self._store.load_draft, draft_id)
            updated = await asyncio.to_thread(self._assets.remove_asset, draft, asset_id)
            updated = replace(updated, updated_at=self._current_time())
            await self._persist(updated)
            return updated

    async def read_asset(self, draft_id: str, asset_id: str) -> bytes:
        """读取草稿里的一张图。

        Args:
            draft_id: 草稿标识。
            asset_id: 图片标识。

        Returns:
            图片字节。

        Raises:
            NotFoundError: 草稿或图片不存在。
        """

        draft = await asyncio.to_thread(self._store.load_draft, draft_id)
        return await asyncio.to_thread(self._assets.read_asset, draft, asset_id)

    async def check_draft(self, draft_id: str) -> DraftCheck:
        """校验草稿。

        除了包自身的校验，还补一条"角色名已被占用"——重名是跨记录的事，包校验器看不到。

        Args:
            draft_id: 草稿标识。

        Returns:
            是否通过校验，以及带有步骤标识的问题列表。
        """

        async with self._lock:
            issues = await self._check(draft_id)
        return DraftCheck(issues=tuple(issues))

    async def _check(self, draft_id: str) -> list[DraftIssue]:
        """校验草稿，不加锁：调用方已经持有锁时用它，避免自己等自己。

        Args:
            draft_id: 草稿标识。

        Returns:
            问题列表。
        """
        draft = await asyncio.to_thread(self._store.load_draft, draft_id)
        issues = await asyncio.to_thread(self._review.check_draft, draft)
        name = draft.name.strip()
        if name and await self._find_character(name) is not None:
            issues.insert(0, DraftIssue(
                step="basic",
                code="pak.name.taken",
                level="error",
                target="name",
                message="这个角色名已经有人用了。",
                hint="换一个名字，或者在列表里打开已有角色。",
            ))
        return issues

    async def preview_draft(self, draft_id: str) -> DraftPreview:
        """渲染草稿当前的样子。

        Args:
            draft_id: 草稿标识。

        Returns:
            渲染后的角色卡、追加了输出契约的系统提示词，以及视觉选项。
        """

        async with self._lock:
            draft = await asyncio.to_thread(self._store.load_draft, draft_id)
            preview = await asyncio.to_thread(self._review.preview_draft, draft)
        return preview

    async def commit_draft(self, draft_id: str) -> Character:
        """把草稿提交成正式角色。

        Args:
            draft_id: 草稿标识。

        Returns:
            新建的角色。

        Raises:
            NotFoundError: 草稿不存在。
            InvalidInputError: 还有阻断问题，或角色名已被占用。
        """

        # 校验、组装、登记、删草稿必须在同一段里做完：中途放开锁，别的请求
        # 会把已经交出去的包再改一遍。
        async with self._lock:
            issues = await self._check(draft_id)
            errors = [issue for issue in issues if issue.level == "error"]
            if errors:
                codes = "、".join(sorted({issue.code for issue in errors}))
                raise InvalidInputError(f"角色还没准备好：{codes}")
            draft = await asyncio.to_thread(self._store.load_draft, draft_id)
            package = await asyncio.to_thread(self._composer.write_package, draft)
            character = await self._create_character(package)
            await asyncio.to_thread(self._store.remove_draft, draft.draft_id)
            return character

    async def discard_draft(self, draft_id: str) -> None:
        """废弃一份草稿。

        Args:
            draft_id: 草稿标识。

        Raises:
            NotFoundError: 草稿不存在。
        """

        # 不先读 draft.json：文件写坏时读不出来，草稿就删不掉。
        async with self._lock:
            directory = self._store.draft_directory(draft_id)
            if not await asyncio.to_thread(directory.is_dir):
                raise NotFoundError("草稿不存在。")
            await asyncio.to_thread(self._store.remove_draft, draft_id)

    async def _persist(self, draft: CharacterDraft) -> None:
        """写回 draft.json。

        角色包里的文本不在这里写：校验和预览用内存里拼的内容，提交时才落盘。

        Args:
            draft: 草稿。
        """

        await asyncio.to_thread(self._store.save_draft, draft)

    @staticmethod
    def _resolve_pose_outfits(draft: CharacterDraft, patch: DraftPatch) -> dict[str, str]:
        """核对整组服装与姿势，兼容只提交姿势表的旧客户端。"""
        poses = patch.get("poses", draft.poses)
        outfits = patch.get("outfits", draft.outfits)
        for label, entries in (("姿势", poses), ("服装", outfits)):
            if not entries or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) for key in entries):
                raise InvalidInputError(f"请保留至少一个{label}，标识只能包含字母、数字、下划线和短横线。")

        owners = patch.get("pose_outfits")
        if owners is None:
            default = next(iter(outfits))
            owners = {key: draft.pose_outfits.get(key, default) for key in poses}
        for asset in draft.expressions:
            if owners.get(asset.pose_id) != draft.pose_outfits[asset.pose_id]:
                raise InvalidInputError("请先移除该姿势下的立绘，再删除或更换所属服装。")
        if owners.keys() != poses.keys() or set(owners.values()) != outfits.keys():
            raise InvalidInputError("每个姿势必须归属已有服装，每套服装至少保留一个姿势。")
        return owners

    @staticmethod
    def _current_time() -> str:
        """当前时间。

        Returns:
            ISO 格式的 UTC 时间。
        """

        return BackendTime.now().isoformat()
