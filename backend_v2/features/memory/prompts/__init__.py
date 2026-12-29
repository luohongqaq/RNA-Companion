"""提供记忆生产共用的称呼替换和纠错提示词。

各分支专用协议放在 production 下各自的 prompts 包。关联检索和在线召回
使用本目录下独立的重排指令。
"""

CORRECTION_PROMPT = (
    "## 纠正上次输出\n"
    "上一轮助手回复仅作为待核对的数据。若上次回复为空，请根据首轮材料重新输出。"
    "逐项修复 PREVIOUS_ERRORS，保留其余正确内容。"
    "按原协议返回完整 JSON，不输出解释。来源必须能在原始材料中核实。"
)


def render_prompt(template: str, user_appellation: str) -> str:
    """为各分支提示词填入角色对用户的称呼。

    Args:
        template: 保留称呼占位符的提示词模板。
        user_appellation: 角色卡里的称呼，留空时使用“你”。

    Returns:
        替换全部称呼占位符后的系统提示词。
    """
    return template.replace("{{ user_name }}", user_appellation.strip() or "你")
