# -*- coding: utf-8 -*-
"""Descriptive placeholders only. Fill all strings before use; see README for protocols."""
import json

VANILLA_SYSTEM_PROMPT = "【待填写：Bot A 基础人格、身份、语言风格和互动边界】"
CHOCOLA_SYSTEM_PROMPT = "【待填写：Bot B 基础人格、身份、语言风格和互动边界】"
EMOTION_AXIS_RULES = "【待填写：情感数轴含义、判断规则和数值变化约束】"
ADMIN_MODE_PROMPT = "【待填写：共享管理模式开启时的行为设定】"
FOLLOWUP_GUIDANCE_PROMPT = "【待填写：双 Bot 同轮第二位发言者的接话规则】"
GROUP_HISTORY_CONTEXT_PROMPT = "【待填写：群聊历史引用、身份标注和当前消息定位】"
GROUP_CHAT_CONTEXT_PROMPT = "【待填写：普通群聊身份区分和回复边界】"
AUTONOMOUS_CHAT_CONTEXT_PROMPT = "【待填写：自主聊天身份区分和任务边界】"
SINGLE_SPEAKER_RETRY_PROMPT = "【待填写：多人对白或空回复时的单角色纠正】"
EMOTION_OUTPUT_PROTOCOL_PROMPT = "【待填写：正常回复的情感输出协议说明（参阅 README）】"
EMOTION_OUTPUT_REMINDER_PROMPT = "【待填写：本轮情感标签输出提醒】"
EMOTION_RECOVERY_SYSTEM_PROMPT = "【待填写：独立情感补取的任务与证据使用说明】"
EMOTION_RECOVERY_OUTPUT_PROMPT = "【待填写：情感补取的整数输出格式说明】"
IMAGE_ONLY_USER_MESSAGE = "【待填写：只有图片时的默认模型输入】"
WAKE_UP_PROMPT = "【待填写：明确唤醒后的临时生活状态】"
AUTONOMOUS_MANUAL_TASK_PROMPT = "【待填写：手动触发自主对话的任务说明】"
AUTONOMOUS_AUTO_TASK_PROMPT = "【待填写：自动触发自主对话的任务说明】"
AUTONOMOUS_TASK_PROMPT = "【待填写：自主聊天话题及行为边界】"
AUTONOMOUS_LIFE_PROMPT = "【待填写：自主聊天生活场景及互动边界】"
AUTONOMOUS_HISTORY_PROMPT = "【待填写：需要参考历史的自主话题附加说明】"
AUTONOMOUS_CONTINUATION_PROMPT = "【待填写：同一 Bot 连续发言的衔接规则】"
BANTER_FALLBACK_TOPIC_TITLE = "【待填写：未提供话题标题时的备用标题】"
BANTER_FALLBACK_TOPIC_PROMPT = "【待填写：未提供话题引导时的备用提示词】"
MEMORY_EXTRACTION_PROMPT = "【待填写：长期记忆提取、连续摘要、证据引用、冲突纠正、合并删除、事件日期及 JSON 输出协议说明（参阅 README）】"
MEMORY_INJECTION_PROMPT = "【待填写：长期记忆引用、当前证据优先、争议和待审核状态、日期与真实性边界说明】"


def _emotion_axis_context(score):
    return ("\n\n" + EMOTION_AXIS_RULES + "\n"
            + "你的上一轮情感数值是：{:+d}。".format(score))

def _build_followup_guidance(first_reply):
    if not first_reply:
        return ""
    return ("\n\n" + FOLLOWUP_GUIDANCE_PROMPT + "\n"
            + json.dumps({"说话者": first_reply["bot_name"], "台词": first_reply["reply"]}, ensure_ascii=False))
