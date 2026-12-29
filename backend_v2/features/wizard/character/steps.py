"""向导的步骤定义，以及"问题码属于哪一步"的映射。

向导服务给前端返回步骤和字段，审核组件据此标注问题位置。这里描述表单和问题归属，
字段是否合法由资源校验器判断，草稿恢复时使用的默认值见 draft.py。
"""

from contracts.character import SELECTION_SECTIONS
from contracts.wizard import WizardSchema
from .draft import DEFAULT_SYSTEM_PROMPT

# 问题码到向导步骤的映射：界面上每一条问题都落回它该去的那一步。
_STEP_BY_PREFIX = (
    ("pak.card", "card"),
    ("pak.prompt", "prompt"),
    ("pak.background", "images"),
    ("pak.expression", "images"),
    ("pak.asset", "images"),
    ("pak.name", "basic"),
    ("pak.id", "basic"),
    ("pak.appellation", "basic"),
    ("pak.manifest", "basic"),
)


class CharacterWizardSteps:
    """提供表单步骤及角色包问题对应的步骤标识。"""

    @staticmethod
    def get_schema() -> WizardSchema:
        """返回向导的步骤和字段定义。

        Returns:
            步骤列表；每一步带字段、类型、是否必填和提示。
        """

        return {
            "steps": [
                {
                    "id": "basic",
                    "title": "基本信息",
                    "fields": [
                        {"key": "name", "label": "角色名", "type": "text", "required": True, "max_length": 40},
                        {"key": "user_appellation", "label": "角色怎么称呼你", "type": "text", "required": True, "max_length": 20},
                    ],
                },
                {
                    "id": "card",
                    "title": "性格设定",
                    "fields": [
                        {
                            "key": f"sections.{section}",
                            "label": section,
                            "type": "markdown",
                            "required": True,
                            "hint": "只写这一节的内容；称呼写 {{ user_name }} 就会跟着称呼字段变",
                        }
                        for section in SELECTION_SECTIONS
                    ],
                },
                {
                    "id": "extra",
                    "title": "补充设定",
                    "fields": [
                        {
                            "key": "extra",
                            "label": "语言风格与示例（可选）",
                            "type": "markdown",
                            "required": False,
                            "hint": "原样附在六节后面，可以用 ## 小标题",
                        }
                    ],
                },
                {
                    "id": "prompt",
                    "title": "系统提示词",
                    "fields": [
                        {
                            "key": "system_prompt",
                            "label": "说明",
                            "type": "markdown",
                            "required": True,
                            "default": DEFAULT_SYSTEM_PROMPT,
                            "hint": (
                                "只写说话方式和行为约束。输出字段（response_zh、visual，"
                                "以及可选的姿势和表情名）由服务按清单生成并追加，这里不用写"
                            ),
                        }
                    ],
                },
                {
                    "id": "images",
                    "title": "图片",
                    "fields": [
                        {"key": "backgrounds", "label": "背景（至少一张）", "type": "image", "required": True},
                        {
                            "key": "expressions",
                            "label": "立绘（至少一张）",
                            "type": "image",
                            "required": True,
                            "hint": "每个姿势至少一张立绘，同一姿势下的表情名称不能重复。",
                        },
                    ],
                },
                {"id": "review", "title": "预览与提交", "fields": []},
            ]
        }

    @staticmethod
    def step_of(code: str) -> str:
        """把问题码映射到向导步骤。

        Args:
            code: 问题码。

        Returns:
            步骤标识；认不出来时归到基本信息。
        """

        for prefix, step in _STEP_BY_PREFIX:
            if code.startswith(prefix):
                return step
        return "basic"
