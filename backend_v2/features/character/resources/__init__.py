"""读取、校验和渲染角色包中的文件。

角色包由清单、角色卡、系统提示词和图片组成。CharacterPackage 检查这些文件能否配合使用，
既可读取正式目录，也可用向导提供的待保存文本进行预检。这里不保存草稿或登记角色。
"""

from .package import CharacterPackage

__all__ = ["CharacterPackage"]
