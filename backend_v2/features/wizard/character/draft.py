"""维护向导草稿的存档格式和缺省内容。

草稿仓储在读盘和创建时补齐旧数据缺少的章节及系统提示词。写盘只保存明确列出的字段，
避免公开契约或 HTTP 响应增加字段时改变旧存档格式。文件替换由 draft_store.py 负责。
"""

from contracts.character import SELECTION_SECTIONS
from contracts.wizard import CharacterDraft, DraftAsset


DEFAULT_SYSTEM_PROMPT = (
    "你是角色卡中的角色。根据角色卡、最近的对话和你的记忆，自然地说出你此刻会说的话。\n"
    "不要解释设定，不要自我介绍，也不要把自己说成通用的 AI 助手。"
)


class DraftSnapshot:
    """维护草稿快照的兼容读取和字段选择规则。"""

    @staticmethod
    def asset_snapshot(asset: DraftAsset) -> dict[str, str]:
        """选取草稿中需要持久化的图片引用字段。"""
        data = {"asset_id": asset.asset_id, "name": asset.name, "file": asset.file}
        if asset.pose_id is not None:
            data["pose_id"] = asset.pose_id
        return data

    @staticmethod
    def restore(data: dict) -> CharacterDraft:
        """从草稿存档还原数据，为旧存档补齐缺省字段。"""
        return CharacterDraft(
            draft_id=data["draft_id"],
            name=data.get("name", ""),
            user_appellation=data.get("user_appellation", ""),
            sections={**dict.fromkeys(SELECTION_SECTIONS, ""), **data.get("sections", {})},
            extra=data.get("extra", ""),
            system_prompt=data.get("system_prompt", DEFAULT_SYSTEM_PROMPT),
            backgrounds=tuple(DraftAsset(**item) for item in data.get("backgrounds", [])),
            poses=data.get("poses", {"standing": "正面自然站姿"}),
            outfits=data.get("outfits", {"default": "默认"}),
            pose_outfits=data.get("pose_outfits", dict.fromkeys(data.get("poses", ["standing"]), "default")),
            expressions=tuple(
                DraftAsset(**{"pose_id": "standing", **item}) for item in data.get("expressions", [])
            ),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
        )

    @staticmethod
    def serialize(draft: CharacterDraft) -> dict:
        """返回写入草稿存档的字段。"""
        return {
            "draft_id": draft.draft_id,
            "name": draft.name,
            "user_appellation": draft.user_appellation,
            "sections": draft.sections,
            "extra": draft.extra,
            "poses": draft.poses,
            "outfits": draft.outfits,
            "pose_outfits": draft.pose_outfits,
            "system_prompt": draft.system_prompt,
            "backgrounds": [DraftSnapshot.asset_snapshot(item) for item in draft.backgrounds],
            "expressions": [DraftSnapshot.asset_snapshot(item) for item in draft.expressions],
            "created_at": draft.created_at,
            "updated_at": draft.updated_at,
        }
