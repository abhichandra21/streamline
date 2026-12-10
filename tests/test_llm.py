import sys
from types import SimpleNamespace


def _fake_openai_module():
    class FakeCompletions:
        def __init__(self, calls, response):
            self._calls = calls
            self._response = response

        def create(self, **kwargs):
            self._calls.append(kwargs)
            return self._response

    class FakeOpenAI:
        instances = []

        def __init__(self, **kwargs):
            self.init_kwargs = kwargs
            self.calls = []
            self.response = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="ok",
                            reasoning=None,
                            reasoning_content=None,
                        ),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=34),
            )
            self.chat = SimpleNamespace(completions=FakeCompletions(self.calls, self.response))
            type(self).instances.append(self)

    return SimpleNamespace(OpenAI=FakeOpenAI), FakeOpenAI


def test_openai_client_uses_configured_thinking_scale_and_floor(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)

    client = llm_module.OpenAIClient(
        api_key="test-key",
        models={
            "reason": "gpt-test",
            "thinking": True,
            "thinking_token_scale": 2,
            "thinking_token_floor": 100,
        },
        base_url="http://localhost:11434/v1",
    )

    assert client.generate("hello", max_tokens=40) == "ok"
    assert fake_cls.instances[-1].calls[0]["max_tokens"] == 100


def test_openai_client_can_disable_local_thinking_token_floor(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)

    client = llm_module.OpenAIClient(
        api_key="test-key",
        models={
            "reason": "gpt-oss:120b",
            "thinking": True,
            "thinking_token_scale": 1,
            "thinking_token_floor": 0,
        },
        base_url="http://localhost:11434/v1",
    )

    assert client.generate("profile merge", max_tokens=300) == "ok"
    assert fake_cls.instances[-1].calls[0]["max_tokens"] == 300


def test_openai_client_non_thinking_models_leave_max_tokens_unchanged(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)

    client = llm_module.OpenAIClient(
        api_key="test-key",
        models={"reason": "gpt-4.1"},
    )

    assert client.generate("rank these", max_tokens=750) == "ok"
    assert fake_cls.instances[-1].calls[0]["max_tokens"] == 750


def _fake_anthropic_module(content, stop_reason="end_turn", stop_details=None, served_model=None):
    class FakeMessages:
        def __init__(self, calls):
            self._calls = calls

        def create(self, **kwargs):
            self._calls.append(kwargs)
            return SimpleNamespace(
                model=served_model or kwargs["model"],
                content=content,
                stop_reason=stop_reason,
                stop_details=stop_details,
                usage=SimpleNamespace(input_tokens=10, output_tokens=20),
            )

    class FakeAnthropic:
        instances = []

        def __init__(self, **kwargs):
            self.calls = []
            self.beta_calls = []
            self.messages = FakeMessages(self.calls)
            self.beta = SimpleNamespace(messages=FakeMessages(self.beta_calls))
            type(self).instances.append(self)

    return SimpleNamespace(Anthropic=FakeAnthropic), FakeAnthropic


def _text(text):
    return SimpleNamespace(type="text", text=text)


def test_anthropic_client_sends_sonnet_5_5_options_through_beta(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_anthropic_module([_text("ok")])
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)

    client = llm_module.AnthropicClient(api_key="test-key", models={"reason": "claude-sonnet-5-5"})

    assert client.generate("hello", max_tokens=40) == "ok"
    instance = fake_cls.instances[-1]
    assert instance.calls == []
    request = instance.beta_calls[0]
    assert request["thinking"] == {"type": "between_tools"}
    assert request["output_config"] == {"effort": "high"}
    assert request["betas"] == ["server-side-fallback-2026-07-01"]
    assert request["extra_body"] == {"fallbacks": "default"}


def test_anthropic_client_sends_plain_request_for_other_models(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_anthropic_module([_text("ok")])
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)

    client = llm_module.AnthropicClient(api_key="test-key", models={"fast": "claude-haiku-4-5-20251001"})

    assert client.generate("hello", role="fast", max_tokens=40) == "ok"
    instance = fake_cls.instances[-1]
    assert instance.beta_calls == []
    assert set(instance.calls[0]) == {"model", "max_tokens", "timeout", "messages"}


def test_anthropic_client_reads_text_blocks_after_other_blocks(monkeypatch):
    from recommender import llm as llm_module

    content = [SimpleNamespace(type="thinking", thinking=""), _text("first "), _text("second")]
    fake_module, _ = _fake_anthropic_module(content)
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)

    client = llm_module.AnthropicClient(api_key="test-key", models={"reason": "claude-sonnet-5-5"})

    assert client.generate("hello") == "first second"


def test_anthropic_client_raises_on_refusal(monkeypatch):
    import pytest
    from recommender import llm as llm_module

    fake_module, _ = _fake_anthropic_module(
        [], stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"),
    )
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)

    client = llm_module.AnthropicClient(api_key="test-key", models={"reason": "claude-sonnet-5-5"})

    with pytest.raises(RuntimeError, match="category=cyber"):
        client.generate("hello")


def test_anthropic_client_records_usage_under_fallback_model(monkeypatch):
    from recommender import llm as llm_module

    fake_module, _ = _fake_anthropic_module([_text("ok")], served_model="claude-sonnet-5")
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)

    client = llm_module.AnthropicClient(api_key="test-key", models={"reason": "claude-sonnet-5-5"})
    client.generate("hello")

    assert list(client.usage._by_model) == ["claude-sonnet-5"]
    assert client.usage.cost_usd > 0


def test_anthropic_client_says_what_came_back_when_there_is_no_text(monkeypatch):
    import pytest
    from recommender import llm as llm_module

    fake_module, _ = _fake_anthropic_module([SimpleNamespace(type="thinking", thinking="")],
                                            stop_reason="max_tokens")
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)
    client = llm_module.AnthropicClient(api_key="test-key", models={"reason": "claude-sonnet-5-5"})

    with pytest.raises(RuntimeError, match="stop_reason=max_tokens, blocks: thinking, output_tokens=20"):
        client.generate("hello")


def _tollfree_sdk(monkeypatch, handler):
    """The real OpenAI SDK with its HTTP layer replaced by handler.

    Returns the requests sent, the sleeps taken, and the arguments production
    built each SDK client with.
    """
    import httpx
    import openai

    real_openai = openai.OpenAI
    requests = []

    def recording_handler(request):
        requests.append(request)
        return handler(request)

    built = []

    def make_client(**kwargs):
        built.append(dict(kwargs))
        return real_openai(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(recording_handler)))

    monkeypatch.setattr(openai, "OpenAI", make_client)
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    return requests, sleeps, built


def _tollfree_error(status, error_type, message, headers):
    import httpx

    return httpx.Response(
        status, headers=headers,
        json={"error": {"message": message, "type": error_type, "param": None, "code": None}},
    )


def test_openai_client_does_not_retry_errors_the_server_marks_final(monkeypatch):
    """tollfree's usage cutoff once got three tries with 30-60 s waits between them."""
    from recommender import llm as llm_module
    import pytest

    requests, sleeps, _ = _tollfree_sdk(monkeypatch, lambda request: _tollfree_error(
        429, "usage_reserve", "claude: 5-hour window at 81%, cutoff is 80%",
        {"x-should-retry": "false", "retry-after": "3600"}))
    client = llm_module.OpenAIClient(api_key="test-key", models={"fast": "claude/haiku-5-5"},
                                     base_url="http://127.0.0.1:8096/v1")

    with pytest.raises(llm_module.LLMNoRetryError) as caught:
        client.generate("describe this title", role="fast", max_tokens=300)

    assert len(requests) == 1
    assert sleeps == []
    assert "usage_reserve" in str(caught.value)
    assert "Retry after 3600 s" in str(caught.value)


def test_openai_client_waits_retry_after_before_its_own_retry(monkeypatch):
    from recommender import llm as llm_module
    import httpx

    replies = [
        httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "rate limited", "type": "rate"}}),
        httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-4.1",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok", "refusal": None}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }),
    ]
    requests, sleeps, _ = _tollfree_sdk(monkeypatch, lambda request: replies.pop(0))
    client = llm_module.OpenAIClient(api_key="test-key", models={"reason": "gpt-4.1"})

    assert client.generate("rank these") == "ok"
    assert len(requests) == 2
    assert sleeps == [7.0]


def test_openai_client_raises_on_refusal(monkeypatch):
    """A refusal comes back as a normal reply with no content; it used to become ""."""
    from recommender import llm as llm_module
    import pytest

    fake_module, fake_cls = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)
    client = llm_module.OpenAIClient(api_key="test-key", models={"reason": "claude/sonnet-5-5"})
    fake_cls.instances[-1].response.choices[0] = SimpleNamespace(
        message=SimpleNamespace(content=None, refusal="I can't help with that.",
                                reasoning=None, reasoning_content=None),
        finish_reason="content_filter",
    )

    with pytest.raises(llm_module.LLMNoRetryError, match="declined"):
        client.generate("rank these")


def _tollfree_config(monkeypatch):
    import config

    monkeypatch.setattr(config, "LLM_MODELS", {"tollfree": {
        "fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5",
        "base_url": "http://127.0.0.1:8096/v1", "timeout_scale": 3,
    }})


def test_create_client_sends_tollfree_calls_to_the_local_service(monkeypatch):
    from recommender import llm as llm_module

    fake_module, fake_cls = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)
    _tollfree_config(monkeypatch)
    monkeypatch.setenv("TOLLFREE_API_KEY", "test-tollfree-key")

    client = llm_module.create_client("tollfree")

    assert client.generate("describe", role="fast", max_tokens=300, timeout=30) == "ok"
    instance = fake_cls.instances[-1]
    assert instance.init_kwargs == {"api_key": "test-tollfree-key", "base_url": "http://127.0.0.1:8096/v1",
                                    "max_retries": 0}
    call = instance.calls[0]
    assert call["model"] == "claude/haiku-5-5"
    assert call["max_tokens"] == 300  # no thinking scale: tollfree passes it to Claude as the limit
    assert call["timeout"] == 90


def test_create_client_requires_the_tollfree_key(monkeypatch):
    """A loopback base_url must not stand in a dummy key for tollfree, which needs a real one."""
    from recommender import llm as llm_module
    import pytest

    _tollfree_config(monkeypatch)
    monkeypatch.delenv("TOLLFREE_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="TOLLFREE_API_KEY not set"):
        llm_module.create_client("tollfree")


def test_config_yaml_keeps_tollfree_roles_on_claude_without_thinking():
    """Only Claude enforces max_tokens, and `thinking` would inflate it to 8000+."""
    from pathlib import Path
    import yaml

    models = yaml.safe_load((Path(__file__).parent.parent / "config.yaml").read_text())["models"]["tollfree"]
    assert models["fast"].startswith("claude/")
    assert models["reason"].startswith("claude/")
    assert models["base_url"] == "http://127.0.0.1:8096/v1"
    assert "thinking" not in models



def _chat_reply():
    import httpx

    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 0, "model": "claude-haiku-5-5",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "ok", "refusal": None}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


def _tollfree_client():
    from recommender import llm as llm_module

    return llm_module.OpenAIClient(api_key="test-key", models={"fast": "claude/haiku-5-5"},
                                   base_url="http://127.0.0.1:8096/v1", tollfree=True)


def test_tollfree_timeout_fails_at_once_without_any_retry(monkeypatch):
    """Each retry of a timed-out call runs the whole generation again on the subscription."""
    from unittest.mock import MagicMock
    import httpx
    import pytest
    from recommender import llm as llm_module

    # Assert on the module logger directly: setup_logging() elsewhere in the
    # suite turns off propagation, which hides records from caplog.
    monkeypatch.setattr(llm_module, "log", MagicMock())

    def time_out(request):
        raise httpx.ReadTimeout("timed out", request=request)

    requests, sleeps, _ = _tollfree_sdk(monkeypatch, time_out)

    with pytest.raises(llm_module.LLMNoRetryError, match="timed out after 90 s"):
        _tollfree_client().generate("describe", role="fast", max_tokens=300, timeout=90)

    assert len(requests) == 1  # neither the SDK nor Streamline tried again
    assert sleeps == []
    assert "timed out" in llm_module.log.warning.call_args.args[0]


def test_tollfree_busy_and_upstream_unavailable_are_retried_after_retry_after(monkeypatch):
    replies = [
        _tollfree_error(503, "busy", "provider claude is busy: no free slot within 60 s", {"retry-after": "60"}),
        _tollfree_error(503, "upstream_unavailable", "Anthropic is unavailable: overloaded", {"retry-after": "30"}),
        _chat_reply(),
    ]
    requests, sleeps, _ = _tollfree_sdk(monkeypatch, lambda request: replies.pop(0))

    assert _tollfree_client().generate("describe", role="fast") == "ok"
    assert len(requests) == 3
    assert sleeps == [60.0, 30.0]


def test_tollfree_busy_gives_up_after_three_attempts_with_a_final_error(monkeypatch):
    """Final, so the enricher and profile builder do not run the three tries again."""
    import openai
    import pytest
    from recommender import llm as llm_module

    requests, sleeps, _ = _tollfree_sdk(monkeypatch, lambda request: _tollfree_error(
        503, "busy", "provider claude is busy: no free slot within 60 s", {"retry-after": "60"}))

    with pytest.raises(llm_module.LLMNoRetryError, match="still busy after 3 tries") as caught:
        _tollfree_client().generate("describe", role="fast")

    assert isinstance(caught.value.__cause__, openai.APIStatusError)
    assert len(requests) == 3
    assert sleeps == [60.0, 60.0]


def test_openai_client_retries_sdk_timeouts_three_times_and_logs_each(monkeypatch):
    """#174: the SDK says "Request timed out.", which the old check for "timeout" missed,
    and its own silent retries made a stuck call run 3 full timeouts with no log line."""
    from unittest.mock import MagicMock
    import httpx
    import openai
    import pytest
    from recommender import llm as llm_module

    monkeypatch.setattr(llm_module, "log", MagicMock())

    def time_out(request):
        raise httpx.ReadTimeout("timed out", request=request)

    requests, sleeps, built = _tollfree_sdk(monkeypatch, time_out)
    client = llm_module.OpenAIClient(api_key="test-key", models={"reason": "gpt-4.1"})

    with pytest.raises(openai.APITimeoutError):
        client.generate("rank these")

    assert built[0]["max_retries"] == 0
    assert len(requests) == 3
    assert sleeps == [30, 60]
    assert llm_module.log.warning.call_count == 2


def test_openai_client_ignores_a_retry_after_over_60_seconds(monkeypatch):
    import httpx
    from recommender import llm as llm_module

    replies = [
        httpx.Response(429, headers={"retry-after": "3600"}, json={"error": {"message": "rate limited", "type": "rate"}}),
        _chat_reply(),
    ]
    requests, sleeps, _ = _tollfree_sdk(monkeypatch, lambda request: replies.pop(0))
    client = llm_module.OpenAIClient(api_key="test-key", models={"reason": "gpt-4.1"})

    assert client.generate("rank these") == "ok"
    assert sleeps == [30]


def test_create_client_refuses_tollfree_without_a_base_url(monkeypatch):
    """With no base_url the OpenAI client would send the tollfree key to api.openai.com."""
    import config
    import pytest
    from recommender import llm as llm_module

    monkeypatch.setattr(config, "LLM_MODELS", {"tollfree": {"fast": "claude/haiku-5-5", "reason": "claude/sonnet-5-5",
                                                            "base_url": None}})
    monkeypatch.setenv("TOLLFREE_API_KEY", "test-tollfree-key")

    with pytest.raises(ValueError, match="base_url"):
        llm_module.create_client("tollfree")


def test_tollfree_client_reports_its_own_provider_name(monkeypatch):
    """Setup's "LLM provider:" line and search history read client.provider."""
    from recommender import llm as llm_module

    fake_module, _ = _fake_openai_module()
    monkeypatch.setitem(sys.modules, "openai", fake_module)
    _tollfree_config(monkeypatch)
    monkeypatch.setenv("TOLLFREE_API_KEY", "test-tollfree-key")

    assert llm_module.create_client("tollfree").provider == "tollfree"
    assert llm_module.OpenAIClient(api_key="k", models={"reason": "gpt-4.1"}).provider == "openai"
