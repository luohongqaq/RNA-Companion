"""验证窗口任务构造器在类定义时就带上具体的链。"""

import pytest

from features.memory.domain.registration import MemoryChain
from features.memory.window_task_builder import DailyTaskBuilder, WindowTaskBuilder


def test_a_builder_without_a_chain_cannot_be_defined():
    with pytest.raises(TypeError):
        class NoChain(WindowTaskBuilder):
            def build_tasks(self, facts):
                return ()


def test_a_builder_chain_must_be_a_memory_chain():
    with pytest.raises(TypeError):
        class StringChain(WindowTaskBuilder):
            chain = "daily"

            def build_tasks(self, facts):
                return ()


def test_a_subclass_inherits_the_chain_of_its_parent():
    class InheritedDaily(DailyTaskBuilder):
        """没有再声明链，沿用父类。"""

    assert InheritedDaily.chain is MemoryChain.DAILY
