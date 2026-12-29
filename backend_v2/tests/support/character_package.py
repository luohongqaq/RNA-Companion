"""测试用的角色包：在临时目录里拼出一个能通过校验的角色目录。"""

import base64
import json
from pathlib import Path


# 1x1 透明 PNG；校验只看文件头，图片内容不重要。
ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

CARD_TEXT = """## 身份

你是测试角色，称呼 {{ user_name }}。

## 核心品格

你说话简短。

## 关系立场

你与{{ user_name }}刚认识。

## 人格使用边界

你不评论事主的选择。

## 注意力与认知

不知道的事你说不知道。

## 日常陪伴基调

你可以只接一句话。
"""

SYSTEM_PROMPT = "你是测试角色。\n"
BACKGROUND_FILE = "background/bedroom.png"
EXPRESSION_FILE = "expression/default/standing/neutral.png"


def default_manifest(character_id: str = "char_00000001") -> dict:
    """返回一份通过校验的最小清单。

    Args:
        character_id: 角色标识，也是目录名。

    Returns:
        可以直接 json.dumps 的清单字典。
    """
    return {
        "schema_version": 1,
        "character_id": character_id,
        "name": "测试角色",
        "user_appellation": "你",
        "file_base": "character_directory",
        "backgrounds": {
            "default_id": "bedroom",
            "items": [{"id": "bedroom", "name": "卧室", "file": BACKGROUND_FILE}],
        },
        "expression": {
            "filename_template": "{outfit}/{pose}/{expression}.png",
            "default": {"outfit_id": "default", "pose_id": "standing", "expression_id": "neutral"},
            "outfits": {
                "default": {
                    "name": "默认",
                    "source_code": "default",
                    "default_pose_id": "standing",
                    "default_expression_id": "neutral",
                }
            },
            "poses": {"standing": {"name": "正面自然站姿", "description": "身体正对画面"}},
            "expressions": {
                "neutral": {"name": "平静", "description": "", "source_code": "neutral", "enabled": True}
            },
            "fallback_policy": {"description": "同姿势换表情", "order": ["same_pose_default_expression"]},
            "assets": [
                {
                    "asset_id": "default_standing_neutral",
                    "outfit_id": "default",
                    "pose_id": "standing",
                    "expression_id": "neutral",
                    "file": EXPRESSION_FILE,
                    "source_filename": "neutral.png",
                    "enabled": True,
                }
            ],
        },
    }


def build_package(
    root: Path,
    character_id: str = "char_00000001",
    *,
    manifest: dict | str | None = None,
    card: str | None = None,
    skip: tuple[str, ...] = (),
) -> Path:
    """在 root 下写一个角色包，返回包目录。

    Args:
        root: 临时根目录。
        character_id: 角色标识，也是目录名。
        manifest: 清单字典或原始 JSON 文本；None 用默认清单。
        card: 角色卡正文；None 用默认正文。
        skip: 要省略的文件（相对角色目录的 posix 路径），用来构造缺件场景。

    Returns:
        角色包目录。
    """
    if manifest is None:
        manifest_text = json.dumps(default_manifest(character_id), ensure_ascii=False)
    elif isinstance(manifest, str):
        manifest_text = manifest
    else:
        manifest_text = json.dumps(manifest, ensure_ascii=False)

    files: dict[str, str | bytes] = {
        "角色卡.md": CARD_TEXT if card is None else card,
        "系统提示词.md": SYSTEM_PROMPT,
        "manifest.json": manifest_text,
        BACKGROUND_FILE: ONE_PIXEL_PNG,
        EXPRESSION_FILE: ONE_PIXEL_PNG,
    }
    directory = root / character_id
    for name, content in files.items():
        if name in skip:
            continue
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return directory
