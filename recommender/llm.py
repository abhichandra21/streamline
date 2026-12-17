"""LLM provider abstraction.

Supports Anthropic (Claude), Google (Gemini), and any OpenAI-compatible API
with a unified interface. Call sites use roles ("fast" or "reason") instead
of model names. Model assignments are configured in config.yaml per provider.

The OpenAI provider works with any service implementing the OpenAI chat
completions API: OpenAI, Ollama, Groq, Together, LM Studio, vLLM, etc.
Configure base_url in config.yaml models.openai. api_key_env is optional and
only needed when the deployment uses a non-standard environment variable name.
"""

import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

log = logging.getLogger("recommender.llm")

# Pricing per million tokens (USD)
_PRICING: dict[str, dict[str, float]] = {
    "claude-haiku-4-5-20251001":  {"input": 1.00, "output": 5.00},
    "claude-sonnet-4-6":          {"input": 3.00, "output": 15.00},
    "claude-sonnet-5":            {"input": 2.00, "output": 10.00},  # Sonnet 5.5 refusal fallback
    "claude-sonnet-5-5":          {"input": 2.00, "output": 10.00},
    "gemini-2.5-flash":           {"input": 0.15, "output": 0.60, "thinking": 0.0375},
    "gemini-2.5-pro":             {"input": 1.25, "output": 10.00, "thinking": 0.625},
    "gpt-4.1":                    {"input": 2.00, "output": 8.00},
    "gpt-4.1-mini":               {"input": 0.40, "output": 1.60},
    "gpt-4.1-nano":               {"input": 0.10, "output": 0.40},
}


class LLMNoRetryError(RuntimeError):
    """A failure a retry would not fix. Callers must not retry it.

    Raised when the server sends `x-should-retry: false` (tollfree does for plan
    limits, its usage cutoff, billing, logins, timeouts and schema mismatches)
    and for refusals. A retry would only wait, or spend quota on the same answer.
    """


def _no_retry_error(exc: Exception, model: str) -> LLMNoRetryError | None:
    """The error to raise instead of exc when the server said not to retry it."""
    response = getattr(exc, "response", None)
    if response is None or response.headers.get("x-should-retry") != "false":
        return None
    body = getattr(exc, "body", None)
    message = body.get("message") if isinstance(body, dict) else None
    text = (f"LLM call failed and will not be retried (model={model}, "
            f"HTTP {response.status_code}, type={getattr(exc, 'type', None)}): {message or exc}")
    retry_after = response.headers.get("retry-after")
    if retry_after:
        text += f" Retry after {retry_after} s."
    return LLMNoRetryError(text)


def _retry_after_seconds(exc: Exception) -> float | None:
    """The server's retry-after, when it is a wait worth sitting through (up to 60 s)."""
    response = getattr(exc, "response", None)
    try:
        seconds = float(response.headers["retry-after"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return seconds if 0 < seconds <= 60 else None


def _int_model_setting(models: dict[str, object], key: str, default: int) -> int:
    """Parse an integer model setting while preserving explicit zero values."""
    raw = models.get(key)
    if raw in (None, ""):
        return default
    return int(raw)


@dataclass
class UsageStats:
    """Accumulated token usage across multiple LLM calls."""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    total_latency_ms: float = 0.0
    _by_model: dict = field(default_factory=dict)

    def record(self, model: str, input_t: int, output_t: int, thinking_t: int = 0,
               latency_ms: float = 0.0) -> None:
        self.calls += 1
        self.input_tokens += input_t
        self.output_tokens += output_t
        self.thinking_tokens += thinking_t
        self.total_latency_ms += latency_ms

        pricing = _PRICING.get(model, {"input": 0, "output": 0, "thinking": 0})
        cost = (
            input_t * pricing.get("input", 0) / 1_000_000
            + output_t * pricing.get("output", 0) / 1_000_000
            + thinking_t * pricing.get("thinking", 0) / 1_000_000
        )
        self.cost_usd += cost

        if model not in self._by_model:
            self._by_model[model] = {"calls": 0, "input": 0, "output": 0, "thinking": 0,
                                     "cost": 0.0, "latency_ms": 0.0}
        self._by_model[model]["calls"] += 1
        self._by_model[model]["input"] += input_t
        self._by_model[model]["output"] += output_t
        self._by_model[model]["thinking"] += thinking_t
        self._by_model[model]["cost"] += cost
        self._by_model[model]["latency_ms"] += latency_ms

    def avg_latency_ms(self) -> float:
        """Average latency per call in milliseconds. 0.0 if no calls recorded."""
        return self.total_latency_ms / self.calls if self.calls else 0.0

    def summary(self) -> str:
        parts = [f"{self.calls} calls"]
        parts.append(f"{self.input_tokens:,} in / {self.output_tokens:,} out")
        if self.thinking_tokens:
            parts.append(f"{self.thinking_tokens:,} thinking")
        if self.total_latency_ms:
            parts.append(f"{self.avg_latency_ms():.0f}ms avg latency")
        parts.append(f"~${self.cost_usd:.4f}")
        return " | ".join(parts)

    def reset(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.thinking_tokens = 0
        self.cost_usd = 0.0
        self._by_model.clear()


class LLMClient(ABC):
    """Abstract LLM client interface."""

    provider: str
    models: dict[str, object]
    usage: UsageStats
    was_truncated: bool = False  # set after each generate() call

    @abstractmethod
    def generate(
        self,
        prompt: str,
        role: str = "reason",
        max_tokens: int = 1000,
        timeout: float = 30.0,
    ) -> str:
        """Send a prompt and return the response text.

        Args:
            role: "fast" (enrichment, simple tasks) or "reason" (intent, ranking, profile)
        """


class AnthropicClient(LLMClient):
    """Anthropic Claude provider."""

    provider = "anthropic"

    def __init__(self, api_key: str, models: dict[str, object]):
        import anthropic
        self._client = anthropic.Anthropic(api_key=api_key)
        self.models = models
        self.usage = UsageStats()
        log.debug("Using Anthropic provider (fast=%s, reason=%s)", models.get("fast"), models.get("reason"))

    def generate(self, prompt: str, role: str = "reason",
                 max_tokens: int = 1000, timeout: float = 30.0) -> str:
        model = self.models.get(role, self.models.get("reason", "claude-sonnet-5-5"))
        request: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "timeout": timeout,
            "messages": [{"role": "user", "content": prompt}],
        }
        if model.startswith("claude-sonnet-5-5"):
            # Sonnet 5.5 thinks by default and thinking counts against max_tokens,
            # which would truncate the small budgets in config.yaml. between_tools
            # keeps the no-thinking behavior these prompts were tuned for.
            # Server-side fallback reruns cyber/frontier_llm declines on Sonnet 5.
            request.update(
                thinking={"type": "between_tools"},
                output_config={"effort": "high"},
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default"},
            )
            create = self._client.beta.messages.create
        else:
            create = self._client.messages.create
        t0 = time.monotonic()
        message = create(**request)
        latency_ms = (time.monotonic() - t0) * 1000
        # After a fallback, message.model names the model that served the reply.
        self.usage.record(
            model=message.model,
            input_t=message.usage.input_tokens,
            output_t=message.usage.output_tokens,
            latency_ms=latency_ms,
        )
        self.was_truncated = message.stop_reason == "max_tokens"
        if self.was_truncated:
            log.warning("Anthropic response truncated (max_tokens=%d, model=%s). "
                        "Increase the token limit in config.yaml.", max_tokens, model)
        if message.stop_reason == "refusal":
            category = getattr(message.stop_details, "category", None)
            raise RuntimeError(f"Anthropic declined the request (model={model}, category={category})")
        # Newer models can return thinking or fallback blocks before the text.
        text = "".join(block.text for block in message.content if block.type == "text")
        if not text:
            kinds = ", ".join(block.type for block in message.content) or "none"
            raise RuntimeError(
                f"Anthropic response did not include text content (model={model}, served by "
                f"{message.model}, stop_reason={message.stop_reason}, blocks: {kinds}, "
                f"output_tokens={message.usage.output_tokens})")
        return text


class GeminiClient(LLMClient):
    """Google Gemini provider using the google-genai SDK."""

    provider = "gemini"

    def __init__(self, api_key: str, models: dict[str, object]):
        from google import genai
        is_vertex = api_key.startswith("AQ.")
        self._client = genai.Client(api_key=api_key, vertexai=is_vertex)
        self.models = models
        self.usage = UsageStats()
        log.debug("Using Gemini provider (%s, fast=%s, reason=%s)",
                 "Vertex AI" if is_vertex else "Developer API",
                 models.get("fast"), models.get("reason"))

    def generate(self, prompt: str, role: str = "reason",
                 max_tokens: int = 1000, timeout: float = 30.0) -> str:
        from google.genai import types

        model = self.models.get(role, self.models.get("reason", "gemini-2.5-flash"))

        # Gemini needs more output tokens than Anthropic for equivalent content
        adjusted_tokens = max(max_tokens * 3, 4000)

        config_params: dict = {"max_output_tokens": adjusted_tokens}
        # Enable JSON mode when prompt asks for structured JSON output
        prompt_lower = prompt.lower()
        if any(phrase in prompt_lower for phrase in [
            "return only valid json", "return only a json",
            "return only a json array", "json array of",
        ]):
            config_params["response_mime_type"] = "application/json"

        # Pro with thinking mode needs longer timeouts
        effective_timeout = max(timeout, 120.0) if "pro" in model else timeout

        config = types.GenerateContentConfig(
            **config_params,
            http_options=types.HttpOptions(timeout=int(effective_timeout * 1000)),
        )

        # Retry on rate limit and timeouts
        t0 = time.monotonic()
        for attempt in range(3):
            try:
                response = self._client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                )
                break
            except Exception as exc:
                err = str(exc)
                if ("429" in err or "RESOURCE_EXHAUSTED" in err or "504" in err or "DEADLINE_EXCEEDED" in err) and attempt < 2:
                    wait = 30 * (attempt + 1)
                    log.warning("Gemini rate limited, waiting %ds (attempt %d/3)...", wait, attempt + 1)
                    time.sleep(wait)
                    continue
                raise
        latency_ms = (time.monotonic() - t0) * 1000

        # Track usage
        um = getattr(response, "usage_metadata", None)
        if um:
            self.usage.record(
                model=model,
                input_t=getattr(um, "prompt_token_count", 0) or 0,
                output_t=getattr(um, "candidates_token_count", 0) or 0,
                thinking_t=getattr(um, "thoughts_token_count", 0) or 0,
                latency_ms=latency_ms,
            )

        self.was_truncated = False
        if response.candidates:
            reason = response.candidates[0].finish_reason
            if str(reason) != "FinishReason.STOP":
                self.was_truncated = "MAX_TOKENS" in str(reason)
                log.warning("Gemini finish_reason=%s (model=%s, max_tokens=%d)",
                            reason, model, adjusted_tokens)

        if hasattr(response, "text") and response.text:
            return response.text
        raise RuntimeError(f"Gemini response did not include text content (model={model})")


class OpenAIClient(LLMClient):
    """OpenAI-compatible provider. Works with OpenAI, Ollama, Groq, Together, LM Studio, vLLM, etc."""

    provider = "openai"

    def __init__(self, api_key: str, models: dict[str, object], base_url: str | None = None,
                 tollfree: bool = False):
        from openai import OpenAI
        kwargs: dict = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        # generate() is the only retry layer, so every retry is logged. The SDK's
        # own silent retries would multiply it (a stuck call ran 3 full timeouts),
        # and on tollfree each one re-runs a full generation on the subscription.
        kwargs["max_retries"] = 0
        self._tollfree = tollfree
        if tollfree:
            self.provider = "tollfree"
        self._client = OpenAI(**kwargs)
        self.models = models
        self.usage = UsageStats()
        self._is_thinking_model = bool(models.get("thinking"))
        self._timeout_scale: float = float(models.get("timeout_scale") or 1.0)
        self._thinking_token_scale: int = _int_model_setting(models, "thinking_token_scale", 6)
        self._thinking_token_floor: int = _int_model_setting(models, "thinking_token_floor", 8000)
        endpoint = base_url or "api.openai.com"
        log.debug(
            "Using OpenAI-compatible provider "
            "(endpoint=%s, fast=%s, reason=%s, timeout_scale=%.1f, thinking=%s, token_scale=%d, token_floor=%d)",
            endpoint, models.get("fast"), models.get("reason"), self._timeout_scale,
            self._is_thinking_model, self._thinking_token_scale, self._thinking_token_floor,
        )

    def generate(self, prompt: str, role: str = "reason",
                 max_tokens: int = 1000, timeout: float = 30.0) -> str:
        model = self.models.get(role, self.models.get("reason", "gpt-4.1-mini"))

        # Some OpenAI-compatible thinking models spend output budget on reasoning
        # before the final answer. Scale/floor are configurable because providers
        # differ on whether those reasoning tokens share the same generation budget.
        if self._is_thinking_model:
            adjusted_tokens = max(max_tokens * self._thinking_token_scale, self._thinking_token_floor)
        else:
            adjusted_tokens = max_tokens
        scaled_timeout = timeout * self._timeout_scale

        t0 = time.monotonic()
        for attempt in range(3):
            try:
                response = self._client.chat.completions.create(
                    model=model,
                    max_tokens=adjusted_tokens,
                    timeout=scaled_timeout,
                    messages=[{"role": "user", "content": prompt}],
                )
                break
            except Exception as exc:
                no_retry = _no_retry_error(exc, model)
                if no_retry is not None:
                    raise no_retry from exc
                if self._tollfree:
                    import openai
                    if isinstance(exc, openai.APITimeoutError):
                        log.warning("tollfree call timed out after %.0fs (model=%s); not retried.",
                                    scaled_timeout, model)
                        raise LLMNoRetryError(
                            f"tollfree call timed out after {scaled_timeout:.0f} s (model={model}); "
                            "not retried, since a retry runs the whole generation again") from exc
                    # Only these two mean no generation ran and a later try can succeed.
                    error_type = getattr(exc, "type", None)
                    if error_type in ("busy", "upstream_unavailable"):
                        if attempt == 2:
                            # Final, so callers do not run these three tries again.
                            raise LLMNoRetryError(
                                f"tollfree still {error_type} after 3 tries (model={model}): {exc}") from exc
                        wait = _retry_after_seconds(exc) or 30 * (attempt + 1)
                        log.warning("tollfree %s, waiting %ds (attempt %d/3)...", error_type, wait, attempt + 1)
                        time.sleep(wait)
                        continue
                    raise
                err = str(exc).lower()
                if ("429" in err or "rate" in err or "timeout" in err or "timed out" in err) and attempt < 2:
                    wait = _retry_after_seconds(exc) or 30 * (attempt + 1)
                    log.warning("OpenAI rate limited/timeout, waiting %ds (attempt %d/3)...", wait, attempt + 1)
                    time.sleep(wait)
                    continue
                raise
        latency_ms = (time.monotonic() - t0) * 1000

        choice = response.choices[0]
        text = choice.message.content or ""

        # Track usage
        if response.usage:
            self.usage.record(
                model=model,
                input_t=response.usage.prompt_tokens or 0,
                output_t=response.usage.completion_tokens or 0,
                latency_ms=latency_ms,
            )

        # Auto-detect thinking models (GLM, o-series, gemma4) for future token scaling.
        # OpenAI uses 'reasoning_content', Ollama uses 'reasoning'.
        has_reasoning = (
            (hasattr(choice.message, "reasoning_content") and choice.message.reasoning_content)
            or (hasattr(choice.message, "reasoning") and choice.message.reasoning)
        )
        if has_reasoning and not self._is_thinking_model:
            log.info("Detected thinking model (%s), enabling token scaling.", model)
            self._is_thinking_model = True

        self.was_truncated = choice.finish_reason == "length"
        if self.was_truncated:
            log.warning("OpenAI response truncated (max_tokens=%d, model=%s). "
                        "Increase the token limit in config.yaml.", adjusted_tokens, model)
        # A refusal is a normal reply with no content; returning "" would hide it.
        if choice.finish_reason == "content_filter" or getattr(choice.message, "refusal", None):
            raise LLMNoRetryError(
                f"OpenAI-compatible provider declined the request (model={model}, "
                f"finish_reason={choice.finish_reason})")

        return text


def create_client(provider: str | None = None) -> LLMClient:
    """Create an LLM client from config.

    Args:
        provider: Override provider name. If None, uses config.LLM_PROVIDER.

    Supported providers: 'anthropic', 'gemini', 'openai', 'local', 'tollfree'.
    'local' is an alias for 'openai' with base_url pointing to a local endpoint
    (Ollama, LM Studio, vLLM, etc.). The API key is not required for local endpoints.
    'tollfree' is the local service that answers through subscription CLIs; it
    also uses the OpenAI client, and its key (TOLLFREE_API_KEY) is required.
    Choosing it or a paid provider is the owner's setting: nothing here switches
    from one to the other when a call fails.
    """
    import config

    provider = provider or config.LLM_PROVIDER

    # 'local' is an alias for 'openai' with a local base_url
    config_key = "openai" if provider == "local" else provider
    models = config.LLM_MODELS.get(provider, config.LLM_MODELS.get(config_key, {}))

    if not models:
        raise ValueError(f"No model config for provider '{provider}' in config.yaml")

    base_url = models.get("base_url") or None
    if provider == "tollfree" and not base_url:
        # Without it the OpenAI client would send the tollfree key to api.openai.com.
        raise ValueError("models.tollfree.base_url is empty in config.yaml (tollfree listens on "
                         "http://127.0.0.1:8096/v1)")
    is_local = provider == "local" or (
        provider != "tollfree"
        and base_url and any(base_url.startswith(p) for p in ("http://localhost", "http://127.0.0.1"))
    )

    api_key_env = config.get_llm_api_key_env(config_key)
    if api_key_env in config.LLM_DEFAULT_API_KEY_ENVS.values():
        api_key = getattr(config, api_key_env, os.environ.get(api_key_env, ""))
    else:
        api_key = os.environ.get(api_key_env, "")

    if not api_key:
        if is_local:
            # Local endpoints (Ollama, LM Studio, vLLM) don't need a real API key.
            api_key = "local"
        else:
            raise RuntimeError(f"{api_key_env} not set. Export it or add to .env.")

    if provider == "gemini":
        return GeminiClient(api_key=api_key, models=models)
    elif provider == "anthropic":
        return AnthropicClient(api_key=api_key, models=models)
    elif provider in ("openai", "local", "tollfree"):
        return OpenAIClient(api_key=api_key, models=models, base_url=base_url,
                            tollfree=provider == "tollfree")
    else:
        raise ValueError(f"Unknown LLM provider: {provider}. "
                         "Use 'anthropic', 'gemini', 'openai', 'local', or 'tollfree'.")
