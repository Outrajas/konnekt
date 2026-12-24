import logging

import pytest
import respx
from httpx import Response
from pydantic import BaseModel, SecretStr
from typer.testing import CliRunner

from konnekt.cli import app
from konnekt.config import Settings
from konnekt.llm.client import LLMClient, LLMNotConfigured, LLMOutputError, TokenBucket


class Ping(BaseModel):
    ok: bool


def make_settings(tmp_path, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "llm_base_url": "https://llm.example/v1",
        "llm_api_key": SecretStr("test-key"),
        "llm_model": "fake-model",
        "llm_timeout_seconds": 1.0,
        "llm_requests_per_minute": 100,
        "llm_daily_cap": 20,
        "db_path": tmp_path / "llm.db",
    }
    values.update(overrides)
    return Settings(**values)


def response(content: str, status_code: int = 200, headers: dict[str, str] | None = None):
    return Response(
        status_code,
        headers=headers,
        json={"choices": [{"message": {"content": content}}]}
        if status_code == 200
        else {"error": {"message": "temporary"}},
    )


@pytest.mark.asyncio
async def test_chat_json_success_sends_openai_compatible_request_without_logging_prompts(
    tmp_path, caplog
) -> None:
    caplog.set_level(logging.INFO)
    route = "https://llm.example/v1/chat/completions"
    with respx.mock(assert_all_called=True) as mock:
        request = mock.post(route).mock(return_value=response('{"ok":true}'))
        result = await LLMClient(make_settings(tmp_path)).chat_json(
            "system prompt", "private page text", Ping, prompt_version="test-v1"
        )
    sent = request.calls[0].request
    assert sent.headers["Authorization"] == "Bearer test-key"
    assert sent.read() and b"response_format" in sent.content
    assert result.ok is True
    assert "test-v1" in caplog.text
    assert "private page text" not in caplog.text


@pytest.mark.asyncio
async def test_chat_json_parses_fenced_json(tmp_path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://llm.example/v1/chat/completions").mock(
            return_value=response('```json\n{"ok": true}\n```')
        )
        result = await LLMClient(make_settings(tmp_path)).chat_json("sys", "usr", Ping)
    assert result.ok


@pytest.mark.asyncio
async def test_chat_json_repairs_one_invalid_schema_response(tmp_path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions")
        route.side_effect = [response('{"wrong":1}'), response('{"ok":true}')]
        result = await LLMClient(make_settings(tmp_path)).chat_json("sys", "usr", Ping)
    assert result.ok
    repair_body = route.calls[1].request.content.decode()
    assert "Validation error" in repair_body


@pytest.mark.asyncio
async def test_chat_json_raises_after_one_invalid_repair(tmp_path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions")
        route.side_effect = [response('{"wrong":1}'), response('{"still_wrong":2}')]
        with pytest.raises(LLMOutputError, match="after one repair"):
            await LLMClient(make_settings(tmp_path)).chat_json("sys", "usr", Ping)
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_chat_json_retries_429_and_respects_retry_after(tmp_path) -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions")
        route.side_effect = [
            response("", 429, {"Retry-After": "2"}),
            response('{"ok":true}'),
        ]
        result = await LLMClient(make_settings(tmp_path), sleep=fake_sleep).chat_json(
            "sys", "usr", Ping
        )
    assert result.ok
    assert delays == [2.0]


@pytest.mark.asyncio
async def test_chat_json_retries_provider_5xx_with_backoff(tmp_path) -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions")
        route.side_effect = [Response(503), response('{"ok":true}')]
        result = await LLMClient(make_settings(tmp_path), sleep=fake_sleep).chat_json(
            "sys", "usr", Ping
        )
    assert result.ok
    assert delays == [0.5]


@pytest.mark.asyncio
async def test_chat_json_falls_back_when_json_mode_is_unsupported(tmp_path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions")
        route.side_effect = [
            Response(400, json={"error": {"message": "response_format not supported"}}),
            response('{"ok":true}'),
        ]
        result = await LLMClient(make_settings(tmp_path)).chat_json("sys", "usr", Ping)
    assert result.ok
    assert b"response_format" not in route.calls[1].request.content


@pytest.mark.asyncio
async def test_chat_json_enforces_persistent_daily_cap(tmp_path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://llm.example/v1/chat/completions").mock(
            return_value=response('{"ok":true}')
        )
        client = LLMClient(make_settings(tmp_path, llm_daily_cap=1))
        await client.chat_json("sys", "usr", Ping)
        with pytest.raises(LLMOutputError, match="daily request cap"):
            await client.chat_json("sys", "usr", Ping)
        assert route.call_count == 1


@pytest.mark.asyncio
async def test_not_configured_fails_without_http_request(tmp_path) -> None:
    client = LLMClient(make_settings(tmp_path, llm_base_url=None, llm_api_key=None, llm_model=None))
    with pytest.raises(LLMNotConfigured):
        await client.chat_json("sys", "usr", Ping)


def test_llm_ping_handles_missing_configuration(monkeypatch) -> None:
    import konnekt.cli as cli

    async def missing_configuration(*args, **kwargs):
        raise LLMNotConfigured("not configured")

    monkeypatch.setattr(cli, "chat_json", missing_configuration)
    result = CliRunner().invoke(app, ["llm-ping"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "LLM not configured"


@pytest.mark.asyncio
async def test_token_bucket_waits_for_refill() -> None:
    now = [0.0]
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        now[0] += seconds

    bucket = TokenBucket(1, clock=lambda: now[0], sleep=sleep)
    await bucket.acquire()
    await bucket.acquire()
    assert delays == [60.0]
    assert now[0] == 60.0


def test_local_model_sequence_prefers_explicit_role_model(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_model": "cloud-model",
            "llm_local_model": "qwen3.5:4b",
            "llm_draft_model": "qwen3.5:4b",
            "llm_postprocess_model": "Qwythos-9B",
            "llm_rotate": False,
        }
    )
    client = LLMClient(s)
    assert client._local_model_sequence("drafting") == ["qwen3.5:4b"]
    assert client._local_model_sequence("postprocess") == ["Qwythos-9B"]
    assert client._local_model_sequence("reasoning") == ["qwen3.5:4b"]


@pytest.mark.asyncio
async def test_remote_exhaustion_switches_to_local_in_perpetuity(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
            "llm_remote_enabled": True,
            "llm_switch_on_limit": True,
            "llm_daily_cap": 1,
            "llm_local_timeout_s": 180.0,
        }
    )
    client = LLMClient(s)
    remote_calls = 0
    local_calls = 0

    with respx.mock(assert_all_called=False) as mock:
        remote_route = mock.post("https://llm.example/v1/chat/completions")
        local_route = mock.post("http://127.0.0.1:11434/api/chat")

        def remote_side_effect(_request):
            nonlocal remote_calls
            remote_calls += 1
            return response('{"ok": true}')

        def local_side_effect(_request):
            nonlocal local_calls
            local_calls += 1
            return Response(200, json={"message": {"content": '{"ok": true}'}})

        remote_route.side_effect = remote_side_effect
        local_route.side_effect = local_side_effect

        # 1st call succeeds on remote (consumes the 1-request daily cap)
        r1 = await client.chat_json("sys", "first", Ping)
        assert r1.ok
        assert remote_calls == 1
        assert local_calls == 0

        # 2nd call hits remote daily cap -> marks exhausted and switches to local
        r2 = await client.chat_json("sys", "second", Ping)
        assert r2.ok
        assert remote_calls == 1
        assert local_calls == 1
        assert client._remote_exhausted_today() is True

        # 3rd call (even from a fresh LLMClient reading the DB) skips remote completely
        client2 = LLMClient(s)
        assert client2._remote_exhausted_today() is True
        r3 = await client2.chat_json("sys", "third", Ping)
        assert r3.ok
        assert remote_calls == 1
        assert local_calls == 2


@pytest.mark.asyncio
async def test_remote_disabled_uses_local_only(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
            "llm_remote_enabled": False,
        }
    )
    client = LLMClient(s)
    with respx.mock(assert_all_called=True) as mock:
        local_route = mock.post("http://127.0.0.1:11434/api/chat").mock(
            return_value=Response(200, json={"message": {"content": '{"ok": true}'}})
        )
        res = await client.chat_json("sys", "only-local", Ping)
        assert res.ok
        assert local_route.call_count == 1


@pytest.mark.asyncio
async def test_local_timeout_retries_local_never_remote(tmp_path) -> None:
    import httpx

    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
            "llm_remote_enabled": False,
        }
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = LLMClient(s, sleep=no_sleep)
    with respx.mock(assert_all_called=True) as mock:
        local_route = mock.post("http://127.0.0.1:11434/api/chat").mock(
            side_effect=[
                httpx.ReadTimeout("timeout 1"),
                Response(200, json={"message": {"content": '{"ok": true}'}}),
            ]
        )
        res = await client.chat_json("sys", "retry-local", Ping)
        assert res.ok
        assert local_route.call_count == 2


@pytest.mark.asyncio
async def test_warm_up_local_pings_normalized_url(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
        }
    )
    client = LLMClient(s)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("http://127.0.0.1:11434/api/chat").mock(
            return_value=Response(200, json={"message": {"content": "ok"}})
        )
        assert await client.warm_up_local() is True
        assert route.call_count == 1


@pytest.mark.asyncio
async def test_draft_max_tokens_and_timeout_fallback(tmp_path) -> None:
    import json

    import httpx

    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_draft_model": "Qwythos-9B",
            "llm_draft_fallback_model": "qwen3.5:4b",
            "llm_draft_max_tokens": 600,
            "llm_draft_timeout_s": 120.0,
            "llm_draft_retry_timeout_s": 90.0,
            "llm_remote_enabled": False,
        }
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = LLMClient(s, sleep=no_sleep)
    seen_payloads: list[dict] = []

    with respx.mock(assert_all_called=True) as mock:
        v1_route = mock.post("http://127.0.0.1:11434/v1/chat/completions")
        api_route = mock.post("http://127.0.0.1:11434/api/chat")

        def v1_side_effect(request):
            payload = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(payload)
            raise httpx.ReadTimeout("slow primary draft model")

        def api_side_effect(request):
            payload = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(payload)
            assert payload.get("think") is False
            assert payload.get("options", {}).get("num_predict") == 600
            return Response(200, json={"message": {"content": '{"ok": true}'}})

        v1_route.side_effect = v1_side_effect
        api_route.side_effect = api_side_effect
        res = await client.chat_json("sys", "draft-user", Ping, role="drafting")
        assert res.ok
        assert [p["model"] for p in seen_payloads] == ["Qwythos-9B", "qwen3.5:4b"]
        assert seen_payloads[0].get("max_tokens") == 600


@pytest.mark.asyncio
async def test_http_400_falls_back_without_marking_exhausted(tmp_path, caplog) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
            "llm_remote_enabled": True,
            "llm_switch_on_limit": True,
        }
    )
    client = LLMClient(s)
    remote_calls = 0

    with caplog.at_level(logging.ERROR), respx.mock(assert_all_called=True) as mock:
        remote = mock.post("https://llm.example/v1/chat/completions")
        local = mock.post("http://127.0.0.1:11434/api/chat")

        def remote_side_effect(_request):
            nonlocal remote_calls
            remote_calls += 1
            if remote_calls == 1:
                return Response(400, text='{"error": {"message": "bad prompt schema"}}')
            return response('{"ok": true}')

        remote.side_effect = remote_side_effect
        local.mock(return_value=Response(200, json={"message": {"content": '{"ok": true}'}}))

        # Call 1: 400 on remote -> logs 400 body & falls back to local, NOT exhausted
        r1 = await client.chat_json("sys", "too-long", Ping)
        assert r1.ok
        assert client._remote_exhausted_today() is False
        assert "bad prompt schema" in caplog.text

        # Call 2: remote IS still attempted because 400 != quota exhaustion
        r2 = await client.chat_json("sys", "short", Ping)
        assert r2.ok
        assert remote_calls == 2


@pytest.mark.asyncio
async def test_groq_json_validate_failed_retries_without_response_format(tmp_path) -> None:
    import json

    s = make_settings(tmp_path).model_copy(
        update={
            "llm_model": "openai/gpt-oss-20b",
            "llm_remote_enabled": True,
        }
    )
    client = LLMClient(s)
    payloads: list[dict] = []

    with respx.mock(assert_all_called=True) as mock:
        remote = mock.post("https://llm.example/v1/chat/completions")

        def side_effect(request):
            payload = json.loads(request.content.decode("utf-8"))
            payloads.append(payload)
            if "response_format" in payload:
                return Response(
                    400,
                    text=(
                        '{"error":{"code":"json_validate_failed",'
                        '"message":"Failed to generate JSON"}}'
                    ),
                )
            return response('{"ok": true}')

        remote.side_effect = side_effect
        res = await client.chat_json("sys", "draft-user", Ping, role="drafting")
        assert res.ok
        assert len(payloads) == 2
        assert "response_format" in payloads[0]
        assert "response_format" not in payloads[1]
        assert "max_tokens" not in payloads[1]


def test_postprocess_role_prefers_local_model_over_remote(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_model": "openai/gpt-oss-20b",
            "llm_local_base_url": "http://127.0.0.1:11434",
            "llm_local_model": "qwen3.5:4b",
            "llm_postprocess_model": "Qwythos-9B",
            "llm_remote_enabled": True,
        }
    )
    client = LLMClient(s)
    eps = client._endpoints(role="postprocess")
    assert len(eps) == 1
    assert eps[0][0].startswith("http://127.0.0.1:11434")
    assert eps[0][2] == "Qwythos-9B"


@pytest.mark.asyncio
async def test_tunneled_ollama_uses_native_chat_for_qwythos(tmp_path) -> None:
    s = make_settings(tmp_path).model_copy(
        update={
            "llm_model": "openai/gpt-oss-20b",
            "llm_local_base_url": "https://colab-qwythos.trycloudflare.com",
            "llm_postprocess_model": "hf.co/empero-ai/Qwythos-9B:Q4_K_M",
            "llm_remote_enabled": True,
        }
    )
    client = LLMClient(s)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://colab-qwythos.trycloudflare.com/api/chat").mock(
            return_value=Response(200, json={"message": {"content": '{"ok": true}'}})
        )
        res = await client.chat_json("sys", "page", Ping, role="postprocess")
    assert res.ok is True
    sent = route.calls[0].request.content.decode("utf-8")
    assert '"think": false' in sent.lower() or '"think":false' in sent.lower()
    assert '"format": "json"' in sent.lower() or '"format":"json"' in sent.lower()
