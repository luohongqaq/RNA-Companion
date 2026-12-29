"""角色包的形状：文件名、子目录、图片大小与格式。

向导写入、资源校验和正式角色读取共用这些约定，避免同一个相对路径在不同入口被不同地解释。
这里只判断路径和格式约束，图片是否存在、实际字节是否合法由 image.py 检查。
"""

from pathlib import PurePosixPath, PureWindowsPath

from contracts.character import (
    CARD_FILE, MANIFEST_FILE, SYSTEM_PROMPT_FILE,
    ASSET_DIRECTORIES, MAX_IMAGE_BYTES, PNG_SIGNATURE,
)


AVATAR_FILE = "avatar.png"
PROMPT_SECTIONS = {SYSTEM_PROMPT_FILE: "系统提示词"}


def is_asset_path(value: str, subdir: str) -> bool:
    """判断清单里的图片路径是否合法。

    Args:
        value: 清单里写的相对路径。
        subdir: 允许的子目录。

    Returns:
        True 表示路径格式合法；文件是否存在、有没有跑出目录另行检查。
    """

    path = PurePosixPath(value)
    return bool(
        value
        and "\\" not in value
        and not path.is_absolute()
        and not PureWindowsPath(value).drive
        and not any(part in (".", "..") for part in value.split("/"))
        and path.parts
        and path.parts[0] == subdir
        and path.suffix.lower() == ".png"
    )
