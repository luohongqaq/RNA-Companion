"""用临时配置和真实派发器检查设置保存、切换与旧任务保护。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.config import RuntimeSettings
from app.container import build_container
from app.main import create_app
from app.schemas.preferences import ProviderSettingsRequest
from contracts.settings import ModelBinding, ProviderSettings, UserSettingsSnapshot
from features.settings import build_settings_service
from shared.errors import InvalidInputError


async def test_vector_draft_probe_and_runtime_switch(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("OTHER=keep\n", encoding="utf-8")
    monkeypatch.setattr("app.config.ENV_FILE", env)
    monkeypatch.setattr("app.container.ENV_FILE", env)
    for key in ("RNA_REPLY_API_KEY", "RNA_V2_REPLY_STUB", "RNA_REVIEW_API_KEY", "QWEN_API_KEY",
                "RNA_V2_MEMORY_ENABLED", "QWEN_RERANK_MODEL", "RNA_V2_MEMORY_EMBEDDING_DIMENSION"):
        monkeypatch.delenv(key, raising=False)
    container = build_container(RuntimeSettings(_env_file=None, data_root=tmp_path))
    await container.start()
    app = create_app()
    app.state.container = container
    url = "/api/v1/preferences"
    requests = []
    send = AsyncClient.send

    async def intercept(self, request, **kwargs):
        if request.url.host == "test":
            return await send(self, request, **kwargs)
        assert request.url.host == "vector.example"
        assert request.headers["authorization"] == "Bearer vector-secret"
        requests.append(request.url.path)
        payload = json.loads(request.content)
        if request.url.path.endswith("/reranks"):
            assert len(payload["documents"]) == 2
            return Response(200, json={"results": [{"index": 0, "relevance_score": 0.98}]})
        size = 1024 if len(requests) == 1 else 16
        return Response(200, json={"data": [{"index": 0, "embedding": [0.0] * size}]})

    monkeypatch.setattr(AsyncClient, "send", intercept)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            initial = (await client.get(url)).json()
            assert not initial["chat_enabled"] and not initial["vector"]["configured"]
            draft = {"base_url": "https://vector.example/compatible-mode/v1", "api_key": "vector-secret"}
            probe = {"version": initial["version"], "vector": draft}
            for kind in ("embedding", "rerank"):
                result = await client.post(url + "/vector/test/" + kind, json=probe)
                assert result.status_code == 200 and result.json()["seconds"] >= 0
            assert requests == ["/compatible-mode/v1/embeddings", "/compatible-api/v1/reranks"]
            invalid = await client.post(url + "/vector/test/embedding", json=probe)
            assert invalid.status_code == 422 and "vector-secret" not in invalid.text
            assert "1024" in invalid.json()["detail"]
            changed = {**probe, "vector": {**draft, "dimension": 128}}
            assert (await client.post(url + "/vector/test/embedding", json=changed)).status_code == 422
            assert env.read_text() == "OTHER=keep\n"
            provider = {"name": "模拟", "base_url": "https://chat.example", "api_key": "chat-secret"}
            binding = {"provider_id": "p", "model": "demo"}
            body = {"providers": {"p": provider}, "assignments": {"reply": binding, "review": binding},
                    "values": {}, "version": initial["version"]}

            async def save():
                result = await client.put(url, json=body)
                assert result.status_code == 200, result.text
                await asyncio.wait_for(container.applying, 15)
                assert not container.apply_error
                current = await client.get(url)
                assert "vector-secret" not in current.text
                body["version"] = current.json()["version"]
                return current.json()

            configured = await save()
            assert configured["chat_enabled"] and not container.memory_runtime.semantic_search
            body["vector"] = draft
            enabled = await save()
            assert enabled["vector"]["configured"] and enabled["capabilities"]["vector"] == "已启用"
            assert container.memory_runtime.semantic_search
            assert container.options.configs["memory"].embedding_api_key.get_secret_value() == "vector-secret"
            assert (await client.post(url + "/vector/test/embedding", json=probe)).status_code == 409
            body["vector"] = {"base_url": "https://other.example"}
            assert (await client.put(url, json=body)).status_code == 422
            attempt = {"version": body["version"], "vector": body["vector"]}
            assert (await client.post(url + "/vector/test/rerank", json=attempt)).status_code == 422
            body.pop("vector")
            assert (await save())["vector"]["overridden"]
            previous_runtime = container.memory_runtime
            body["vector"] = dict(draft, api_key="new-vector-secret")
            await save()
            assert container.memory_runtime is not previous_runtime
            body["vector"] = None
            assert not (await save())["vector"]["configured"]
            assert not container.memory_runtime.semantic_search
    finally:
        await container.stop()


def test_provider_settings_key_inheritance():
    old = ProviderSettings("聊天", "https://a.example", "old-key")
    data = {"name": old.name, "base_url": old.base_url}
    assert ProviderSettingsRequest(**data).to_settings(old) == old
    data["base_url"] = "https://b.example"
    with pytest.raises(InvalidInputError, match="切换服务地址"):
        ProviderSettingsRequest(**data).to_settings(old)
    assert ProviderSettingsRequest(**data, api_key=None).to_settings(old).api_key is None
    assert ProviderSettingsRequest(**data, api_key="new-key").to_settings(old).api_key == "new-key"


async def test_chat_only_preserves_summary_and_shared_gateway(tmp_path, monkeypatch):

    env = tmp_path / ".env"
    env.write_text("RNA_V2_RECALL_SUMMARY_REASONING_EFFORT=low\n", encoding="utf-8")
    monkeypatch.setattr("app.config.ENV_FILE", env)
    monkeypatch.setattr("app.container.ENV_FILE", env)
    container = build_container(RuntimeSettings(_env_file=None, data_root=tmp_path, characters_dir=tmp_path))
    await container.start()
    try:
        shared = ProviderSettings("默认", "https://example.org/v1", "shared-test")
        sf = ProviderSettings("硅基流动", "https://api.siliconflow.com/v1", "chat-test")
        gemma_model = "google/gemma-4-26B-A4B-it"
        providers = {"base": shared, "sf": sf}
        base_binding = ModelBinding("base", "original")
        gemma_binding = ModelBinding("sf", gemma_model)
        original = container.prepare_options(UserSettingsSnapshot("", providers, {"reply": base_binding}, {}))
        assignments = {"reply": base_binding, "chat_only": gemma_binding}
        options = container.prepare_options(UserSettingsSnapshot("", providers, assignments, {}))
        assert options.settings.reply_base_url == shared.base_url
        assert options.settings.reply_api_key.get_secret_value() == shared.api_key
        assert options.configs == original.configs
        assert options.model_names()["summary"] == "original"
        assert options.configs["recall"].summary_reasoning_effort == "low"
        assert options.chat_config.model == gemma_model
        assert options.chat_config.temperature == 0.8
        assert options.chat_config.max_output_tokens == 4096
        assert options.chat_config.timeout_seconds == 120
        assert options.chat_config.reasoning_effort == "disabled"
        custom = container.prepare_options(UserSettingsSnapshot("", providers, assignments, {"reply.temperature": 0.3}))
        assert custom.chat_config.temperature == 0.3
        preset = container.prepare_options(UserSettingsSnapshot(
            "", providers, {**assignments, "daily": gemma_binding, "summary": gemma_binding},
            {"reply.reasoning_effort": "high", "memory.generation_reasoning_effort": "disabled"},
        ))
        assert preset.chat_config.reasoning_effort == "disabled"
        assert preset.configs["memory"].daily_reasoning_effort == "low"
        assert preset.configs["recall"].summary_reasoning_effort == "disabled"
        assert preset.configs["memory"].generation_reasoning_effort == "disabled"
        assert preset.model_names() == {
            **original.model_names(), "chat_only": gemma_model, "daily": gemma_model, "summary": gemma_model,
        }
    finally:
        await container.stop()


async def test_preferences_round_trip(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("OTHER=keep\n", encoding="utf-8")
    monkeypatch.setattr("app.config.ENV_FILE", path)
    monkeypatch.setattr("app.container.ENV_FILE", path)
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    monkeypatch.delenv("RNA_V2_MEMORY_ENABLED", raising=False)
    monkeypatch.delenv("RNA_REVIEW_API_KEY", raising=False)
    container = build_container(RuntimeSettings(_env_file=None, data_root=tmp_path))
    await container.start()
    app = create_app()
    app.state.container = container
    url = "/api/v1/preferences"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            initial = (await client.get(url)).json()
            assert initial["defaults"]["recall.total_timeout_seconds"] == 30
            provider = {"name": "备用", "base_url": "https://example.org", "api_key": "test-secret"}
            binding = {"provider_id": "a", "model": "demo"}
            body = {"version": initial["version"], "providers": {"a": provider},
                    "assignments": {"reply": binding}, "values": {"recall.enabled": False}}
            for bad in ({"reply.timeout_seconds": 5}, {"recall.total_timeout_seconds": 0},
                        {"compaction.prepare_ratio": 0.98}):
                assert (await client.put(url, json={**body, "values": bad})).status_code == 422
            pool = container._foreground
            await pool.acquire()
            result = await client.put(url, json=body)
            assert result.status_code == 200, result.text
            assert "test-secret" not in result.text
            await asyncio.sleep(0.03)
            assert not container.applying.done()
            pool.release()
            await asyncio.wait_for(container.applying, 10)
            assert not container.apply_error
            assert container.reply_job_runner and container.recall_service is None
            assert container._reply_config.model == "demo"
            assert (await client.put(url, json=body)).status_code == 409
            body["version"] = result.json()["version"]
            del provider["api_key"]
            body["assignments"].update(review=binding, search=binding, summary=binding)
            body["values"] = {"recall.enabled": True, "recall.search_timeout_seconds": 12,
                              "memory.event_generation_count": 2, "compaction.retain_turns": 6,
                              "tts.enabled": True, "tts.max_text_length": 350,
                              "tts.strip_parenthetical": False}
            body["voice_key"] = "voice-test-secret"
            result = await client.put(url, json=body)
            assert result.status_code == 200, result.text
            await asyncio.wait_for(container.applying, 10)
            assert not container.apply_error
            assert container.recall_service and container.memory_runtime
            assert container._recall_config.search_timeout_seconds == 12
            assert container.memory_runtime.generator_factory.event_generation_count == 2
            assert container._compaction_config.retain_turns == 6
            assert container.tts_runtime.config.enabled
            assert container.tts_runtime.config.max_text_length == 350
            assert not container.tts_runtime.config.strip_parenthetical
            assert container.tts_runtime.config.qwen_api_key.get_secret_value() == "voice-test-secret"
            assert container.settings_service.preferences().voice_key == "voice-test-secret"
            assert result.json()["voice_key_override"]
            assert "voice-test-secret" not in result.text
            assert "voice-test-secret" not in (await client.get(url)).text
            voice_runtime = container.tts_runtime
            runner = container.reply_job_runner
            memory_runner = container._memory_runner
            runtime = container.memory_runtime
            old_writer = runtime.generator_factory.generation_writer
            previous_resources = container._job_resources
            body["version"] = result.json()["version"]
            body["values"].update({
                "recall.total_timeout_seconds": 41,
                "recall.search_timeout_seconds": 19,
                "memory.event_generation_count": 4,
                "memory.pool_size": container.memory_pool_size + 1,
            })
            updated_binding = {"provider_id": "a", "model": "updated"}
            body["assignments"]["reply"] = updated_binding
            provider["api_key"] = "changed-key"
            async with previous_resources.use():
                result = await client.put(url, json=body)
                assert result.status_code == 200, result.text
                await asyncio.wait_for(container.applying, 10)
                assert not container.apply_error
                assert result.json()["restart_fields"] == ["memory.pool_size"]
                assert container._memory_config.pool_size == container.memory_pool_size
                assert container.reply_job_runner is runner
                assert container._memory_runner is memory_runner
                assert container.memory_runtime is runtime
                assert runtime.generator_factory.event_generation_count == 4
                assert container.recall_service._total_timeout_seconds == 41
                assert container.recall_service._progress_service._config.search_timeout_seconds == 19
                assert container._reply_config.model == "updated"
                assert runtime.generator_factory.generation_writer._client is not old_writer._client
                assert not old_writer._client._client.is_closed()
            assert old_writer._client._client.is_closed()
            del provider["api_key"]
            del body["values"]["memory.pool_size"]
            body["version"] = result.json()["version"]
            body["voice_key"] = " "
            body["values"]["compaction.retain_turns"] = 7
            result = await client.put(url, json=body)
            assert result.status_code == 200
            await asyncio.wait_for(container.applying, 10)
            assert not container.apply_error
            assert container.tts_runtime is voice_runtime
            assert result.json()["voice_key_override"]
            body["version"] = result.json()["version"]
            body["voice_key"] = None
            result = await client.put(url, json=body)
            assert result.status_code == 200
            await asyncio.wait_for(container.applying, 10)
            assert not container.apply_error
            assert not result.json()["voice_key_override"]
            assert container.settings_service.preferences().voice_key is None
            assert "OTHER=keep" in path.read_text(encoding="utf-8")
            provider["base_url"] = "https://different.example"
            body["version"] = result.json()["version"]
            assert (await client.put(url, json=body)).status_code == 422
    finally:
        await container.stop()


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("external_edit", [False, True])
async def test_failed_application_restores_own_write_only(tmp_path, monkeypatch, rebuild, external_edit):
    path = tmp_path / ".env"
    path.write_text("OTHER=keep\n", encoding="utf-8")
    container = build_container(RuntimeSettings(_env_file=None, data_root=tmp_path))
    container.settings_service = build_settings_service(path)
    container.memory_pool_size = 2
    previous = container.settings_service.preferences()
    saved = UserSettingsSnapshot(previous.version, {}, {}, {"memory.pool_size": 5})
    version = await container.settings_service.save_preferences(saved)
    container.options = object()
    current = container.options
    options = SimpleNamespace(configs={"memory": SimpleNamespace(pool_size=2)})
    calls = []

    async def apply(target):
        calls.append(target)
        if target is options:
            if external_edit:
                await container.settings_service.save_preferences(
                    UserSettingsSnapshot(version, {}, {}, {"memory.pool_size": 7}),
                )
            raise RuntimeError("模拟装配失败")

    monkeypatch.setattr(container, "_can_switch_models", lambda _: not rebuild)
    monkeypatch.setattr(container, "_replace_workers", apply)
    monkeypatch.setattr(container, "_switch_models", apply)
    await container.apply_options(options, previous, version)
    assert calls == ([options, current] if rebuild else [options])
    assert container.options is current
    assert container.apply_error
    expected = {"memory.pool_size": 7} if external_edit else previous.values
    assert container.settings_service.preferences().values == expected
    assert "OTHER=keep" in path.read_text(encoding="utf-8")


async def test_probe_uses_fixed_prompt_and_records_duration(tmp_path, monkeypatch):
    app = create_app()
    app.state.container = SimpleNamespace(
        settings_service=build_settings_service(tmp_path / ".env"),
        options=SimpleNamespace(configs={"reply": SimpleNamespace(timeout_seconds=90)}),
    )
    original = AsyncClient.send

    async def intercept(self, request, **kwargs):
        if request.url.host == "example.org":
            assert request.headers["authorization"] == "Bearer test-key"
            assert "请只回复 OK" in request.content.decode()
            return Response(200, request=request, json={
                "id": "fake", "object": "chat.completion", "model": "probe-demo", "created": 1,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            })
        return await original(self, request, **kwargs)

    monkeypatch.setattr(AsyncClient, "send", intercept)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = {"name": "测试", "model": "probe-demo", "base_url": "https://example.org/v1", "api_key": "test-key"}
        url = "/api/v1/preferences/test/demo"
        response = await client.post(url, json=body, headers={"Origin": "https://other.example"})
        assert response.status_code == 422
        result = await client.post(url, json=body)
        assert result.status_code == 200 and result.json()["seconds"] >= 0
        assert "test-key" not in result.text
        from infrastructure.llm.chat_client import model_statistics
        assert any(row["model"] == "probe-demo" and not row["failed"] for row in model_statistics())
