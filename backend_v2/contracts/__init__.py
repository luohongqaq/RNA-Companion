"""按业务归属组织应用与功能模块共用的数据契约。

新增类型时，先看哪个业务模块负责定义字段含义和维护兼容性。即使多个模块
都要读取它，也只在提供方定义一次。例如压缩模块读取的窗口原文归对话模块。

各业务入口的范围

- conversation/ 管理对话、窗口、消息、事件、封存及上下文查询。各主题的
  类型清单和选用示例见 conversation/__init__.py。
- character/ 管理正式角色的登记、配置、渲染资料、资源选项和创建向导。原始配置与生成材料
  的区别及各文件的类型清单见 character/__init__.py。
- context_compaction.py 定义 CompactionState，区分摘要冻结边界和发布进度。
- memory.py 定义记忆生成的来源错误 MemorySourceChanged：固定前情对不上时用它，
  不退回最新摘要；正式记忆读模型在 08.6 补入。
- reply.py 定义生成请求 ReplyRequest 与候选回复 ReplyDraft。回复采用后形成的消息归对话模块。
- settings.py 定义模型用途 ModelPurpose、更新命令 ModelSettingsUpdate、未提交标记 UNSET
  和只读结果 SettingsView。含密钥的保存值与文件映射留在设置模块。

已有类型能表达相同含义时直接复用。新业务首次需要公开数据时，先建同名文件。
当同一业务出现多个可以独立维护的主题时，再改为同名子包，按主题分文件。
只有模块内部使用的业务类型留在对应 feature，HTTP 请求与响应放在 app/schemas。

调用方统一从 contracts.<业务> 导入。根包不加载业务实现，也不汇总导出各业务
的名字。新增业务入口时更新本说明，并在对应入口的 __all__ 中列出公开类型。
"""
