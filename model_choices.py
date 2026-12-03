"""Model IDs and effort values shared by the room UI, queue and CLI adapters."""

GPT_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS = {
    "GPT": {
        "gpt-6.2-sol": ("GPT-6.2 Sol", GPT_EFFORTS),
        "gpt-6.2-astra": ("GPT-6.2 Astra", GPT_EFFORTS),
        "gpt-6.1-terra": ("GPT-6.1 Terra", GPT_EFFORTS),
        "gpt-6-luna": ("GPT-6 Luna", GPT_EFFORTS[:-1]),
    },
    "Claude": {
        "claude-opus-5-5": ("Claude Opus 5.5", CLAUDE_EFFORTS),
        "claude-sonnet-5-5": ("Claude Sonnet 5.5", CLAUDE_EFFORTS),
        "claude-haiku-5-5": ("Claude Haiku 5.5", CLAUDE_EFFORTS),
    },
}
DEFAULTS = {"GPT": ("gpt-6.2-sol", "high"), "Claude": ("claude-opus-5-5", "medium")}


def validate_choice(provider, model_id, effort):
    if provider not in MODELS:
        raise ValueError("알 수 없는 모델 제공자입니다.")
    model_id = DEFAULTS[provider][0] if model_id is None else model_id
    effort = DEFAULTS[provider][1] if effort is None else effort
    if not isinstance(model_id, str) or model_id not in MODELS[provider]:
        raise ValueError(f"{provider}에서 선택할 수 없는 모델입니다. {model_id}")
    if effort not in MODELS[provider][model_id][1]:
        raise ValueError(f"{model_id}에서 선택할 수 없는 추론 강도입니다. {effort}")
    return model_id, effort
