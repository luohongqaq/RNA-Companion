"""验证模型调用与 token 用量的 SQLite 持久化汇总。"""

from infrastructure.llm.usage_store import SQLiteModelUsageStore
from shared.llm import LlmUsage


def test_usage_store_accumulates_and_persists_across_instances(tmp_path):
    db_path = tmp_path / "logs.sqlite3"
    store = SQLiteModelUsageStore(db_path)

    store.record(
        "deepseek-chat",
        1.2,
        "ok",
        LlmUsage(input_tokens=100, output_tokens=40, cache_hit_tokens=20, total_tokens=140),
        character_id="char_a",
    )
    store.record(
        "deepseek-chat",
        0.8,
        "ok",
        LlmUsage(input_tokens=50, output_tokens=30),
        character_id="char_b",
    )
    store.record("deepseek-chat", 2.0, "timeout", None, character_id="char_a")
    store.record(
        "glm-5.3-flashx",
        1.0,
        "failed",
        LlmUsage(input_tokens=10, output_tokens=0, total_tokens=10),
    )

    reopened = SQLiteModelUsageStore(db_path)
    summary = reopened.summarize()

    assert [row["model"] for row in summary] == ["deepseek-chat", "glm-5.3-flashx"]
    deepseek = summary[0]
    assert deepseek == {
        "model": "deepseek-chat",
        "count": 3,
        "average": 1.33,
        "failed": 1,
        "timeouts": 1,
        "input_tokens": 150,
        "output_tokens": 70,
        "cache_hit_tokens": 20,
        "total_tokens": 220,
    }
    char_a = reopened.summarize(character_id="char_a")
    assert char_a == [
        {
            "model": "deepseek-chat",
            "count": 2,
            "average": 1.6,
            "failed": 1,
            "timeouts": 1,
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_hit_tokens": 20,
            "total_tokens": 140,
        }
    ]
    glm = summary[1]
    assert glm == {
        "model": "glm-5.3-flashx",
        "count": 1,
        "average": 1.0,
        "failed": 1,
        "timeouts": 0,
        "input_tokens": 10,
        "output_tokens": 0,
        "cache_hit_tokens": 0,
        "total_tokens": 10,
    }
