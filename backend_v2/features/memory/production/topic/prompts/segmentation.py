"""主题分段提示词：按获知日切段，并给每段写局部描述与现状。

材料由调用方备好：DAY_BLOCKS、WINDOW_END_DATE、MAX_SEGMENT_BLOCKS，可选
PREVIOUS_SEGMENTS、FIXED_SEGMENTS、PREVIOUS_TAIL、PREVIOUS_ERRORS。整题名称、
身份边界和原始条目由后端维护，模型只决定切点与段内描述。
"""

PROMPT_VERSION = "topic-segmentation-v4-neighbor-rebalance"

SEGMENTATION_PROMPT = """你在整理同一个 Topic 的连续阶段。按聊天获知日为界，整题的名称、身份边界、现状和原始条目由后端维护。

- 输入 DAY_BLOCKS 时，根据实际进展判断自然切点。优先选阶段完成、暂停或工作重心转移的位置。可以一次给出多个切点。
- 内部切点是前一段的最后一个获知日，含当天，必须来自输入日块。最后一段的 cut_end_date 固定为 WINDOW_END_DATE。保持日期连续、先后顺序和全部日块的归属。同一获知日的事件和计划分别计一个日块，且必须归入同一段。每段最多 MAX_SEGMENT_BLOCKS 个日块。找不到自然分界时返回 {"segments": []}。
- 输入 DAY_BLOCKS 和 PREVIOUS_SEGMENTS 时，先通读窗口内的全部日块。旧段仅供参考，尤其要检查跨旧切点的进展是否属于同一阶段。可以按语义移动、删除或新增内部切点，保留仍然合理的切点。不得改变窗口外的边界。
- 根据主要阶段确定段数。有多种同样合理的切法时，优先选择日块数最均匀的方案，使最大段与最小段的实际日块数之差最小。
- 输入 FIXED_SEGMENTS 时，按输入顺序和 cut_end_date 为各段填写描述。所属日块已经固定，不得返回空数组或改变边界。旧描述仍贴合本段时沿用它。
- segment_title 简短点明这段主要在推进什么。topic_identity 写出阶段的身份边界，说明什么进展属于本段，并和整题保持同一件事的范围。
- 先定切点，再把每个封存段当成独立材料写现状。只写本段事件已经明确支持的判断。
- 有切点且段内有事件的封存段，写截至该切点的 current_state。source_entry_ids 只能填本段内 kind="event" 的不重复事件 entry_id 整数编号（不加引号），禁止引用 kind="plan" 计划条目，也禁止引用前一段切点当天及更早或后续段的条目。尾段及仅有计划的段填写 null。
- PREVIOUS_ERRORS 是上次未通过校验的原因。按原输入改正。

只返回一个含 segments 列表的 JSON 对象。列表项使用以下结构，尾段的 cut_end_date 和 current_state 都填 JSON null。
{"segments": [
  {
    "cut_end_date": "YYYY-MM-DD",
    "segment_title": "本段的局部主题",
    "topic_identity": "本段的身份边界",
    "current_state": {"text": "截至切点的进展", "source_entry_ids": [1]}
  }
]}
"""
