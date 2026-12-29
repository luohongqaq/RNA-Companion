"""定义回复前执行在线记忆召回的回调契约类型。

回复任务执行器在租约保护下调用该回调触发单回合记忆召回，召回结果落库后由
回复组装阶段按 `(conversation_id, turn_id, input_version)` 回取。
具体实现由应用容器直接注入 `RecallService.run`，保持对话与召回模块零相互导入。
"""

from collections.abc import Awaitable, Callable

from contracts.recall import RecallRequest

RunRecall = Callable[[RecallRequest], Awaitable[object]]
