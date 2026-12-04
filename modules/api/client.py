"""OpenAI-compatible request profiles. Never change a requested model silently."""
from urllib.parse import urlparse

QWEN_MODELS = {"qwen-plus-character", "qwen-flash-character", "qwen-flash-character-2026-02-26"}
CONTEXT_LIMITS = {"qwen-plus-character": 32768, "qwen-flash-character": 8192,
                  "qwen-flash-character-2026-02-26": 262144, "deepseek-flash": 1048576}


def provider_for(model, base_url, configured="auto"):
    host = (urlparse(base_url).hostname or "").lower()
    family = "dashscope" if model in QWEN_MODELS or model.startswith("qwen-") else "deepseek" if model.startswith("deepseek-") else None
    host_family = "dashscope" if host.endswith(".aliyuncs.com") or host == "aliyuncs.com" else "deepseek" if host == "api.deepseek.com" else None
    if configured not in ("auto", "deepseek", "dashscope", "openai"):
        raise ValueError("API_PROVIDER 应为 auto/deepseek/dashscope/openai")
    chosen = (family or host_family or "openai") if configured == "auto" else configured
    if host_family and ((family and family != host_family) or chosen not in (host_family, "openai")):
        raise ValueError("模型与 API 服务商地址不匹配，请检查 API_BASE_URL / MODEL")
    if family and chosen not in (family, "openai"):
        raise ValueError("API_PROVIDER 与模型不匹配")
    return chosen


def make_payload(model, messages, temperature, max_tokens, thinking, provider):
    payload = dict(model=model, messages=messages, temperature=temperature,
                   max_tokens=max_tokens, stream=False)
    if provider == "deepseek":
        # Preserve the old DeepSeek request extension; legacy name is not remapped.
        payload["thinking"] = {"type": "enabled" if thinking else "disabled"}
        if thinking and model == "deepseek-flash":
            payload["temperature"] = max(.95, min(1., temperature))
    elif provider == "dashscope":
        payload["temperature"] = min(1.99, max(0., temperature))
    return payload


def image_supported(model):
    # Current DeepSeek Flash supports multimodal. Known text models must never receive image_url.
    return model not in QWEN_MODELS and model != "deepseek-chat"
