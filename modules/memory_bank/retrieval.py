import re
import json
import time


STOP_TERMS = {'主人','香子','子兰','巧克','克力','当前','对话','你们','我们','现在','这个','那个','什么','今天','昨天','明天','知道','觉得','还是','可以','怎么','一起','时候','一下','真的','记得','上次','之前','喜欢','事情','一个','已经'}


def terms(text):
    result = set()
    for part in re.findall(r'[\u3400-\u9fff]+|[a-zA-Z0-9_]+', text.lower()):
        if re.fullmatch(r'[\u3400-\u9fff]+', part):
            result.update(part[i:i+2] for i in range(len(part)-1))
        elif len(part) >= 2:
            result.add(part[:64])
    return sorted(result - STOP_TERMS)


def retrieve(db, query, actor, limit):
    # The inverted index bounds retrieval work as the database grows.
    q = terms(query)[:160]
    if not q:
        return []
    placeholders = ','.join('?' for _ in q)
    rows = db.execute(f'''SELECT m.*, COUNT(*) AS matches FROM memory_terms t
        JOIN memories m ON m.id=t.memory_id WHERE t.term IN ({placeholders})
        AND m.status='active' GROUP BY m.id ORDER BY matches DESC,m.importance DESC,m.updated_at DESC LIMIT 80''', q).fetchall()
    # Generic single-bigram overlap is insufficient. A single match can still
    # be useful when the user explicitly names a stored, non-generic keyword.
    query_lower = query.lower()
    qset = set(q)
    now = time.time()
    candidates = []
    for row in rows:
        keys = json.loads(row['keywords'])
        exact = False
        for key in keys:
            key = key.strip().lower()
            key_terms = set(terms(key))
            if not key_terms or not key_terms <= qset:
                continue
            if re.fullmatch(r'[a-z0-9_]+', key):
                exact = bool(re.search(r'(?<![a-z0-9_])'+re.escape(key)+r'(?![a-z0-9_])', query_lower))
            else:
                exact = key in query_lower
            if exact:
                break
        if row['matches'] < 2 and not exact:
            continue
        r = min(1., row['matches'] / max(2, min(len(q), 8)))
        if exact:
            r = max(.5, r)
        age = max(0., now-row['updated_at'])
        score = .65*r + .20*row['importance']/5 + .10/(1+age/2592000) + .05*(actor in json.loads(row['participants']))
        candidates.append((score,row))
    return [row for _,row in sorted(candidates, key=lambda x:(x[0], x[1]['id']), reverse=True)[:limit]]


# Each channel yields scored candidates, never unbounded database scans. A future
# vector provider can produce the same candidate contract; no vectors used here.
from dataclasses import dataclass, replace
from modules.memory_bank.intent import detect, residual_text, QUESTION, PAST
from modules.memory_bank.temporal import time_window

@dataclass(frozen=True)
class Candidate:
    row: object
    channel: str
    score: float


def _recall_table(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_recall_terms'").fetchone() is not None


def _indexed(db, query, table='memory_terms'):
    q = terms(query)[:160]
    if not q: return []
    # table is internal, never taken from user or model output.
    if table not in ('memory_terms','memory_recall_terms'): raise ValueError('invalid index')
    marks=','.join('?' for _ in q)
    return db.execute(f'''SELECT m.*,COUNT(DISTINCT t.term) AS matches FROM {table} t
        JOIN memories m ON m.id=t.memory_id WHERE t.term IN ({marks}) AND m.status='active'
        GROUP BY m.id ORDER BY matches DESC,m.importance DESC,m.updated_at DESC,m.id DESC LIMIT 80''',q).fetchall()


def _subject_matches(row, subject):
    if not subject: return True
    if subject=='owner_participant': return '真人' in json.loads(row['participants'])
    # Participants denote evidence speakers, not the subject of a preference.
    # Explicit subject near a relevant predicate is a deliberately conservative check.
    for match in re.finditer(re.escape(subject)+r'([^。！？；，、]{0,12}?)(?:喜欢|爱吃|讨厌|害怕|怕|偏好|习惯|经常|答应|承诺|提议|约定|说好|计划)',row['content']):
        if not any(other in match[1] for other in ('香子兰','巧克力','主人','真人','她','他') if other!=subject): return True
    return False


def _matches_intent(row, intent):
    return ((not intent.categories or row['category'] in intent.categories)
            and (not intent.sources or row['source'] in intent.sources)
            and (not intent.states or row['event_status'] in intent.states)
            and _subject_matches(row,intent.subject))


def _lexical(db, query, channel='keyword'):
    q=set(terms(query)[:160]); lower=query.lower()
    for row in _indexed(db,query):
        exact=False
        for key in json.loads(row['keywords']):
            key=key.strip().lower(); kt=set(terms(key))
            if not kt or not kt <= q: continue
            if re.fullmatch(r'[a-z0-9_]+',key):
                exact=bool(re.search(r'(?<![a-z0-9_])'+re.escape(key)+r'(?![a-z0-9_])',lower))
            else: exact=key in lower
            if exact: break
        if row['matches']<2 and not exact: continue
        relevance=min(1.,row['matches']/max(2,min(len(q),8)))
        yield Candidate(row,channel,max(.62 if exact else 0.,relevance))


def _intent_rows(db,intent):
    clauses=["status='active'"]; args=[]
    for field,values in (('category',intent.categories),('source',intent.sources),('event_status',intent.states)):
        if values:
            clauses.append(field+' IN ('+','.join('?' for _ in values)+')'); args.extend(values)
    if intent.subject and intent.subject!='owner_participant':
        clauses.append('instr(content,?)>0'); args.append(intent.subject)
    elif intent.subject=='owner_participant':
        clauses.append('instr(participants,?)>0'); args.append('真人')
    return db.execute('SELECT * FROM memories WHERE '+' AND '.join(clauses)+' ORDER BY importance DESC,updated_at DESC,id DESC LIMIT 80',args).fetchall()


def hybrid_retrieve(db, query, actor, limit, *, recent=(), trace=None):
    """Current-message first. Intent/contexts are hints, not facts or date filters."""
    if limit<=0: return []
    intent=detect(query)
    if intent.subject=='self': intent=replace(intent,subject=actor)
    residual=residual_text(query)
    candidates={}
    window=time_window(query)
    timed=bool(window or intent.time_requested)
    subday=bool(re.search(r'刚才|今早|今晚|昨晚|上午|下午|中午|傍晚|凌晨|早上|晚上|\d+点',query))
    has_temporal=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_temporal'").fetchone() is not None
    time_info={}
    filtered_dates=set()
    def add(candidate):
        if intent.active and not _matches_intent(candidate.row,intent): return
        mid=candidate.row['id']
        if mid not in time_info:
            meta=db.execute('SELECT * FROM memory_temporal WHERE memory_id=?',(mid,)).fetchone() if has_temporal else None
            data=dict(meta) if meta else {'evidence_date':None,'event_date':None,'evidence_type':'unknown'}
            # '聊了什么' asks for conversation date; a plan asks for event date.
            chosen_date=data.get('evidence_date') if intent.sources or re.search(r'聊了|聊过|说了|说过|商量了',query) and not intent.categories else data.get('event_date')
            data['date_match']=(('unverified' if subday else 'matched') if window and chosen_date and window[0]<=chosen_date<=window[1] else 'mismatch' if window and chosen_date else 'unverified' if timed else 'not_requested')
            if has_temporal:
                data['pending_correction']=bool(db.execute("SELECT 1 FROM memory_conflicts WHERE related_memory_id=? AND proposed_status='correction' AND resolution='review' LIMIT 1",(mid,)).fetchone())
            time_info[mid]=data
        data=time_info[mid]
        if data['date_match']=='mismatch':
            filtered_dates.add(mid); return
        row=dict(candidate.row); row.update({k:v for k,v in data.items() if k!='memory_id'})
        entry=candidates.setdefault(mid,[row,{}])
        entry[1][candidate.channel]=max(candidate.score,entry[1].get(candidate.channel,0.))
    for c in _lexical(db,query): add(c)
    if intent.contextual and len(residual)<2:
        # No stale-history lookup on unrelated new messages or routine greetings.
        for distance,text in enumerate(reversed(tuple(recent)[-4:])):
            for c in _lexical(db,text,'context'):
                if c.score >= .5: add(Candidate(c.row,c.channel,c.score*(.85**distance)))
    if intent.broad:
        for row in _intent_rows(db,intent):
            if _matches_intent(row,intent):
                add(Candidate(row,'intent',.72))
                if intent.states: add(Candidate(row,'event_state',.8))
    # Search generated aliases per question, not by merging overlap across
    # unrelated aliases. A specific topic must itself overlap, never just the
    # generic wording of a question. No broad lookup on ordinary greetings.
    if (intent.broad or (QUESTION.search(query) and PAST.search(query)) or intent.contextual) and _recall_table(db):
        q=set(terms(query)); specific=set(terms(residual))
        normalized=lambda text: re.sub(r'[\W_]+','',text.lower())
        for row in _indexed(db,query,'memory_recall_terms'):
            if row['matches']<2: continue
            for alias, in db.execute('SELECT query FROM memory_recall_queries WHERE memory_id=? LIMIT 8',(row['id'],)):
                alias_terms=set(terms(alias)); overlap=len(q & alias_terms)
                exact=normalized(query)==normalized(alias)
                alias_specific=set(terms(residual_text(alias)))
                if specific and not (exact or len(specific & alias_specific)>=min(2,len(specific))): continue
                if not exact and (overlap<3 or overlap/max(1,len(q))<.55 or overlap/max(1,len(alias_terms))<.45): continue
                add(Candidate(row,'recall_query',.93 if exact else min(.85,overlap/max(3,len(q)))))
    ranked=[]; now=time.time()
    for row,channels in candidates.values():
        # Max relevance plus bounded agreement bonus; metadata cannot create a hit.
        main=max(channels.values()); agreement=min(.12,.04*(len(channels)-1))
        age=max(0.,now-row['updated_at'])
        score=.78*main+agreement+.07*row['importance']/5+.025/(1+age/2592000)+.015*(actor in json.loads(row['participants']))
        if intent.sources and row['source']=='autonomous_dialogue': score+=.035
        if row.get('date_match')=='matched': score+=.15
        elif row.get('date_match')=='unverified': score-=.08
        if score>=.30: ranked.append((score,row,channels))
    if window and any(r['date_match']=='matched' for _,r,_ in ranked):
        ranked=[x for x in ranked if x[1]['date_match']=='matched']
    ranked.sort(key=lambda item:(item[0],item[1]['id']),reverse=True)
    # Same content across categories is redundant, but do not merge distinct evidence.
    seen=set(); chosen=[]; chosen_channels={}
    for _,row,channels in ranked:
        key=re.sub(r'\s+','',row['content'])
        if key in seen: continue
        seen.add(key); chosen.append(row); chosen_channels[row['id']]=sorted(channels)
        if len(chosen)>=limit: break
    if trace is not None:
        trace.update(mode='hybrid',candidates=len(candidates),channels=chosen_channels,
                     intent_categories=list(intent.categories),intent_sources=list(intent.sources),
                     time_requested=timed, time_unverified=timed and (not chosen or any(r.get('date_match')!='matched' for r in chosen)), date_window=window, date_filtered=len(filtered_dates))
    return chosen
