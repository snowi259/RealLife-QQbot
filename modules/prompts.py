# -*- coding: utf-8 -*-
"""Prompt placeholders for RealLife-QQbot.

Replace the descriptive strings below with your own model instructions.
The application logic and the machine-readable response protocol live elsewhere.
"""
import json


# ============================================================
# Character prompts
# ============================================================
VANILLA_SYSTEM_PROMPT = "【待填写：香子兰的基础人格、角色身份、语言风格、互动方式与回复边界提示词】"

CHOCOLA_SYSTEM_PROMPT = "【待填写：巧克力的基础人格、角色身份、语言风格、互动方式与回复边界提示词】"


# ============================================================
# Emotion prompts
# ============================================================
EMOTION_AXIS_RULES = "【待填写：情感数值的定义、判断依据、取值范围及变化约束提示词】"

EMOTION_RECOVERY_SYSTEM_PROMPT = "【待填写：情感标签缺失时，用于补取本轮情感数值的系统提示词】"

EMOTION_RECOVERY_CONTEXT_PROMPT = "【待填写：情感补取请求中角色设定、历史上下文和已生成回复的组织说明提示词】"

EMOTION_RECOVERY_OUTPUT_PROMPT = "【待填写：情感补取阶段的输出格式约束提示词；需与程序整数解析协议匹配】"


def _emotion_axis_context(score):
    return (
        "\n\n" + EMOTION_AXIS_RULES
        + "\n上一轮情感数值（程序数据）：{:+d}".format(score)
    )


# ============================================================
# Multi-Bot and group context prompts
# ============================================================
FOLLOWUP_GUIDANCE_PROMPT = "【待填写：同一轮双 Bot 回复中，第二位发言者承接第一位回复的提示词】"

GROUP_HISTORY_CONTEXT_PROMPT = "【待填写：群聊历史作为参考资料时的身份标注、引用边界及当前消息定位提示词】"

GROUP_CHAT_CONTEXT_PROMPT = "【待填写：群聊回复场景中的角色身份区分、历史上下文及单角色回复边界提示词】"

AUTONOMOUS_CHAT_CONTEXT_PROMPT = "【待填写：自主聊天场景中的任务定位、角色身份及单角色回复边界提示词】"

SINGLE_SPEAKER_RETRY_PROMPT = "【待填写：模型输出多人对白或角色串场时，纠正为单角色回复的提示词】"

EMOTION_OUTPUT_PROTOCOL_PROMPT = "【待填写：正常回复时的情感数值处理及隐藏标签输出提示词；程序要求标签格式为 <emotion_score>整数</emotion_score>】"

ADMIN_MODE_PROMPT = "【待填写：/admin 开启后追加的行为模式提示词】"


def _build_followup_guidance(first_reply):
    """Attach the user-defined follow-up prompt and the previous Bot reply as data."""
    if not first_reply:
        return ""
    return (
        "\n\n" + FOLLOWUP_GUIDANCE_PROMPT
        + "\n<previous_bot_reply>\n"
        + json.dumps(
            {"speaker": first_reply["bot_name"], "reply": first_reply["reply"]},
            ensure_ascii=False,
        )
        + "\n</previous_bot_reply>"
    )


# ============================================================
# Lifestyle prompts
# ============================================================
AUTONOMOUS_TASK_PROMPT = "【待填写：双 Bot 自主闲聊任务的说明及话题使用方式提示词】"

AUTONOMOUS_LIFE_PROMPT = "【待填写：没有真人发言时，Bot 自主生活互动的场景及行为边界提示词】"

AUTONOMOUS_CONTINUATION_PROMPT = "【待填写：同一 Bot 连续发言时，承接自己上一条台词的提示词】"

WAKE_UP_PROMPT = "【待填写：Bot 被主人从睡眠状态唤醒后，表现刚睡醒状态的提示词】"

IMAGE_ONLY_USER_MESSAGE = "【待填写：仅图片消息没有正文时，传递给模型的用户消息文本】"
