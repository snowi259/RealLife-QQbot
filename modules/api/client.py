"""DeepSeek API profiles; strict chat output is read from function arguments."""
from modules import prompts as p
import json
from modules.emotion import _valid_emotion_score

# The official models share the 1M context window. Legacy explicit names are
# not silently remapped; a retired alias may be rejected by the server.
CONTEXT_LIMITS = {name: 1048576 for name in (
    "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp", "deepseek-v4-pro",
)}
SUPPORTED_MODELS = frozenset((*CONTEXT_LIMITS, "deepseek-chat", "deepseek-reasoner"))
BASE_URL = "https://api.deepseek.com"
STRICT_BASE_URL = BASE_URL + "/beta"
REPLY_TOOL = "submit_character_reply"


def validate_model(model):
    if model not in SUPPORTED_MODELS:
        raise ValueError("仅支持 DeepSeek 模型；请将 MODEL / MEMORY_MODEL 改成 deepseek-flash 或 deepseek-v4-pro")


def make_payload(model, messages, temperature, max_tokens, thinking=False):
    validate_model(model)
    return dict(model=model, messages=messages, temperature=temperature,
                max_tokens=max_tokens, stream=False,
                thinking={"type": "enabled" if thinking else "disabled"})


def image_supported(model):
    return model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}


def reply_tool(autonomous=False, participation=False):
    properties = {
        "reply": {"type": "string", "description": p.REPLY_FIELD_DESCRIPTION},
        "emotion_score": {"type": "integer", "minimum": -100, "maximum": 100,
                          "description": p.EMOTION_FIELD_DESCRIPTION},
    }
    if participation:
        properties["should_reply"] = {"type": "boolean", "description": p.PARTICIPATION_FIELD_DESCRIPTION}
    if autonomous:
        properties["next_speaker"] = {"type": "string", "enum": ["self", "partner"], "description": p.NEXT_SPEAKER_FIELD_DESCRIPTION}
        properties["continue_dialogue"] = {
            "type": "boolean",
            "description": p.CONTINUE_FIELD_DESCRIPTION,
        }
    return {
        "type": "function",
        "function": {
            "name": REPLY_TOOL, "strict": True,
            "description": p.REPLY_TOOL_DESCRIPTION,
            "parameters": {"type": "object", "properties": properties,
                           "required": list(properties), "additionalProperties": False},
        },
    }


class StructuredReplyError(RuntimeError):
    """A completed, valid final dialogue object was not returned."""


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("重复 JSON 字段")
        obj[key] = value
    return obj


def parse_strict_arguments(choice, tool_name):
    """Read a single completed, named function call; reject duplicate JSON keys."""
    if not isinstance(choice, dict) or choice.get("finish_reason") != "tool_calls":
        raise StructuredReplyError("严格输出未正常完成")
    msg = choice.get("message")
    calls = msg.get("tool_calls") if isinstance(msg, dict) else None
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise StructuredReplyError("严格输出需要唯一一次回复函数调用")
    call = calls[0]
    function = call.get("function")
    if call.get("type") != "function" or not isinstance(function, dict) or function.get("name") != tool_name:
        raise StructuredReplyError("严格输出函数名或类型无效")
    raw = function.get("arguments")
    if not isinstance(raw, str):
        raise StructuredReplyError("严格输出参数不是 JSON 字符串")
    try:
        result = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, TypeError) as exc:
        raise StructuredReplyError("严格输出 JSON 无效") from exc
    if not isinstance(result, dict):
        raise StructuredReplyError("严格输出参数必须为 JSON 对象")
    return result


def parse_structured_reply(choice, autonomous=False, participation=False):
    """Fail closed: never send raw JSON, malformed arguments or an incomplete reply."""
    result = parse_strict_arguments(choice, REPLY_TOOL)
    required = {"reply", "emotion_score"}
    if autonomous:
        required.update(("continue_dialogue", "next_speaker"))
    if participation:
        required.add("should_reply")
    if not isinstance(result, dict) or set(result) != required:
        raise StructuredReplyError("严格输出字段缺失或包含额外字段")
    reply = result["reply"]
    if participation and type(result["should_reply"]) is not bool:
        raise StructuredReplyError("严格输出参与意愿不是布尔值")
    silent = participation and result["should_reply"] is False
    if silent:
        if not isinstance(reply, str) or reply.strip():
            raise StructuredReplyError("不参与时 reply 必须为空")
    elif (not isinstance(reply, str) or not reply.strip() or reply.strip().lstrip("+-−＋－").isdigit()):
        raise StructuredReplyError("严格输出没有有效角色台词")
    if not _valid_emotion_score(result["emotion_score"]):
        raise StructuredReplyError("严格输出情感数值无效")
    if autonomous and type(result["continue_dialogue"]) is not bool:
        raise StructuredReplyError("严格输出继续意愿不是布尔值")
    if autonomous and result["next_speaker"] not in ("self", "partner"):
        raise StructuredReplyError("严格输出下一位发言者无效")
    result["reply"] = reply.strip()
    return result
