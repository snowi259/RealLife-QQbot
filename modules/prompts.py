# -*- coding: utf-8 -*-
"""User-configurable prompt placeholders; see README for machine-readable contracts."""
import json

VANILLA_SYSTEM_PROMPT = '【待填写：Bot A 基础人格和语言风格】'

CHOCOLA_SYSTEM_PROMPT = '【待填写：Bot B 基础人格和语言风格】'

EMOTION_AXIS_RULES = '【待填写：情感数轴含义与判定规则】'

ADMIN_MODE_PROMPT = '【待填写：共享管理模式行为】'

FOLLOWUP_GUIDANCE_PROMPT = '【待填写：同轮第二位 Bot 接话说明】'

IMAGE_ONLY_USER_MESSAGE = '【待填写：仅图片消息的默认模型输入】'

GROUP_HISTORY_CONTEXT_PROMPT = '【待填写：群聊历史引用和身份边界】'

EMOTION_OUTPUT_PROTOCOL_PROMPT = '【待填写：严格回复函数及情感输出说明】'

PARTICIPATION_OUTPUT_PROMPT = '【待填写：可选参与 should_reply 字段含义】'

AUTONOMOUS_OUTPUT_PROMPT = '【待填写：自主聊天 continue_dialogue 和 next_speaker 字段含义】'

GROUP_CHAT_CONTEXT_PROMPT = '【待填写：普通群聊角色及回复边界】'

AUTONOMOUS_CHAT_CONTEXT_PROMPT = '【待填写：自主聊天角色及回复边界】'

PARTICIPATION_PROMPT = '【待填写：可选参与判断说明】'

SINGLE_SPEAKER_RETRY_PROMPT = '【待填写：结构或单人台词校验失败时的纠错】'

EMOTION_OUTPUT_REMINDER_PROMPT = '【待填写：本轮严格输出及情感字段提醒】'

AUTONOMOUS_OUTPUT_REMINDER_PROMPT = '【待填写：自主聊天字段输出提醒】'

PARTICIPATION_OUTPUT_REMINDER_PROMPT = '【待填写：可选参与字段输出提醒】'

MEMORY_SEMANTICS_PROMPT = '【待填写：记忆保真、主客体、来源与语义一致性规则】'

MEMORY_COMPRESSION_PROMPT = '【待填写：事件摘要综合和原子覆盖检查规则】'

MEMORY_EXTRACTION_PROMPT = '【待填写：事件和原子提取、更新、纠正、证据、日期及 JSON 输出协议】'

MEMORY_RETRY_PROMPT = '【待填写：记忆输出校验失败后的重新提取说明】'

MEMORY_INJECTION_PROMPT = '【待填写：事件摘要和原子事实引用、证据边界】'

LIFE_STATUS_PROMPT = '【待填写：实时生活状态数据的使用说明】'

WAKE_UP_PROMPT = '【待填写：真人明确唤醒后的状态和回复】'

BANTER_FALLBACK_TOPIC_TITLE = '【待填写：缺少话题时的备用标题】'

BANTER_FALLBACK_TOPIC_PROMPT = '【待填写：缺少话题时的备用引导】'

NAP_START_TASK_PROMPT = '【待填写：小睡前交流任务】'

NAP_WAKE_TASK_PROMPT = '【待填写：自然睡醒任务】'

AUTONOMOUS_MANUAL_TASK_PROMPT = '【待填写：手动触发交流任务】'

BEDTIME_TASK_PROMPT = '【待填写：夜间睡前交流任务】'

MORNING_TASK_PROMPT = '【待填写：早晨起床交流任务】'

AUTONOMOUS_AUTO_TASK_PROMPT = '【待填写：自动自主聊天任务】'

AUTONOMOUS_TASK_PROMPT = '【待填写：自主聊天话题与回复边界】'

AUTONOMOUS_LIFE_PROMPT = '【待填写：自主生活交流行为边界】'

AUTONOMOUS_HISTORY_PROMPT = '【待填写：需要历史的自主话题资料使用】'

AUTONOMOUS_END_PROMPT = '【待填写：自主结束意愿与双方参与约束】'

AUTONOMOUS_HANDOFF_PROMPT = '【待填写：自主发言交接与连续发言约束】'

NAP_LIFE_PROMPT = '【待填写：小睡生活事件的回复边界】'

NAP_WAKE_PROMPT = '【待填写：自然小睡醒来时的回复】'

NAP_PREPARE_PROMPT = '【待填写：小睡者第一句准备入睡】'

NAP_CLOSE_PROMPT = '【待填写：小睡者收尾准备入睡】'

NAP_PARTNER_PROMPT = '【待填写：同伴准备小睡时的回应】'

NAP_TURN_PROMPT = '【待填写：小睡交流轮次与输出要求】'

NAP_CALL_PARTNER_PROMPT = '【待填写：自主聊天开始时叫醒同伴】'

NAP_CALLED_PROMPT = '【待填写：被同伴叫醒时的回应】'

AUTONOMOUS_CONTINUATION_PROMPT = '【待填写：同一 Bot 连续发言时的衔接】'

MEMORY_TOPIC_TITLE = '【待填写：长期记忆来源话题标题】'

MEMORY_TOPIC_PROMPT = '【待填写：长期记忆来源的话题引导】'

CONTINUATION_TOPIC_TITLE = '【待填写：近期对话延续来源话题标题】'

CONTINUATION_TOPIC_PROMPT = '【待填写：近期对话延续来源的话题引导】'

FREE_TOPIC_TITLE = '【待填写：自由交流来源话题标题】'

FREE_TOPIC_PROMPT = '【待填写：自由交流来源的话题引导】'

NAP_START_TOPIC_TITLE = '【待填写：小睡前话题标题】'

NAP_WAKE_TOPIC_TITLE = '【待填写：小睡醒来话题标题】'

REPLY_FIELD_DESCRIPTION = '【待填写：严格函数 reply 字段说明】'

EMOTION_FIELD_DESCRIPTION = '【待填写：严格函数 emotion_score 字段说明】'

PARTICIPATION_FIELD_DESCRIPTION = '【待填写：严格函数 should_reply 字段说明】'

NEXT_SPEAKER_FIELD_DESCRIPTION = '【待填写：严格函数 next_speaker 字段说明】'

CONTINUE_FIELD_DESCRIPTION = '【待填写：严格函数 continue_dialogue 字段说明】'

REPLY_TOOL_DESCRIPTION = '【待填写：严格回复函数用途说明】'

SUMMARY_TOOL_DESCRIPTION = '【待填写：摘要综合函数用途说明】'

def _emotion_axis_context(score):
    return "\n\n" + EMOTION_AXIS_RULES + "\n上一轮情感数值：{:+d}".format(score)

def _build_followup_guidance(first_reply):
    if not first_reply:
        return ""
    return "\n\n" + FOLLOWUP_GUIDANCE_PROMPT + "\n" + json.dumps({"说话者": first_reply["bot_name"], "台词": first_reply["reply"]}, ensure_ascii=False)
