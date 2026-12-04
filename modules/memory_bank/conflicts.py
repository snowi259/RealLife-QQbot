"""Conservative event updates. Model suggestions are not authority to overwrite facts."""
import json
import re
from modules.memory_bank.retrieval import terms

EVENT_CATEGORIES = ('promise','event','unfinished')
CONTINUATION_CATEGORIES = {'event','experience','relationship','roleplay','unfinished'}
# Temporal or explicit backward references only; generic outcome verbs are not links.
CONTINUATION = re.compile(r'后来|后续|之后|接着|随后|当时|那件事|那次|上次|此前|又提起|又说起')
# Without a repeated event anchor, require an explicit reference or an elliptical
# continuation (e.g. 后来她们终于承认了), not a standalone new action.
EVENT_REFERENCE = re.compile(r'那件事|那次|上次|此前|(?:后来|之后|接着|随后|当时)[，,、\s]*(?:她们|他们|她|他|两人|双方|你们|我们)?(?:终于|也|才|又|就|还|都|已经|仍然|还是)*\s*(?:承认了|解释了|同意了|和好了|道歉了|解决了|结束了|取消了|完成了)(?:[。！？，,!?\s]|$)')
UNCERTAIN = re.compile(r'可能|也许|大概|恐怕|猜|说不定|会不会|是不是|要是|如果|假如|不一定|未必|似乎|还没|尚未|没有|没去|没取消|不能确定|不是|不要|别取消|并未|不想取消|不必取消|听说|听到|转述|[?？「」“”]|吗[。！!喵\s]*$')
OUTCOMES = {
    'cancelled': re.compile(r'取消了|取消吧|决定取消|不去了|不去啦|改天再去|计划取消|取消(?:这次|这项|这个)?(?:行程|约定|计划)'),
    'completed': re.compile(r'已经.{0,18}(?:完成|去过|做完|结束|办完|参观过)|(?:完成|做完|办完|去过|参观完)了|(?:刚|今天|昨天)(?:刚)?去了'),
}


def related_candidates(db, records, limit=5, previous_summary=''):
    """Retrieve bounded old-memory candidates from this batch and its prior summary.

    Current-batch overlap ranks first; the previous summary can fill the remaining
    slots with ongoing event memories when the new batch refers to them indirectly.
    The model still decides whether a candidate is truly the same event.
    """
    text=' '.join(row['content'] for row in records)
    current_terms=terms(text)[:160]
    summary_terms=terms(previous_summary)[:100] if previous_summary and CONTINUATION.search(text) else []
    if not current_terms and not summary_terms:
        return []

    candidates={}

    def collect(query_terms, channel):
        if not query_terms:
            return
        marks=','.join('?' for _ in query_terms)
        category_filter = " AND m.category IN ('event','experience','relationship','roleplay','unfinished')" if channel=='summary' else ''
        rows=db.execute(f'''SELECT m.*,COUNT(DISTINCT t.term) AS matches FROM memory_terms t
            JOIN memories m ON m.id=t.memory_id
            WHERE t.term IN ({marks}) AND m.status IN ('active','review'){category_filter}
            GROUP BY m.id ORDER BY matches DESC,m.importance DESC,m.updated_at DESC LIMIT 80''',query_terms).fetchall()
        for row in rows:
            mid=row['id']
            entry=candidates.setdefault(mid,{'row':row,'current_matches':0,'summary_matches':0})
            entry['current_matches' if channel=='current' else 'summary_matches']=row['matches']

    collect(current_terms,'current')
    collect(summary_terms,'summary')

    ranked=[]
    for mid,entry in candidates.items():
        row=entry['row']
        current_matches=entry['current_matches']
        summary_matches=entry['summary_matches']
        exact_keyword=any(
            terms(k) and k.lower() in text.lower()
            for k in json.loads(row['keywords']) if isinstance(k,str) and len(k.strip())>=2
        )
        # Preserve the original two-term/exact-keyword gate for current evidence.
        # Summary-only candidates are limited to event-like memories and require
        # at least two indexed term matches; they are merely offered to the model.
        if current_matches<2 and not exact_keyword and summary_matches<2:
            continue
        score=current_matches*2.0+summary_matches+(3.0 if exact_keyword else 0.0)+row['importance']*0.05
        ranked.append((score,current_matches,summary_matches,row))

    ranked.sort(key=lambda x:(x[0],x[1],x[2],x[3]['importance'],x[3]['updated_at'],x[3]['id']),reverse=True)
    result=[]
    for _,_,_,row in ranked[:limit]:
        meta=db.execute('SELECT event_date,evidence_type FROM memory_temporal WHERE memory_id=?',(row['id'],)).fetchone()
        result.append(dict(id=row['id'],status=row['status'],category=row['category'],scope=row['scope'],participants=json.loads(row['participants']),importance=row['importance'],content=row['content'],event_status=row['event_status'],keywords=json.loads(row['keywords'])[:6],event_date=meta['event_date'] if meta else None,evidence_type=meta['evidence_type'] if meta else 'unknown'))
    return result


def topical(old, item, evidence):
    # Exact stored substantive term in both the new evidence and new content.
    keys=[k for k in json.loads(old['keywords']) if isinstance(k,str) and len(k.strip())>=2 and terms(k)]
    return any(k in item['content'] and any(k in e['content'] for e in evidence) for k in keys)


def same_event_continuation(old, item, evidence):
    """Allow a clearly signalled later fragment to extend an existing event.

    The model must propose same_event and carry the old event anchor into the
    merged content. Current evidence must also contain an explicit continuation
    cue; topic similarity alone is never enough.
    """
    if item.get('relation')!='same_event' or old['category'] not in CONTINUATION_CATEGORIES:
        return False
    keys=[k for k in json.loads(old['keywords']) if isinstance(k,str) and len(k.strip())>=2 and terms(k)]
    if not keys:
        keys=terms(old['content'])
    if not any(k in item.get('content','') for k in keys):
        return False
    evidence_text=' '.join(e.get('content','') for e in evidence)
    return bool(CONTINUATION.search(evidence_text) and (topical(old,item,evidence) or EVENT_REFERENCE.search(evidence_text)))


def confirmed_outcome(old, item, evidence, old_date):
    target=item['event_status']; pattern=OUTCOMES.get(target)
    if not pattern or old['category'] not in EVENT_CATEGORIES or item['category'] not in EVENT_CATEGORIES: return False
    if old['event_status'] not in ('pending','ongoing','unspecified'): return False
    if item.get('evidence_type')!='direct_statement': return False
    if old_date and item.get('event_date') and old_date!=item['event_date']: return False
    # If either date is missing, only a unique exact topical pending event may be updated (checked by caller).
    keys=[k for k in json.loads(old['keywords']) if isinstance(k,str) and len(k.strip())>=2 and terms(k)]
    return any(e['role']=='user' and not UNCERTAIN.search(e['content']) and any(pattern.search(clause) and any(k in clause and k in item['content'] for k in keys) for clause in re.split(r'[，,。；;！!\n]',e['content'])) for e in evidence)


def topical_events(db,item,evidence):
    q=terms(item['content'])[:160]
    if not q: return [], False
    marks=','.join('?' for _ in q)
    rows=db.execute(f"""SELECT m.* FROM memory_terms t JOIN memories m ON m.id=t.memory_id
        WHERE t.term IN ({marks}) AND m.status='active' AND m.category IN ('promise','event','unfinished')
        AND m.event_status IN ('pending','ongoing','unspecified') GROUP BY m.id ORDER BY COUNT(*) DESC,m.id DESC LIMIT 81""",q).fetchall()
    return [r for r in rows if topical(r,item,evidence)],len(rows)>80


# Only explicit human requests can delete a live record; topical evidence is required.
FORGET = re.compile(r'(?:^|[，。！；,;!])\s*(?:请|帮我|麻烦你|你)?\s*(?:忘掉|忘记|删除|清除)|(?:请|帮我|麻烦你|你|把).{0,35}(?:忘掉|忘记|删除|清除)|不(?:需要|用|必)再记(?:住|忆)|不要再记(?:住|忆)|别再记(?:住|忆)')
CORRECT = re.compile(r'说错|记错|纠正|更正|不是|而是|其实|改成|改为|现在|不再|已经不|没答应|没有答应|没承诺|没有承诺|不可能答应|都没让|从没')

def explicit_forget(old, evidence):
    keys=[k.lower() for k in json.loads(old['keywords']) if isinstance(k,str) and terms(k)]
    return any(e['role']=='user' and FORGET.search(e['content']) and not re.search(r'[?？]|如果|假如|是否|能不能|可能|不要删除|别删除|不要忘记|别忘记|不能忘记|不要忘掉|别忘掉|不能删除|不需要删除|不用删除|不必删除|不要清除|别清除|不能清除|不需要清除|不用清除|不必清除|不要忘了|别忘了|我忘记|我忘掉|我删除|我清除|[「」“”]|不想删除|不想清除|不想忘记',e['content']) and any(k in e['content'].lower() for k in keys) for e in evidence)

def compatible_update(old,item,evidence,old_date):
    if old['category']!=item['category'] or old['scope']!=item['scope']:
        return False
    # A continuation may not repeat the old anchor in the new messages (for
    # example, "后来她们终于承认了"). Accept it only when the model explicitly
    # links the same event, preserves an old anchor in merged content, and the
    # new evidence contains a continuation cue.
    if not topical(old,item,evidence) and not same_event_continuation(old,item,evidence):
        return False
    if old_date and item.get('event_date') and old_date!=item['event_date']: return False
    if item.get('evidence_type')=='speculation': return False
    if old['scope']=='reported' and item.get('evidence_type')!='direct_statement': return False
    subjects=('主人','香子兰','巧克力')
    old_subjects={n for n in subjects if n in old['content']}
    new_subjects={n for n in subjects if n in item['content']}
    if old_subjects and new_subjects and not old_subjects.intersection(new_subjects): return False
    # A later batch may contain only a subset of speakers, or only the owner
    # referring to an autonomous character event. Require overlap in either the
    # recorded participants or the explicitly preserved event subjects.
    if old['scope']!='reported':
        old_participants=set(json.loads(old['participants']))
        new_participants=set(item['participants'])
        participant_overlap=bool(old_participants.intersection(new_participants))
        subject_overlap=bool(old_subjects.intersection(new_subjects))
        if old_participants and new_participants and not (participant_overlap or subject_overlap):
            return False
    if item.get('relation')=='correction':
        return item.get('evidence_type')=='direct_statement' and any(
            e['role']=='user' and any(old['status']!='review' or m.group()!='现在' for m in CORRECT.finditer(e['content']))
            and not re.search(r'[?？]|如果|假如|可能|也许',e['content']) for e in evidence)
    if item.get('relation')!='same_event': return False
    if old['category'] in EVENT_CATEGORIES and item['event_status'] not in ('unspecified',old['event_status']):
        return confirmed_outcome(old,item,evidence,old_date)
    # Separate experiences can be joined without repeating their original
    # keywords only through the explicit continuation path above. Otherwise
    # retain the existing date-based protection for distinct experiences.
    if old['category'] in ('experience','event','roleplay') and old['content']!=item['content']:
        return bool((old_date and old_date==item.get('event_date')) or same_event_continuation(old,item,evidence))
    return True

