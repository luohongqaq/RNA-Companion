"""管理正式角色的登记、配置修改和材料读取。

HTTP 路由与向导通过这里操作正式角色。登记时协调角色包目录与仓储，列表可用注入的最近聊天时间排序。
回复和压缩只接收查询结果。草稿生命周期由向导模块管理，数据库会话由仓储实现管理。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path

from shared.errors import InvalidInputError, InvalidStateError, NotFoundError
from shared.time import BackendTime

from .character_store import CharacterStore
from contracts.character import (
    AssetKind, Character, CharacterConfig, CharacterProfile, CharacterVisuals, DraftPreview, Issue, PromptKind,
)
from .domain.validation import Report
from .resources.layout import AVATAR_FILE, CARD_FILE, MANIFEST_FILE, SYSTEM_PROMPT_FILE, is_asset_path
from .resources.package_files import CharacterPackageFiles
from .resources.manifest import CharacterManifest
from .resources.package import CharacterPackage
from .resources.render import CharacterCardRenderer, SystemPromptRenderer


# 提示词种类到文件名的映射：文件是角色目录的一部分，枚举是对外的稳定名字。
# 种类的枚举 → 包里的文件名；文件名本身只在 layout 里定义。
PROMPT_FILENAMES = {PromptKind.SYSTEM: SYSTEM_PROMPT_FILE}

# 角色列表按"最近聊天"排序用的查询；装配处把对话模块的实现传进来，两个模块不互相 import。
LastChatTimes = Callable[[Sequence[str]], Awaitable[dict[str, datetime]]]


class CharacterService:
    """HTTP 路由调用的角色入口。

    校验规则在 resources/ 里：每件资源一个类，各自校验自己。这里负责开门——
    登记、改配置、读取，以及列表排序。

    Args:
        store: 角色的持久化入口。
        root: 角色包根目录，每个子目录一个角色。
        last_chats: 查角色最近聊天时间的方法；不给时列表按标识排序。
    """

    def __init__(
        self,
        store: CharacterStore,
        root: Path,
        last_chats: LastChatTimes | None = None,
    ) -> None:
        """接入角色仓储、资源根目录和可选的最近聊天时间查询。"""
        self._store = store
        self._root = root
        self._files = CharacterPackageFiles(root)
        self._last_chats = last_chats

    @staticmethod
    def validate_package(directory: Path) -> Report:
        """校验一个角色包目录。

        Args:
            directory: 角色包根目录。

        Returns:
            问题清单；report.ok 表示这个包可以登记。
        """

        return CharacterPackage(directory.resolve()).validate()

    @staticmethod
    def check_package(directory: Path, files: dict[str, str]) -> tuple[Issue, ...]:
        """用正式登记规则检查尚未写盘的角色包。

        Args:
            directory: 包含草稿图片的目录。
            files: 当前编辑内容生成的文本文件。

        Returns:
            按校验顺序排列的问题，归属步骤由向导判断。
        """
        manifest = CharacterManifest.parse(files[MANIFEST_FILE])
        return tuple(CharacterPackage(directory, files).check(manifest))

    @staticmethod
    def preview_package(files: dict[str, str], appellation: str) -> DraftPreview:
        """按正式角色的规则渲染预览。

        Args:
            files: 当前草稿的文本文件。
            appellation: 用户称呼。

        Returns:
            渲染后的角色卡、系统提示词和视觉选项。
        """
        manifest = CharacterManifest.parse(files[MANIFEST_FILE])
        prompt = CharacterCardRenderer.render_user_name(files[SYSTEM_PROMPT_FILE], appellation)
        try:
            card = CharacterCardRenderer().render(files[CARD_FILE], manifest, appellation)
        except ValueError as exc:
            raise InvalidInputError(str(exc)) from exc
        return DraftPreview(
            card=card,
            system_prompt=SystemPromptRenderer().render(prompt, manifest),
            visuals=manifest.to_visuals(),
        )

    async def create_character(self, package: Path) -> Character:
        """把一个已经建好的角色包登记成新角色。

        标识由服务生成，角色名必须唯一。包目录会改名成新标识、挪进角色根目录，
        清单里的 character_id 也跟着改成新标识。向导（05.3）先建好草稿目录再调这里，
        手放的包也走同一道关。

        Args:
            package: 已经建好的角色包目录。

        Returns:
            新建的角色。

        Raises:
            NotFoundError: 角色包目录不存在。
            InvalidInputError: 角色包没有通过校验。
            InvalidStateError: 角色名已存在，或目录挪不进去。
        """

        staging = package.resolve()
        if not await asyncio.to_thread(staging.is_dir):
            raise NotFoundError("角色包目录不存在。")
        character_package = CharacterPackage(staging)
        # 校验要把整个包读一遍，和其他文件操作一样放线程里，不占事件循环。
        report = await asyncio.to_thread(character_package.validate)
        if not report.ok:
            codes = "、".join(sorted({issue.code for issue in report.errors}))
            raise InvalidInputError(f"角色包有问题，不能登记：{codes}")
        manifest = character_package.manifest
        if manifest is None or not manifest.name:
            # 校验通过就意味着有清单和名字，这里只是给类型一个明确的落点。
            raise InvalidInputError("角色包缺少角色名。")
        name = manifest.name.strip()
        if await self._store.find_character_by_name(name) is not None:
            raise InvalidStateError("角色名已存在。")
        character_id = await asyncio.to_thread(self._files.reserve_identifier)
        target = self._root / character_id
        character = Character(
            character_id=character_id,
            name=name,
            user_appellation=(manifest.user_appellation or "").strip(),
            resource_path=character_id,
        )
        try:
            await asyncio.to_thread(self._files.move_package, staging, target, character_id)
            await self._store.create_character(character, BackendTime.now())
        except BaseException:
            # 挪目录或写表失败就把包挪回去：留下一个没有表行的孤儿目录，用户重试会
            # 卡在"角色名已存在"或目录已存在上，上传前的包也回不去了。
            await asyncio.to_thread(self._files.restore_package, target, staging)
            raise
        return character

    async def register_bundled_character(self) -> None:
        """首次启动空库时登记随包提供的默认角色，已有角色库保持原样。"""
        identifier = "char_ae0eda80"
        directory = self._root / identifier
        if not directory.is_dir() or await self._store.list_characters():
            return
        package = CharacterPackage(directory.resolve())
        report = await asyncio.to_thread(package.validate)
        manifest = package.manifest
        if not report.ok or not manifest or manifest.character_id != identifier or not manifest.name:
            raise InvalidInputError("默认角色包校验失败，请检查角色清单与资源。")
        character = Character(
            character_id=identifier, name=manifest.name.strip(),
            user_appellation=(manifest.user_appellation or "").strip(), resource_path=identifier,
        )
        await self._store.create_character(character, BackendTime.now())

    async def list_characters(self) -> list[Character]:
        """列出登记过的角色，按最近聊天排序。

        没聊过天的角色排在后面，同类按标识升序，所以顺序是确定的。

        Returns:
            角色列表。
        """

        characters = await self._store.list_characters()
        if self._last_chats is None or not characters:
            return characters
        times = await self._last_chats([character.character_id for character in characters])

        def sort_key(character: Character) -> tuple[int, float, str]:
            """按最近聊天时间倒序排列，未聊过的角色排在最后，同时间按标识排序。"""
            last = times.get(character.character_id)
            if last is None:
                return (1, 0.0, character.character_id)
            return (0, -last.timestamp(), character.character_id)

        return sorted(characters, key=sort_key)

    async def get_character(self, character_id: str) -> Character:
        """读取一个角色。

        Args:
            character_id: 角色标识。

        Returns:
            角色。

        Raises:
            NotFoundError: 角色没有登记过。
        """

        return await self._store.get_character(character_id)

    async def read_profile(self, character_id: str) -> CharacterProfile:
        """读取一次生成要用的角色材料。

        角色卡和系统提示词在这里一次读完，渲染规则仍由角色模块持有；调用方只拿结果。

        Args:
            character_id: 角色标识。

        Returns:
            名字、称呼、渲染后的角色卡与系统提示词。

        Raises:
            NotFoundError: 角色、角色卡或系统提示词不存在。
            InvalidStateError: 渲染失败，或清单有问题。
        """

        character = await self._store.get_character(character_id)
        directory = self._root / character.resource_path
        card_text = await asyncio.to_thread(self._files.read_text, directory / CARD_FILE, "角色卡")
        manifest = await asyncio.to_thread(self._files.read_manifest, directory)
        try:
            card = CharacterCardRenderer().render(
                card_text, manifest, character.user_appellation,
            )
        except ValueError as exc:
            raise InvalidStateError(str(exc)) from exc
        prompt_text = await asyncio.to_thread(
            self._files.read_text, directory / PROMPT_FILENAMES[PromptKind.SYSTEM], "系统提示词",
        )
        system_prompt = SystemPromptRenderer().render(
            CharacterCardRenderer.render_user_name(prompt_text, character.user_appellation), manifest,
        )
        return CharacterProfile(
            name=character.name,
            user_appellation=character.user_appellation,
            card=card,
            system_prompt=system_prompt,
        )

    async def get_config(self, character_id: str) -> CharacterConfig:
        """读取角色的全部配置：清单、角色卡、系统提示词。

        三份都按文件原样返回，不补默认值：读出来改一处再存回去，文件不会因为
        往返一次就多出一堆没写过的字段。

        Args:
            character_id: 角色标识。

        Returns:
            清单、角色卡和系统提示词。

        Raises:
            NotFoundError: 角色或某个文件不存在。
            InvalidStateError: 文件读不出来或清单不是合法 JSON。
        """

        character = await self._store.get_character(character_id)
        return await asyncio.to_thread(self._files.read_config, self._root / character.resource_path)

    async def save_config(
        self, character_id: str, config: CharacterConfig,
    ) -> CharacterConfig:
        """改角色配置：整体校验通过后写回三份文件。

        改的是"这个角色现在是什么样"，所以校验的是**新状态**而不是旧文件：
        三份新内容用内存覆盖参与校验，图片仍按目录里的真实文件检查。
        任何一项不合格都返回 422，磁盘上什么都不动。

        Args:
            character_id: 角色标识。
            config: 包含清单、角色卡和系统提示词的完整配置。

        Returns:
            写进去的配置。

        Raises:
            NotFoundError: 角色不存在。
            InvalidInputError: 配置格式不对或没有通过校验。
            InvalidStateError: 文件写不进去，或角色名已被别的角色占用。
        """

        character = await self._store.get_character(character_id)
        directory = self._root / character.resource_path
        # 用新配置检查整包资源，确认名称可用后再写入正式文件。
        manifest = await asyncio.to_thread(self._files.validate_config, directory, character_id, config)
        new_name = (manifest.name or character.name).strip()
        taken = await self._store.find_character_by_name(new_name)
        if taken is not None and taken.character_id != character_id:
            # 写文件之前就拦下：否则文件里已经是新名字，库里还是旧名字。
            raise InvalidStateError("角色名已存在。")
        await asyncio.to_thread(self._files.write_config, directory, config)
        await self._store.update_character_identity(
            character_id,
            new_name,
            (manifest.user_appellation or "").strip(),
            BackendTime.now(),
        )
        return config

    async def get_card(self, character_id: str) -> str:
        """读取角色卡原文。

        渲染（替换称呼、重建视觉清单）属于生成链路，见 05.2；这里只给文件里的正文。

        Args:
            character_id: 角色标识。

        Returns:
            角色卡正文。

        Raises:
            NotFoundError: 角色或文件不存在。
            InvalidStateError: 文件读不出来或不是 UTF-8。
        """

        character = await self._store.get_character(character_id)
        path = self._root / character.resource_path / CARD_FILE
        return await asyncio.to_thread(self._files.read_text, path, "角色卡")

    async def get_prompt(self, character_id: str, kind: PromptKind) -> str:
        """读取一份提示词原文。

        Args:
            character_id: 角色标识。
            kind: 提示词种类。

        Returns:
            提示词正文。

        Raises:
            NotFoundError: 角色或文件不存在。
            InvalidStateError: 文件读不出来或不是 UTF-8。
        """

        character = await self._store.get_character(character_id)
        path = self._root / character.resource_path / PROMPT_FILENAMES[kind]
        return await asyncio.to_thread(self._files.read_text, path, "提示词")

    async def get_image(self, character_id: str, kind: AssetKind, file_path: str) -> bytes:
        """读取一张图片的字节。

        只接受清单登记的那种路径形状：background/ 或 expression/ 下的 png，
        且解析后仍在该子目录里——路径来自 URL，不能直接拼。

        Args:
            character_id: 角色标识。
            kind: 背景或立绘。
            file_path: 相对该子目录的路径，例如 default/standing/neutral.png。

        Returns:
            图片字节。

        Raises:
            NotFoundError: 角色、路径或文件不存在。
            InvalidStateError: 文件读不出来。
        """

        asset_kind = kind.value
        character = await self._store.get_character(character_id)
        relative = f"{asset_kind}/{file_path}"
        if not is_asset_path(relative, asset_kind):
            raise NotFoundError("图片不存在。")
        directory = (self._root / character.resource_path).resolve()
        path = (directory / relative).resolve()
        if not path.is_relative_to((directory / asset_kind).resolve()):
            raise NotFoundError("图片不存在。")
        return await asyncio.to_thread(self._files.read_bytes, path, "图片")

    async def get_avatar(self, character_id: str) -> bytes:
        """读取角色自定义头像的 PNG 字节。"""
        character = await self._store.get_character(character_id)
        path = (self._root / character.resource_path / AVATAR_FILE).resolve()
        return await asyncio.to_thread(self._files.read_bytes, path, "头像")

    async def get_avatar_version(self, character_id: str) -> int | None:
        """返回自定义头像的版本时间戳（毫秒），未设置时返回 None。"""
        character = await self._store.get_character(character_id)
        return await asyncio.to_thread(
            self._files.avatar_mtime_ms, self._root / character.resource_path
        )

    async def save_avatar(self, character_id: str, content: bytes) -> int:
        """保存角色自定义头像并返回更新后的版本时间戳（毫秒）。"""
        character = await self._store.get_character(character_id)
        directory = self._root / character.resource_path
        await asyncio.to_thread(self._files.write_avatar, directory, content)
        return await asyncio.to_thread(self._files.avatar_mtime_ms, directory) or 0

    async def delete_avatar(self, character_id: str) -> None:
        """移除角色自定义头像，恢复使用立绘自动裁剪。"""
        character = await self._store.get_character(character_id)
        await asyncio.to_thread(self._files.delete_avatar, self._root / character.resource_path)

    async def get_rendered_card(self, character_id: str) -> str:
        """读取并渲染角色卡。

        称呼替换成语义上的称呼，姿势和表情的允许列表按清单重建；卡片里没带标记时
        只替换称呼。

        Args:
            character_id: 角色标识。

        Returns:
            渲染后的角色卡正文。

        Raises:
            NotFoundError: 角色或角色卡不存在。
            InvalidStateError: 角色卡渲染失败，或清单有问题。
        """

        character = await self._store.get_character(character_id)
        directory = self._root / character.resource_path
        text = await asyncio.to_thread(self._files.read_text, directory / CARD_FILE, "角色卡")
        manifest = await asyncio.to_thread(self._files.read_manifest, directory)
        try:
            return CharacterCardRenderer().render(text, manifest, character.user_appellation)
        except ValueError as exc:
            raise InvalidStateError(str(exc)) from exc

    async def get_visuals(self, character_id: str) -> CharacterVisuals:
        """读取角色能用的视觉选项。

        全部来自清单：背景、服装、至少有一张立绘的姿势、已启用的表情，以及已启用的立绘。

        Args:
            character_id: 角色标识。

        Returns:
            视觉选项与图片相对路径，访问地址由路由生成。

        Raises:
            NotFoundError: 角色不存在。
            InvalidStateError: 清单有问题。
        """

        character = await self._store.get_character(character_id)
        manifest = await asyncio.to_thread(
            self._files.read_manifest, self._root / character.resource_path
        )
        return manifest.to_visuals()

    async def find_character_by_name(self, name: str) -> Character | None:
        """按角色名查一个人。

        向导要在提交前告诉用户"这个名字已经有人用了"。

        Args:
            name: 角色名。

        Returns:
            同名角色；没有时返回 None。
        """

        return await self._store.find_character_by_name(name)

    async def get_rendered_system_prompt(self, character_id: str) -> str:
        """读取系统提示词并追加固定的输出契约。

        Args:
            character_id: 角色标识。

        Returns:
            说明 + 输出契约。

        Raises:
            NotFoundError: 角色或提示词不存在。
            InvalidStateError: 提示词读不出来，或清单有问题。
        """

        character = await self._store.get_character(character_id)
        directory = self._root / character.resource_path
        text = await asyncio.to_thread(
            self._files.read_text, directory / PROMPT_FILENAMES[PromptKind.SYSTEM], "系统提示词"
        )
        manifest = await asyncio.to_thread(self._files.read_manifest, directory)
        return SystemPromptRenderer().render(
            CharacterCardRenderer.render_user_name(text, character.user_appellation), manifest,
        )
