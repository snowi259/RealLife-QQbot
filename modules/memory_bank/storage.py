"""Separate SQLite database. JSON stays authoritative for routing and short history."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from modules import settings
from modules.memory_bank.schema import ensure_schema
from modules.memory_bank.temporal import clean_time
from modules.context.budget import estimate
from modules.memory_bank.conflicts import topical, confirmed_outcome, topical_events, EVENT_CATEGORIES, explicit_forget, compatible_update
from modules.memory_bank.retrieval import terms, hybrid_retrieve


def clean_history_rows(rows):
    """Canonicalize valid JSON history records; never drop bad rows."""
    if not isinstance(rows, list):
        raise ValueError('历史 messages 必须为数组')
    records = []
    for row in rows:
        if not isinstance(row, dict) or row.get('role') not in ('user','assistant') or not isinstance(row.get('content'),str) or not row['content'].strip():
            raise ValueError('历史文件包含无效记录，禁止覆盖')
        entry = {'role':row['role'],'content':row['content']}
        keys = ('bot_name',) if row['role']=='assistant' else ('username','member_openid','message_key')
        for key in keys:
            if isinstance(row.get(key),str) and row[key].strip():
                entry[key]=row[key].strip() if key=='bot_name' else row[key]
        if row['role']=='assistant' and row.get('source')=='autonomous':
            entry['source']='autonomous'
        if row['role']=='assistant' and row.get('important') is True:
            entry['important']=True
        records.append(clean_time(row,entry))
    return records


def recovery_path(path):
    return Path(str(path) + '.recovery.bak')


def read_archive(path):
    with Path(path).open('r', encoding='utf-8-sig') as f:
        payload = json.load(f)
    if not isinstance(payload, dict):
        raise ValueError('历史文件顶层必须为对象')
    return payload


def archive_records(payload):
    if 'messages' in payload:
        return clean_history_rows(payload['messages'])
    if isinstance(payload.get('sessions'), dict):
        return [row for rows in payload['sessions'].values() for row in clean_history_rows(rows)]
    raise ValueError('历史文件缺少有效 messages 或旧 sessions')


def archive_identity(payload):
    value = payload.get('archive_id')
    if 'archive_id' in payload and (not isinstance(value, str) or len(value) != 32 or any(c not in '0123456789abcdef' for c in value)):
        raise ValueError('历史档案标识无效')
    return value


def validate_recovery(path, payload, records):
    """Caller holds JSON lock. Backup is an independent last confirmed prefix."""
    identity = archive_identity(payload)
    backup = recovery_path(path)
    if not os.path.lexists(backup):
        return None, None
    saved = read_archive(backup)
    old = archive_records(saved)
    old_id = archive_identity(saved)
    if old_id is not None and identity != old_id:
        raise ValueError('历史档案标识与恢复副本不一致')
    if len(records) < len(old) or records[:len(old)] != old:
        raise ValueError('历史档案较恢复副本回退或被替换，禁止覆盖')
    return len(old), old_id


@contextmanager
def connection(write=False, create=False):
    path = settings.MEMORY_DATABASE_FILE.resolve()
    if path == settings.CONTEXT_MEMORY_FILE.resolve():
        raise ValueError('记忆数据库不能覆盖原历史 JSON')
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
    db = sqlite3.connect(path.as_uri() + '?mode=' + ('rw' if write else 'ro'), uri=True, timeout=1.0 if write else .10)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        if write:
            with db:
                yield db
        else:
            yield db
    finally:
        db.close()


def initialize():
    with connection(write=True, create=True) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('BEGIN IMMEDIATE')
        ensure_schema(db)


def next_evidence_index(db):
    """Unique durable evidence IDs, not an offset into the chat JSON."""
    return max(
        db.execute('SELECT coalesce(max(end_index),0) FROM extraction_batches').fetchone()[0],
        db.execute('SELECT coalesce(max(history_index)+1,0) FROM memory_sources').fetchone()[0],
        db.execute('SELECT coalesce(max(batch_start)+1,0) FROM summaries').fetchone()[0],
        db.execute('SELECT coalesce(max(batch_start)+1,0) FROM memory_conflicts').fetchone()[0],
    )


def summary(db):
    row = db.execute('SELECT content FROM summaries ORDER BY batch_start DESC LIMIT 1').fetchone()
    return row[0] if row else ''


def read_context(query, actor, *, recent=(), trace=None):
    with connection() as db:
        db.execute('BEGIN')  # one snapshot for summary and retrieval
        return summary(db), [dict(row) for row in hybrid_retrieve(db, query, actor, settings.MEMORY_RETRIEVAL_LIMIT, recent=recent, trace=trace)]


def _delete_memory(db, mid):
    # All dependents must be handled within the existing write transaction.
    db.execute('DELETE FROM memory_conflicts WHERE memory_id=? OR related_memory_id=?',(mid,mid))
    for table in ('memory_sources','memory_terms','memory_recall_queries','memory_recall_terms','memory_temporal'):
        db.execute(f'DELETE FROM {table} WHERE memory_id=?',(mid,))
    db.execute('DELETE FROM memories WHERE id=?',(mid,))


def _compact_evidence(db, mid, ordinary):
    rows=db.execute('SELECT history_index,evidence FROM memory_sources WHERE memory_id=? ORDER BY history_index',(mid,)).fetchall()
    unique=[]; seen=set()
    for row in rows:
        e=json.loads(row['evidence'])
        # For important events, preserve distinct occurrences and exact source dates.
        key=(e.get('role'),e.get('bot_name'),e.get('content')) if ordinary else row['evidence']
        if key not in seen:
            seen.add(key); unique.append(row['history_index'])
    if ordinary and len(unique)>3: unique=[unique[0],*unique[-2:]]
    keep=set(unique)
    db.executemany('DELETE FROM memory_sources WHERE memory_id=? AND history_index=?',[(mid,r['history_index']) for r in rows if r['history_index'] not in keep])


def _index_memory(db, mid, content, keywords, aliases):
    keywords=list(dict.fromkeys(k.strip() for k in keywords if k.strip()))[:12]
    aliases=list(dict.fromkeys(aliases))[:4]
    db.execute('UPDATE memories SET keywords=? WHERE id=?',(json.dumps(keywords,ensure_ascii=False),mid))
    for table in ('memory_terms','memory_recall_queries','memory_recall_terms'):
        db.execute(f'DELETE FROM {table} WHERE memory_id=?',(mid,))
    db.executemany('INSERT INTO memory_terms VALUES(?,?)',[(t,mid) for t in terms(content+' '+' '.join(keywords))])
    db.executemany('INSERT INTO memory_recall_queries VALUES(?,?)',[(mid,a) for a in aliases])
    db.executemany('INSERT INTO memory_recall_terms VALUES(?,?)',[(t,mid) for t in terms(' '.join(aliases))])


def _update_memory(db, old, item, evidence, now):
    mid=old['id']
    meta=db.execute('SELECT * FROM memory_temporal WHERE memory_id=?',(mid,)).fetchone()
    old_date=meta['event_date'] if meta else None
    if not compatible_update(old,item,evidence,old_date): return False,0
    correction=item['relation']=='correction'
    if old_date and old['category'] in ('event','experience','relationship','roleplay') and not item['content'].startswith(old_date):
        item=dict(item,content=old_date+'，'+item['content'])
        if len(item['content'])>300: return False,0
    if old['status']=='review' and not correction: return False,0
    # A collision with an existing record can only be folded in if explicitly
    # proposed and verified, rather than silently overwriting another memory.
    duplicate=db.execute('SELECT id FROM memories WHERE category=? AND scope=? AND content=? AND id!=?',(item['category'],item['scope'],item['content'],mid)).fetchone()
    merged=[]
    for other_id in item.get('merge_ids',[]):
        other=db.execute("SELECT * FROM memories WHERE id=? AND status='active'",(other_id,)).fetchone()
        other_meta=db.execute('SELECT event_date FROM memory_temporal WHERE memory_id=?',(other_id,)).fetchone()
        if (other is None or correction or not compatible_update(other,item,evidence,other_meta[0] if other_meta else None)
                or (old_date and other_meta and other_meta[0] and old_date!=other_meta[0])
                or db.execute('SELECT 1 FROM memory_conflicts WHERE memory_id=? OR related_memory_id=?',(other_id,other_id)).fetchone()):
            return False,0
        merged.append(other)
    if duplicate and duplicate[0] not in {r['id'] for r in merged}: return False,0
    # Do not resolve unrelated pending conflicts implicitly.
    if not correction and db.execute("SELECT 1 FROM memory_conflicts WHERE (memory_id=? OR related_memory_id=?) AND resolution='review'",(mid,mid)).fetchone(): return False,0
    participants=sorted(set(item['participants']).union(*(json.loads(r['participants']) for r in [old,*merged])))
    importance=max(item['importance'],*(r['importance'] for r in [old,*merged]))
    source=old['source'] if all(r['source']==item['source'] for r in [old,*merged]) else 'shared_experience'
    event_status=item['event_status'] if correction or item['event_status']!='unspecified' else old['event_status']
    if correction:
        # Event evidence is an audit trail, including earlier disputed statements.
        # Ordinary corrected facts retain only current supporting evidence.
        if old['category'] not in ('event','experience','relationship','roleplay','promise','unfinished'):
            db.execute('DELETE FROM memory_sources WHERE memory_id=?',(mid,))
        db.execute("UPDATE memory_conflicts SET resolution='corrected' WHERE memory_id=? AND resolution='review'",(mid,))
        db.execute("UPDATE memories SET status='active' WHERE id=?",(mid,))
    for other in merged:
        db.execute('INSERT OR IGNORE INTO memory_sources SELECT ?,history_index,evidence FROM memory_sources WHERE memory_id=?',(mid,other['id']))
        _delete_memory(db,other['id'])
    db.execute('UPDATE memories SET content=?,source=?,participants=?,importance=?,event_status=?,updated_at=? WHERE id=?',(item['content'],source,json.dumps(participants,ensure_ascii=False),importance,event_status,now,mid))
    db.execute('INSERT INTO memory_temporal VALUES(?,?,?,?) ON CONFLICT(memory_id) DO UPDATE SET evidence_date=coalesce(excluded.evidence_date,memory_temporal.evidence_date),event_date=coalesce(excluded.event_date,memory_temporal.event_date),evidence_type=excluded.evidence_type',(mid,item.get('evidence_date'),item.get('event_date'),item.get('evidence_type','unknown')))
    old_aliases=[r[0] for r in db.execute('SELECT query FROM memory_recall_queries WHERE memory_id=? ORDER BY query',(mid,))] if not correction else []
    _index_memory(db,mid,item['content'],item['keywords']+([] if correction else json.loads(old['keywords'])),item.get('recall_queries',[])+old_aliases)
    return True,len(merged)


def save_batch(db, start, records, memories, new_summary):
    now = time.time()
    end = start + len(records)
    if next_evidence_index(db) != start:
        raise RuntimeError('记忆库证据编号已变化')
    review = False
    review_count=0
    confirmed_count=0
    updated_count=deleted_count=0
    corrected=False
    forgotten=[]
    prior_summary = summary(db)
    used_ids=set()
    accepted_ids=set()
    skipped_guess=False
    # Apply changes to snapshot IDs before inserts (SQLite may reuse deleted IDs).
    for item in sorted(memories,key=lambda i:i.get('action','add')=='add'):
        evidence=[records[i-start] for i in item['source_indices']]
        action=item.get('action','add')
        if action in ('update','delete'):
            ids={item.get('related_memory_id'),*item.get('merge_ids',[])}
            if ids & used_ids:
                review=True; review_count+=1; continue
            used_ids.update(ids)
            target=db.execute("SELECT * FROM memories WHERE id=? AND status IN ('active','review')",(item.get('related_memory_id'),)).fetchone()
            if action=='delete':
                if target is not None and explicit_forget(target,evidence):
                    forgotten.append(target['content'])
                    _delete_memory(db,target['id']); deleted_count+=1
                else:
                    review=True; review_count+=1
                continue
            ok, merged=_update_memory(db,target,item,evidence,now) if target is not None else (False,0)
            if not ok:
                review=True; review_count+=1; continue
            updated_count+=1; deleted_count+=merged
            corrected=corrected or item['relation']=='correction'
            mid=target['id']
            accepted_ids.add(mid)
            db.executemany('INSERT OR IGNORE INTO memory_sources VALUES(?,?,?)',[(mid,i,json.dumps(records[i-start],ensure_ascii=False)) for i in item['source_indices']])
            importance=db.execute('SELECT importance FROM memories WHERE id=?',(mid,)).fetchone()[0]
            _compact_evidence(db,mid,importance<4 and item['category'] not in ('promise','event','unfinished','experience','relationship','roleplay'))
            continue
        previous=db.execute('SELECT * FROM memories WHERE category=? AND scope=? AND content=?',(item['category'],item['scope'],item['content'])).fetchone()
        old=None
        if item.get('related_memory_id') and item.get('relation') in ('same_event','correction','conflict') and item['related_memory_id'] not in used_ids:
            old=db.execute("SELECT * FROM memories WHERE id=? AND status='active'",(item['related_memory_id'],)).fetchone()
            if old is not None and (old['category']!=item['category'] or old['scope']!=item['scope'] or not topical(old,item,evidence)): old=None
        if previous is not None: old=previous
        proposed=item['event_status']
        speculative=item.get('evidence_type')=='speculation'
        if speculative:
            # The model may also have repeated the guess in its summary.
            skipped_guess=True
            continue
        outcome=proposed in ('completed','cancelled') and item['category'] in EVENT_CATEGORIES
        matching, overflow = topical_events(db,item,evidence) if outcome else ([],False)
        if old is None and item.get('relation')=='same_event' and len(matching)==1 and not overflow and matching[0]['category']==item['category'] and matching[0]['scope']==item['scope']: old=matching[0]
        old_date=None
        if old is not None:
            meta=db.execute('SELECT event_date FROM memory_temporal WHERE memory_id=?',(old['id'],)).fetchone()
            old_date=meta[0] if meta else None
        conflict=old is not None and old['event_status']!=proposed and proposed!='unspecified' and (old['category'] in EVENT_CATEGORIES or item['category'] in EVENT_CATEGORIES)
        general_conflict=old is not None and item.get('relation') in ('correction','conflict') and (old['category'] not in EVENT_CATEGORIES or item['category'] not in EVENT_CATEGORIES)
        date_conflict=old is not None and old_date and item.get('event_date') and old_date!=item['event_date']
        if previous is not None and date_conflict:
            review=True; review_count+=1; continue
        confirmed=False
        if conflict and not date_conflict and confirmed_outcome(old,item,evidence,old_date):
            confirmed=not overflow and not any(r['id']!=old['id'] for r in matching)
        # A terminal event based on role speculation is not an established fact.
        # Genuine roleplay actions/agreements remain normal memories.
        owner_claim=outcome and item["scope"]=="reported" and item.get("evidence_type")!="direct_statement"
        unverified=(conflict and not confirmed) or general_conflict or bool(date_conflict) or (outcome and (speculative or owner_claim or (item.get('relation')=='same_event' and (overflow or len(matching)>1))))
        if unverified:
            review=True
            review_count+=1
        if confirmed and not unverified: confirmed_count+=1
        safe_status='unspecified' if speculative or unverified else proposed
        db.execute('''INSERT INTO memories(category,scope,source,participants,content,keywords,importance,event_status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(category,scope,content) DO UPDATE SET updated_at=excluded.updated_at, importance=max(memories.importance,excluded.importance)''',
            (item['category'],item['scope'],item['source'],json.dumps(item['participants'],ensure_ascii=False),item['content'],json.dumps(item['keywords'],ensure_ascii=False),item['importance'],safe_status,now,now))
        existing = db.execute('SELECT id,source,participants FROM memories WHERE category=? AND scope=? AND content=?',(item['category'],item['scope'],item['content'])).fetchone()
        mid = existing['id']
        participants = sorted(set(json.loads(existing['participants'])) | set(item['participants']))
        source = existing['source'] if existing['source']==item['source'] else 'shared_experience'
        # Preserve the original state on duplicate extraction unless verified.
        retained=previous['event_status'] if previous is not None else safe_status
        if confirmed and not unverified: retained=proposed
        db.execute('UPDATE memories SET source=?,participants=?,event_status=? WHERE id=?',(source,json.dumps(participants,ensure_ascii=False),retained,mid))
        if confirmed and not unverified:
            db.execute("UPDATE memories SET status='active' WHERE id=?",(mid,))
        if unverified and previous is None:
            db.execute("UPDATE memories SET status='review' WHERE id=?",(mid,))
        if confirmed and not unverified:
            db.execute('UPDATE memories SET event_status=?,updated_at=? WHERE id=?',(proposed,now,old['id']))
        if conflict or general_conflict or date_conflict:
            db.execute('INSERT OR IGNORE INTO memory_conflicts(memory_id,related_memory_id,batch_start,proposed_status,resolution) VALUES(?,?,?,?,?)',(mid,old['id'],start,'correction' if general_conflict else 'date_conflict' if date_conflict else proposed,'confirmed' if confirmed and not unverified else 'review'))
        # Do not overwrite established metadata with unknown or weaker evidence.
        db.execute('INSERT OR IGNORE INTO memory_temporal VALUES(?,?,?,?)',(mid,item.get('evidence_date'),item.get('event_date'),item.get('evidence_type','unknown')))
        db.executemany('INSERT OR IGNORE INTO memory_sources VALUES(?,?,?)', [(mid,i,json.dumps(records[i-start],ensure_ascii=False)) for i in item['source_indices']])
        current=db.execute('SELECT keywords,importance FROM memories WHERE id=?',(mid,)).fetchone()
        existing_aliases=[r[0] for r in db.execute('SELECT query FROM memory_recall_queries WHERE memory_id=? ORDER BY query',(mid,))]
        _index_memory(db,mid,item['content'],json.loads(current['keywords'])+item['keywords'],existing_aliases+item.get('recall_queries',[]))
        _compact_evidence(db,mid,current['importance']<4 and item['category'] not in ('promise','event','unfinished','experience','relationship','roleplay'))
        if not unverified and db.execute("SELECT status FROM memories WHERE id=?",(mid,)).fetchone()[0]=='active': accepted_ids.add(mid)
        else: review=True
    # An unverified conflict must not spread through the unconditional summary.
    # Use the revised summary, but never fall back to a stale summary after
    # a destructive operation and unresolved conflict.
    final_summary=new_summary
    if review or skipped_guess:
        # Unsafe model output cannot leak through the rolling summary. Reuse
        # accepted, still-active facts only; never slice a sentence mid-negation.
        parts=[]
        if accepted_ids:
            marks=','.join('?' for _ in accepted_ids)
            rows=db.execute(f"""SELECT content FROM memories WHERE id IN ({marks}) AND status='active'
                ORDER BY CASE WHEN category IN ('event','experience','relationship','roleplay','unfinished','promise') THEN 0 ELSE 1 END,
                importance DESC,updated_at DESC,id DESC""",tuple(sorted(accepted_ids))).fetchall()
            for row in rows:
                if estimate('；'.join(parts+[row[0]]))<=500: parts.append(row[0])
        final_summary='；'.join(parts)
        if skipped_guess and not review and not accepted_ids and not (forgotten or corrected):
            final_summary=prior_summary
    if any(text in final_summary for text in forgotten): final_summary=''
    if final_summary!=prior_summary:
        db.execute('DELETE FROM summaries')
        if final_summary: db.execute('INSERT INTO summaries VALUES(?,?,?)',(start,final_summary,now))
    else:
        db.execute('DELETE FROM summaries WHERE batch_start NOT IN (SELECT batch_start FROM summaries ORDER BY batch_start DESC LIMIT 1)')
    db.execute('INSERT INTO extraction_batches VALUES(?,?,?)',(start,end,now))
    return {'review':review_count,'confirmed':confirmed_count,'updated':updated_count,'deleted':deleted_count}
