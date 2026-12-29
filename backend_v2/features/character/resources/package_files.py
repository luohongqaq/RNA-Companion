"""读写正式角色包，处理目录迁移、配置文件与清单。

角色服务在工作线程中调用这里的同步文件操作。登记和角色重名检查仍由服务协调，
目录迁移后若登记失败，服务调用 restore_package 尝试恢复原目录。
"""

import json
import logging
import os
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from contracts.character import CharacterConfig
from shared.errors import InvalidInputError, InvalidStateError, NotFoundError
from ..domain.manifest import CharacterResourceManifest
from ..domain.validation import Report
from .layout import (
    AVATAR_FILE,
    CARD_FILE,
    MANIFEST_FILE,
    MAX_IMAGE_BYTES,
    PNG_SIGNATURE,
    SYSTEM_PROMPT_FILE,
)
from .manifest import CharacterManifest
from .package import CharacterPackage

logger = logging.getLogger("rna_companion.character")


class CharacterPackageFiles:
    """管理角色包文件，不持有数据库会话。"""

    def __init__(self, root: Path) -> None:
        """指定正式角色包的根目录。"""
        self._root = root

    def reserve_identifier(self) -> str:
        """生成一个还没被占用的角色标识。

        Returns:
            形如 char_1a2b3c4d 的标识。
        """

        while True:
            candidate = f"char_{uuid4().hex[:8]}"
            if not (self._root / candidate).exists():
                return candidate

    @staticmethod
    def move_package(package: Path, target: Path, character_id: str) -> None:
        """把角色包挪进角色根目录，并把清单里的标识改成新标识。

        Args:
            package: 已经建好的角色包目录。
            target: 目标目录。
            character_id: 新标识。

        Raises:
            InvalidStateError: 目录挪不进去或清单写不回去。
        """

        temporary = target / ".manifest.json.tmp"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(package, target)
            manifest_path = target / MANIFEST_FILE
            payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            payload["character_id"] = character_id
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, manifest_path)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InvalidStateError("角色包挪不进角色目录。") from exc
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def restore_package(target: Path, package: Path) -> None:
        """把已经挪进角色根目录的包挪回原处。

        挪目录和写表失败时都会调用。包还没挪进去（挪之前就失败了）时原处完好，不用补偿。
        补偿自己再失败也没有更好的办法，记一条日志后让原来的异常照常抛出。

        Args:
            target: 已经挪进去的目录。
            package: 挪之前的目录。
        """

        if not target.is_dir():
            return
        try:
            os.replace(target, package)
        except OSError:
            logger.exception("character.package_restore_failed target=%s", target)

    @staticmethod
    def read_text(path: Path, label: str) -> str:
        """读取 UTF-8 文本，把文件系统的失败翻译成业务异常。

        Args:
            path: 文件路径。
            label: 报错时怎么称呼这个文件。

        Returns:
            文件正文。

        Raises:
            NotFoundError: 文件不存在。
            InvalidStateError: 文件读不出来或不是 UTF-8。
        """

        try:
            return path.read_text(encoding="utf-8-sig")
        except FileNotFoundError as exc:
            raise NotFoundError(f"{label}不存在。") from exc
        except (OSError, UnicodeError) as exc:
            raise InvalidStateError(f"{label}读不出来。") from exc

    @staticmethod
    def read_bytes(path: Path, label: str) -> bytes:
        """读取整个文件，把文件系统的失败翻译成业务异常。

        Args:
            path: 文件路径。
            label: 报错时怎么称呼这个文件。

        Returns:
            文件内容。

        Raises:
            NotFoundError: 文件不存在。
            InvalidStateError: 文件读不出来。
        """

        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise NotFoundError(f"{label}不存在。") from exc
        except OSError as exc:
            raise InvalidStateError(f"{label}读不出来。") from exc

    @staticmethod
    def has_avatar(directory: Path) -> bool:
        """检查角色目录下是否存在自定义头像文件。"""
        return (directory / AVATAR_FILE).is_file()

    @staticmethod
    def avatar_mtime_ms(directory: Path) -> int | None:
        """返回自定义头像文件的修改时间（毫秒），不存在时返回 None。"""
        path = directory / AVATAR_FILE
        try:
            return path.stat().st_mtime_ns // 1_000_000
        except FileNotFoundError:
            return None

    @staticmethod
    def write_avatar(directory: Path, content: bytes) -> None:
        """校验并原子写入角色自定义头像 `avatar.png`。

        Args:
            directory: 角色目录。
            content: 上传的图片字节。

        Raises:
            InvalidInputError: 图片为空、超大小上限或不是 PNG。
            InvalidStateError: 文件写入失败。
        """
        if not content:
            raise InvalidInputError("头像文件不能为空。")
        if len(content) > MAX_IMAGE_BYTES:
            raise InvalidInputError(f"头像图片不能超过 {MAX_IMAGE_BYTES // (1024 * 1024)} MB。")
        if not content.startswith(PNG_SIGNATURE):
            raise InvalidInputError("头像文件必须是 PNG 格式。")

        target = directory / AVATAR_FILE
        temporary = directory / f".{AVATAR_FILE}.tmp"
        try:
            temporary.write_bytes(content)
            os.replace(temporary, target)
        except OSError as exc:
            raise InvalidStateError("头像保存失败。") from exc
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def delete_avatar(directory: Path) -> None:
        """删除角色自定义头像，文件不存在时视作已完成。"""
        try:
            (directory / AVATAR_FILE).unlink(missing_ok=True)
        except OSError as exc:
            raise InvalidStateError("头像删除失败。") from exc

    @staticmethod
    def read_config(directory: Path) -> CharacterConfig:
        """从角色目录读取三份配置文件。

        Args:
            directory: 角色目录。

        Returns:
            清单、角色卡和系统提示词。

        Raises:
            NotFoundError: 某个文件不存在。
            InvalidStateError: 文件读不出来或清单不是合法 JSON。
        """

        manifest_path = directory / MANIFEST_FILE
        try:
            text = manifest_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError as exc:
            raise NotFoundError("角色清单不存在。") from exc
        except (OSError, UnicodeError) as exc:
            raise InvalidStateError("角色清单读不出来。") from exc
        try:
            manifest = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvalidStateError("角色清单不是合法 JSON。") from exc
        return CharacterConfig(
            manifest=manifest,
            card=CharacterPackageFiles.read_text(directory / CARD_FILE, "角色卡"),
            system_prompt=CharacterPackageFiles.read_text(
                directory / SYSTEM_PROMPT_FILE, "系统提示词"
            ),
        )

    @staticmethod
    def write_config(directory: Path, config: CharacterConfig) -> None:
        """把三份文件都先写成临时文件，再逐个替换。

        先全部写临时文件、再统一替换：写到一半失败时，正式文件一个都还没动；
        替换阶段只剩三步 rename，窗口很小。

        Args:
            directory: 角色目录。
            config: 要写入的配置。

        Raises:
            InvalidStateError: 文件写不进去。
        """

        contents = {
            MANIFEST_FILE: json.dumps(config.manifest, ensure_ascii=False, indent=2) + "\n",
            CARD_FILE: config.card,
            SYSTEM_PROMPT_FILE: config.system_prompt,
        }
        staged: dict[str, Path] = {}
        try:
            for name, text in contents.items():
                # 名字带随机后缀：两个进程同时写同一个角色时不会互相覆盖临时文件。
                temporary = directory / f".{name}.{uuid4().hex[:8]}.tmp"
                temporary.write_text(text, encoding="utf-8")
                staged[name] = temporary
            for name, temporary in staged.items():
                os.replace(temporary, directory / name)
        except OSError as exc:
            raise InvalidStateError("角色配置写不进去。") from exc
        finally:
            for temporary in staged.values():
                temporary.unlink(missing_ok=True)

    @staticmethod
    def read_manifest(directory: Path) -> CharacterResourceManifest:
        """读取并校验清单，把失败翻译成业务异常。

        Args:
            directory: 角色目录。

        Returns:
            清单模型。

        Raises:
            NotFoundError: 清单不存在。
            InvalidStateError: 清单有问题。
        """

        resource = CharacterManifest(directory)
        issues = resource.validate()
        errors = [issue for issue in issues if issue.level == "error"]
        if errors:
            codes = "、".join(sorted({issue.code for issue in errors}))
            raise InvalidStateError(f"角色清单有问题：{codes}")
        manifest = resource.data
        if manifest is None:
            raise NotFoundError("角色清单不存在。")
        return manifest

    @staticmethod
    def validate_config(
        directory: Path, character_id: str, config: CharacterConfig,
    ) -> CharacterResourceManifest:
        """用待保存的配置覆盖对应资源进行校验，校验期间不改文件。

        Args:
            directory: 正式角色包目录。
            character_id: 不允许被配置修改的角色标识。
            config: 用户提交的完整配置。

        Returns:
            已校验的清单，供服务核对角色名称和称呼。

        Raises:
            InvalidInputError: 清单格式、标识或角色包资源校验失败。
        """
        try:
            manifest = CharacterManifest.parse(json.dumps(config.manifest, ensure_ascii=False))
        except ValidationError as exc:
            raise InvalidInputError(f"角色清单格式不对：{exc.errors()[0]['msg']}") from exc
        if manifest.character_id != character_id:
            raise InvalidInputError("清单里的 character_id 必须和角色标识一致。")
        overrides = {
            MANIFEST_FILE: json.dumps(config.manifest, ensure_ascii=False),
            CARD_FILE: config.card,
            SYSTEM_PROMPT_FILE: config.system_prompt,
        }
        # 清单上面已经按模型解析过：交给 check()，不再从 overrides 的文本里解析第二遍。
        report = Report(tuple(CharacterPackage(directory, overrides).check(manifest)))
        if not report.ok:
            codes = "、".join(sorted({issue.code for issue in report.errors}))
            raise InvalidInputError(f"角色配置有问题：{codes}")
        return manifest
