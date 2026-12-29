"""组织日记正文与生成请求的领域规则。

document 负责正文校验和渲染，generation 管理生成材料的编号与引用。
调用方从相应子模块导入类型，模型输入的组装和输出回填分别由 input_processor 和 output_parser 负责。
"""
