# -*- coding: utf-8 -*-
"""开源版提示词模板：以下字符串仅说明用途，不含原版提示词。
替换方括号内的说明为自定义内容，保留动态数据及必要的协议字段。
"""
import json

VANILLA_SYSTEM_PROMPT = "【待填写：Bot A 的基础人格与对话风格提示词】"
CHOCOLA_SYSTEM_PROMPT = "【待填写：Bot B 的基础人格与对话风格提示词】"
EMOTION_AXIS_RULES = "【待填写：情感数轴的判定及变化规则提示词】"
ADMIN_MODE_PROMPT = "【待填写：共享 /admin 模式启用时追加的行为提示词】"

GROUP_HISTORY_PROMPT = "【待填写：群聊历史引用数据的解释提示词】"
GROUP_REPLY_PROMPT = "【待填写：普通群聊中当前角色及回复边界的提示词】\n当前角色：{bot_name}"
GROUP_BANTER_PROMPT = "【待填写：自主聊天中当前角色及回复边界的提示词】\n当前角色：{bot_name}"
FOLLOWUP_PROMPT = "【待填写：另一位 Bot 已发言时的接话提示词】"
SINGLE_VOICE_RETRY_PROMPT = "【待填写：检测到多人对白或空台词后的重试提示词】"
EMOTION_OUTPUT_PROMPT = "【待填写：正常回复及情感元数据输出格式的提示词】"
EMOTION_RECOVERY_PROMPT = "【待填写：独立补取情感数值的系统提示词】\n当前角色：{bot_name}"
EMOTION_RECOVERY_OUTPUT_PROMPT = "【待填写：独立补取情感数值的用户侧输出格式提示词】"
IMAGE_ONLY_PROMPT = "【待填写：无文字、仅图片时的默认用户侧提示词】"
JUST_WOKE_PROMPT = "【待填写：Bot 被明确唤醒后的临时状态提示词】"

BANTER_FALLBACK_TOPIC_TITLE = "【待填写：无选定话题标题时的默认标题】"
BANTER_FALLBACK_TOPIC_PROMPT = "【待填写：无选定话题引导时的默认提示词】"
BANTER_TASK_PROMPT = "【待填写：自主聊天任务的用户侧提示词】"
BANTER_LIFE_PROMPT = "【待填写：自主聊天临时生活状态与互动边界的提示词】"
BANTER_HISTORY_PROMPT = "【待填写：需要参考历史的话题的附加提示词】"
BANTER_SAME_SPEAKER_PROMPT = "【待填写：上一条为当前 Bot 自己发言时的连续发言提示词】"


def _emotion_axis_context(score):
    return "\n\n" + EMOTION_AXIS_RULES + "\n上一轮情感数值：{:+d}".format(score)


def _build_followup_guidance(first_reply):
    if not first_reply:
        return ""
    return ("\n\n" + FOLLOWUP_PROMPT + "\n上一位发言："
            + json.dumps({"说话者": first_reply["bot_name"], "台词": first_reply["reply"]}, ensure_ascii=False))
