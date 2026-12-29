"""处理创建角色时尚未提交的草稿和图片。

向导服务通过这里保存编辑进度、上传图片，并把草稿组装成角色包。预览和检查复用 resources
的规则，提交通过后由 CharacterService 登记正式角色。草稿快照格式见 draft.py。
"""

from .draft import DEFAULT_SYSTEM_PROMPT

__all__ = ["DEFAULT_SYSTEM_PROMPT"]
