"""Where each AI provider lives. Every one speaks the OpenAI-compatible chat API, so one client fits all.

Sarthi talks to providers with plain ``httpx`` instead of a multi-provider SDK: fewer dependencies in a tool
that holds resumes and API keys. Users list models as ``"<provider>/<model>"`` in the order to try them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from pydantic import SecretStr

from sarthi.config import Settings

log = logging.getLogger(__name__)

FREE_PROVIDERS = frozenset({"ollama"})
"""Run on the user's own machine: no API key, one request at a time."""
PAID_PROVIDERS = frozenset({"openai", "anthropic", "deepseek", "mistral"})
"""Bill per token: only these count against the daily token budget (Gemini and Groq free tiers, OpenRouter's
":free" models and local models cost nothing, so matching on them never blocks paid writing)."""
# Extra request fields per provider. DeepSeek's models think by default, billed as output (13x the output
# for one tailored line, measured 2026-11-26); Sarthi's structured answers need no thinking.
PROVIDER_OPTIONS: dict[str, dict[str, object]] = {"deepseek": {"thinking": {"type": "disabled"}}}


@dataclass(frozen=True, slots=True)
class _Preset:
    base_url: str
    key_setting: str | None  # Settings field holding the API key; None when no key is needed


PRESETS: dict[str, _Preset] = {
    "ollama": _Preset("", None),  # base URL comes from settings.ollama_url
    "gemini": _Preset("https://generativelanguage.googleapis.com/v1beta/openai", "gemini_api_key"),
    "openai": _Preset("https://api.openai.com/v1", "openai_api_key"),
    "anthropic": _Preset("https://api.anthropic.com/v1", "anthropic_api_key"),
    "groq": _Preset("https://api.groq.com/openai/v1", "groq_api_key"),
    "openrouter": _Preset("https://openrouter.ai/api/v1", "openrouter_api_key"),
    "deepseek": _Preset("https://api.deepseek.com/v1", "deepseek_api_key"),
    "mistral": _Preset("https://api.mistral.ai/v1", "mistral_api_key"),
}


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One model at one provider."""

    provider: str
    model: str
    base_url: str
    api_key: SecretStr | None

    @property
    def label(self) -> str:
        """``provider/model``, safe to log (never includes the key)."""
        return f"{self.provider}/{self.model}"

    @property
    def free(self) -> bool:
        """True for local providers that cost nothing."""
        return self.provider in FREE_PROVIDERS

    @property
    def paid(self) -> bool:
        """True for providers that bill per token (the daily token budget applies to these only)."""
        return self.provider in PAID_PROVIDERS


async def local_models_available(base_url: str, models: set[str]) -> bool:
    """Check Ollama's model list without loading a model or sending candidate data."""
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            response = await client.get(base_url.rstrip("/") + "/models")
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError):
        return False
    listed = data.get("data") if isinstance(data, dict) else None
    if not isinstance(listed, list):
        return False
    wanted = {model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest" for model in models}
    return any(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and (item["id"] in models or item["id"] in wanted)
        for item in listed
    )


def resolve(names: list[str], settings: Settings) -> list[Endpoint]:
    """Turn ``"<provider>/<model>"`` names into endpoints, skipping (with a warning) any that cannot work.

    A model whose provider has no key is expected (the example lists every free provider, the user adds one
    key): that is only a note while another model works, and a warning when none does.
    """
    endpoints: list[Endpoint] = []
    keyless: list[str] = []
    for name in names:
        provider, slash, model = name.strip().partition("/")
        preset = PRESETS.get(provider.lower())
        if not slash or not model or preset is None:
            log.warning(
                "AI model %r skipped: use <provider>/<model> with one of %s", name, ", ".join(PRESETS)
            )
            continue
        key: SecretStr | None = getattr(settings, preset.key_setting) if preset.key_setting else None
        if preset.key_setting and key is None:
            keyless.append(f"{name} (SARTHI_{preset.key_setting.upper()} is not set)")
            continue
        base_url = settings.ollama_url if provider.lower() == "ollama" else preset.base_url
        endpoints.append(Endpoint(provider.lower(), model, base_url.rstrip("/"), key))
    if keyless:
        level = logging.INFO if endpoints else logging.WARNING
        log.log(level, "AI model(s) skipped, no key: %s", "; ".join(keyless))
    return endpoints
