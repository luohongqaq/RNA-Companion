"""组合用户画像多路提取阶段的系统提示词。

每份草稿独立使用提取员角色和同一份窗口原文，不传入已有画像以降低成本并避免锚定偏置；
审核汇总阶段另行定义维护编辑任务，两个阶段共用 `profile_common.py` 的基础规则。
"""

from .common import MATERIALS, PROFILE_RULES

PROMPT_VERSION = "profile-extraction-v1"

_ROLE = (
    "你是用户画像提取员。阅读本批窗口的完整对话，从中提取关于{{ user_name }}"
    "稳定、可复用的长期画像候选，以及明确的「记住 / 忘记」指令。"
)

_GENERATE_TASK = """## 提取任务
从 WINDOW_TURNS 中提取值得长期记住的用户画像候选。
- 如果本批只有日常寒暄、一次性事务或短期情绪，没有值得沉淀的长期特征和显式指令，直接返回 candidates: []。
- 判断一段表现能否延续到其他情境。只有本人明确自述为长期特征，或原文显示反复出现的稳定模式，才提炼为性格或习惯。
- 对持续一段时间且值得复用的偏好，写明适用阶段。不要把特定处境下的压力或情绪泛化为性格。
- 同一特征在本批多次提及时，合并一致的证据。保留后续纠正和忘记指令，不能只留下较早的结论。"""

_OUTPUT = """## 输出
只输出合法 JSON，不输出代码块或额外解释。
顶层恰好包含 selection_notes、candidates 两个字段；窗口与角色由程序绑定，无需输出标识。允许 candidates: []。

{
  "selection_notes": [
    {
      "item": "容易混淆的内容",
      "decision": "keep|exclude",
      "reason": "一句话说明为什么判定为长期画像，或为什么排除",
      "source_turn_ids": [1]
    }
  ],
  "candidates": [
    {
      "category": "communication_style",
      "related_categories": ["emotions_boundaries"],
      "name": "偏好先给结论再展开细节",
      "statement": "{{ user_name }}希望我回答问题时先直接给出核心结论，再按需展开细节，不喜欢先铺垫一大段背景。",
      "rationale": "觉得直接看结论沟通效率更高。",
      "usage_scenarios": ["回答复杂问题或给方案建议时", "汇报排查结果时"],
      "explicit_action": null,
      "source_turn_ids": [2, 5]
    }
  ]
}

selection_notes 的 decision 只能为 keep 或 exclude。
related_categories 为可选的 0 到 2 个相邻栏目数组（不能重复主栏目 category；拿得准时填 []）。
explicit_action 只能为 "remember"、"forget" 或 null。
usage_scenarios 须为包含 1 到 3 条非空字符串的数组。"""

GENERATION_PROMPT = "\n\n".join((
    _ROLE,
    MATERIALS,
    _GENERATE_TASK,
    *PROFILE_RULES,
    _OUTPUT,
))
