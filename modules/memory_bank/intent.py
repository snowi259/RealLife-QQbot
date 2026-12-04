"""Conservative recall routing. No inferred dates or model calls."""
import re
from dataclasses import dataclass

@dataclass(frozen=True)
class RecallIntent:
    categories: tuple = ()
    sources: tuple = ()
    states: tuple = ()
    subject: str = ''
    broad: bool = False
    contextual: bool = False
    time_requested: bool = False

    @property
    def active(self):
        return bool(self.categories or self.sources or self.states)

QUESTION = re.compile(r'什么|啥|有何|有没有|哪些|哪[里儿个件次]|怎么|如何|多少|几[件个次]|[吗么呢？?]|来着|记得|回忆|忘了|想起')
PAST = re.compile(r'之前|以前|过去|上次|曾经|当时|刚才|昨天|前天|那天|记得|回忆|说过|聊过|做过|答应过|来着|忘了|想起')
POINTER = re.compile(r'那件|这件|那次|这次|那里|那儿|那个|这个|它|那时候|后来|接着|然后呢|还有呢|说到哪|上次那个')
TIME = re.compile(r'今天|昨天|前天|明天|后天|上[个一]?[周月星期]|去年|今年|刚才|今[早晚]|上午|下午|昨晚')
# Strip only common question scaffolding. Remaining concrete words prevent broad category fallback.
SCAFFOLD = re.compile(r'香子兰|巧克力|主人|我们俩|你们俩|我俩|你俩|咱们|你们|我们|两只猫娘|两人|二人|我|你|她们|她|还记得|记不记得|记得|回忆|想起|忘了|之前|以前|过去|曾经|上次|当时|刚才|昨天|前天|那天|今天|明天|后天|昨晚|今晚|上午|下午|上个月|上周|说过|说好|约好|答应过|答应|承诺|约定|计划|安排|商量过|商量|聊过|聊了|聊天|聊|私下|背着|趁|不在的时候|不在时|不在|时候|发生过|发生|经历过|经历|一起|共同|做过|做了|做|喜欢|爱吃|讨厌|害怕|怕|偏好|习惯|经常|平时|总是|关系|尚未|还没|没做完|没完成|未完成|完成|取消|后来|怎么样|怎么|什么|啥|有何|些|哪些|哪件|哪个|哪里|哪儿|干什么|干|事情|事|活动|来着|了|过|的|是|有|都|还|曾|在|吗|么|呢|吧|呀|啊|喵|[\s\W_]+')

def residual_text(query):
    query = re.sub(r'^[\s额呃嗯哦喔唔]+', '', query)
    return SCAFFOLD.sub('',POINTER.sub('',query)).strip('那这又可就但也给跟和与把从向让对要去想能会将')


def detect(query):
    q = query.strip()
    question = bool(QUESTION.search(q))
    past = bool(PAST.search(q))
    contextual = question and bool(POINTER.search(q))
    timed = bool(TIME.search(q))
    categories, sources, states, subject = (), (), (), ''
    plan_question = False
    if question:
        if re.search(r'私下|背着我|趁我不在|我不在|两[人只].{0,8}(聊|商量)|(?:你们|你俩).{0,10}(聊|商量)',q) and (past or timed or re.search(r'私下|背着|不在|聊了|商量了',q)):
            sources = ('autonomous_dialogue',) # Mixed episodes cannot establish absence of the owner.
        # An explicit question about existing plans does not need a past-time word.
        plan_question = bool(re.search(r'(?:有什么|有啥|有哪些|有何)(?:计划|安排)|(?:计划|安排)(?:是|有)?(?:什么|啥|哪些)|(?:有没有|还有|有)(?:计划|安排)(?:吗|么|呢|[？?]|$)', q))
        if re.search(r'答应|说好|约好|承诺|约定|安排|计划',q) and (past or timed or plan_question or re.search(r'答应|说好|约好|承诺|约定',q)):
            categories = ('promise',)
            if (plan_question and not past) or re.search(r'明天|后天|还没|没完成|没做|待办',q): states = ('pending','ongoing','unspecified')
        elif re.search(r'没做完|没做|没完成|未完成|尚未|待办|还有什么.{0,5}做',q):
            categories = ('unfinished','promise','event')
            states = ('pending','ongoing')
        elif past and re.search(r'喜欢|爱吃|讨厌|害怕|怕|偏好',q):
            categories = ('preference',)
        elif past and re.search(r'经常|平时|总是|习惯',q):
            categories = ('habit',)
        elif (past or timed) and not sources and re.search(r'一起|做过|经历|发生|故事|做了',q):
            categories = ('experience','event','roleplay')
            if '我们' in q and '你们' not in q: subject='owner_participant'
        elif past and re.search(r'关系',q):
            categories = ('relationship',)
        if categories in (('preference',),('habit',),('promise',)):
            # Content subject, not merely who uttered the evidence.
            match = re.search(r'(香子兰|巧克力|主人|我|你)(?:之前|以前|曾经|上次|刚才|平时|经常|到底|还|说过|说|最|是|都|有没有|有){0,4}(?:喜欢|爱吃|讨厌|害怕|怕|答应|习惯|承诺|约好|提议)',q)
            if match: subject = {'我':'主人','你':'self'}.get(match[1],match[1])
    residual = residual_text(q)
    if plan_question:
        residual = re.sub(r'^(?:接下来|之后|近期|最近|没有|没)+', '', residual)
    broad = bool(categories or sources or states) and len(residual) < 2 and not contextual
    return RecallIntent(categories,sources,states,subject,broad,contextual,timed)
