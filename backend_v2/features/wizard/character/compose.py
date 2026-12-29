"""把草稿组装成角色包：角色卡、系统提示词和清单。

审核和预览先在内存中构建文本，正式提交时再写入草稿的角色包目录。
图片沿用上传时登记的引用，整包检查和正式登记分别由审核组件与角色服务负责。
"""

import json
from pathlib import Path, PurePosixPath

from contracts.character import CARD_FILE, MANIFEST_FILE, SELECTION_SECTIONS, SYSTEM_PROMPT_FILE
from contracts.wizard import CharacterDraft

from .draft import DEFAULT_SYSTEM_PROMPT
from .draft_store import DraftStore


class DraftComposer:
    """把草稿组装成角色包的三份文本，提交时写进包目录。

    Args:
        store: 草稿存储，用来定位角色包目录。
    """

    def __init__(self, store: DraftStore) -> None:
        """通过草稿存储定位待组装的角色包目录。"""
        self._store = store

    def package_directory(self, draft: CharacterDraft) -> Path:
        """返回草稿对应的角色包目录，不创建它。

        Args:
            draft: 草稿。

        Returns:
            角色包目录。
        """

        return self._store.package_directory(draft)

    def build_files(self, draft: CharacterDraft) -> dict[str, str]:
        """在内存里拼出三份文本文件。

        Args:
            draft: 草稿。

        Returns:
            文件名到正文的映射；键和包校验器的 overrides 用同一组名字。
        """

        return {
            CARD_FILE: self.build_card_text(draft),
            SYSTEM_PROMPT_FILE: draft.system_prompt.strip() or DEFAULT_SYSTEM_PROMPT,
            MANIFEST_FILE: self._serialize(self.build_manifest(draft)),
        }

    def write_package(self, draft: CharacterDraft) -> Path:
        """把三份文本写进角色包目录。

        只有提交时调用：校验和预览用 build_files() 的结果，不写盘。

        Args:
            draft: 草稿。

        Returns:
            角色包目录。
        """

        package = self._store.package_directory(draft)
        package.mkdir(parents=True, exist_ok=True)
        for name, text in self.build_files(draft).items():
            (package / name).write_text(text, encoding="utf-8")
        return package

    @staticmethod
    def build_card_text(draft: CharacterDraft) -> str:
        """把六节和补充设定拼成角色卡。

        空节直接不写标题——校验器就会报"缺这一节"，问题码和用户自己写坏时完全一样。

        Args:
            draft: 草稿。

        Returns:
            角色卡正文。
        """

        lines = [f"# {draft.name.strip() or '未命名角色'}", ""]
        for section in SELECTION_SECTIONS:
            text = (draft.sections.get(section) or "").strip()
            if not text:
                continue
            lines.extend([f"## {section}", "", text, ""])
        extra = draft.extra.strip()
        if extra:
            lines.extend([extra, ""])
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def build_manifest(draft: CharacterDraft) -> dict:
        """按草稿生成清单。

        同名表情共用一个选项，每个姿势与表情组合仍有独立图片。

        Args:
            draft: 草稿。

        Returns:
            清单的 JSON 结构。
        """

        background_ids = [asset.asset_id for asset in draft.backgrounds]
        expression_ids: dict[str, str] = {}
        for asset in draft.expressions:
            expression_ids.setdefault(asset.name.strip(), asset.asset_id)
        # 模型按名称选择姿势，同名姿势在正式清单中共用标识，图片仍由服装区分。
        pose_ids: dict[str, str] = {}
        first_pose: dict[str, str] = {}
        first_expression: dict[str, str] = {}
        for pose_id, name in draft.poses.items():
            pose_ids.setdefault(name.strip(), pose_id)
            first_pose.setdefault(draft.pose_outfits[pose_id], pose_id)
        for asset in draft.expressions:
            first_expression.setdefault(asset.pose_id, expression_ids[asset.name.strip()])

        outfits = {}
        for outfit_id, name in draft.outfits.items():
            pose_id = first_pose[outfit_id]
            outfits[outfit_id] = {
                "name": name.strip(),
                "source_code": outfit_id,
                "default_pose_id": pose_ids[draft.poses[pose_id].strip()],
                "default_expression_id": first_expression.get(pose_id, "none"),
            }
        default_id = next(iter(outfits))
        return {
            "schema_version": 1,
            "character_id": draft.draft_id,
            "name": draft.name,
            "user_appellation": draft.user_appellation,
            "file_base": "character_directory",
            "backgrounds": {
                "default_id": background_ids[0] if background_ids else None,
                "items": [
                    {"id": asset.asset_id, "name": asset.name, "file": asset.file}
                    for asset in draft.backgrounds
                ],
            },
            "expression": {
                "filename_template": "{outfit}/{pose}/{expression}.png",
                "default": {
                    "outfit_id": default_id,
                    "pose_id": outfits[default_id]["default_pose_id"],
                    "expression_id": outfits[default_id]["default_expression_id"],
                },
                "outfits": outfits,
                "poses": {
                    pose_id: {"name": name.strip(), "description": ""}
                    for name, pose_id in pose_ids.items()
                },
                "expressions": {
                    expression_id: {
                        "name": name,
                        "description": "",
                        "source_code": expression_id,
                        "enabled": True,
                    }
                    for name, expression_id in expression_ids.items()
                },
                "fallback_policy": {
                    "description": "同姿势换默认表情",
                    "order": ["same_pose_default_expression"],
                },
                "assets": [
                    {
                        "asset_id": asset.asset_id,
                        "outfit_id": draft.pose_outfits[asset.pose_id],
                        "pose_id": pose_ids[draft.poses[asset.pose_id].strip()],
                        "expression_id": expression_ids[asset.name.strip()],
                        "file": asset.file,
                        "source_filename": PurePosixPath(asset.file).name,
                        "enabled": True,
                    }
                    for asset in draft.expressions
                ],
            },
        }

    @staticmethod
    def _serialize(payload: dict) -> str:
        """序列化清单，保留中文、末尾补一个换行。

        Args:
            payload: 清单结构。

        Returns:
            写进文件的文本。
        """

        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
