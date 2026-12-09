"""SQLite storage for QQbot's single atomic-memory engine."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time as datetime_time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from modules import settings
from modules.memory_bank.schema import ensure_schema
from modules.memory_bank.temporal import clean_time
from modules.memory_bank.atoms import AtomType, AtomStatus, compute_ttl
from modules.memory_bank.lifecycle import AtomLifecycleManager
from modules.memory_bank.retrieval import hybrid_retrieve, index_atom, index_memory

_lifecycle = AtomLifecycleManager()


def clean_history_rows(rows):
    """Canonicalize valid JSON history records; never drop bad rows."""
    if not isinstance(rows, list):
        raise ValueError('历史 messages 必须为数组')
    records = []
    for row in rows:
        if not isinstance(row, dict) or row.get('role') not in ('user', 'assistant') or not isinstance(row.get('content'), str) or not row['content'].strip():
            raise ValueError('历史文件包含无效记录，禁止覆盖')
        entry = {'role': row['role'], 'content': row['content']}
        keys = ('bot_name',) if row['role'] == 'assistant' else ('username', 'member_openid', 'message_key')
        for key in keys:
            if isinstance(row.get(key), str) and row[key].strip():
                entry[key] = row[key].strip() if key == 'bot_name' else row[key]
        if row['role'] == 'assistant' and row.get('source') == 'autonomous':
            entry['source'] = 'autonomous'
        if row['role'] == 'assistant' and row.get('important') is True:
            entry['important'] = True
        records.append(clean_time(row, entry))
    return records


def recovery_path(path):
    return Path(str(path) + '.recovery.bak')


def file_signature(path):
    """Local file identity: detects atomic replacement and in-place edits."""
    try:
        st = Path(path).stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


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
def connection(write=False, create=False, timeout=None):
    path = settings.MEMORY_DATABASE_FILE.resolve()
    if path == settings.CONTEXT_MEMORY_FILE.resolve():
        raise ValueError('记忆数据库不能覆盖原历史 JSON')
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
    timeout = (2.0 if write else 0.5) if timeout is None else max(0.05, float(timeout))
    db = sqlite3.connect(path.as_uri() + '?mode=' + ('rw' if write else 'ro'), uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute(f'PRAGMA busy_timeout={int(timeout * 1000)}')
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
        db.execute('PRAGMA synchronous=NORMAL')
        db.execute('BEGIN IMMEDIATE')
        ensure_schema(db)
        read_history_cursor(db)
        # The shipped v6 database has already been indexed offline. This is a
        # consistency check only; it never migrates an older database.
        for table in ('memory_atoms_fts', 'memory_documents_fts'):
            db.execute(f'SELECT count(*) FROM {table}').fetchone()
        result = db.execute('PRAGMA integrity_check').fetchone()[0]
        if result != 'ok':
            raise RuntimeError(f'记忆数据库完整性检查失败：{result}')


def history_checkpoint(archive_id, records, position):
    """One durable archive offset; evidence IDs remain a separate namespace."""
    if type(position) is not int or not 0 <= position <= len(records):
        raise ValueError('历史处理位置超出档案范围')
    anchor = None
    if position:
        anchor = hashlib.sha256(json.dumps(records[position - 1], ensure_ascii=False,
                            sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    return {'position': position, 'archive_id': archive_id, 'anchor': anchor}


def read_history_cursor(db):
    row = db.execute("SELECT value FROM metadata WHERE key='history_cursor'").fetchone()
    if row is None:
        raise RuntimeError('缺少已离线生成的历史处理位置，请使用本版配套数据库')
    cursor = json.loads(row[0])
    if (not isinstance(cursor, dict) or type(cursor.get('position')) is not int
            or cursor['position'] < 0 or 'archive_id' not in cursor or 'anchor' not in cursor
            or (cursor['position'] and (not cursor['archive_id'] or not cursor['anchor']))):
        raise ValueError('历史处理位置无效')
    return cursor


def verify_history_cursor(cursor, payload, records):
    identity = archive_identity(payload)
    if not identity:
        raise ValueError('聊天历史缺少档案标识')
    expected = history_checkpoint(identity, records, cursor['position'])
    if cursor['archive_id'] not in (None, identity) or cursor['anchor'] != expected['anchor']:
        raise RuntimeError('记忆处理位置与当前聊天档案不一致；拒绝跳过或重复提取')
    return identity


def advance_history_cursor(db, before, after):
    if read_history_cursor(db) != before:
        raise RuntimeError('历史处理位置在提取期间改变')
    if after['position'] <= before['position']:
        raise ValueError('历史处理位置必须前进')
    db.execute("UPDATE metadata SET value=? WHERE key='history_cursor'",
               (json.dumps(after, ensure_ascii=False, separators=(',', ':')),))


def next_evidence_index(db):
    """Durable evidence IDs are independent of the current JSON message offset."""
    return max(
        int(db.execute('SELECT coalesce(max(end_index),0) FROM extraction_batches').fetchone()[0]),
        int(db.execute('SELECT coalesce(max(history_index)+1,0) FROM memory_sources').fetchone()[0]),
    )


def read_context(query, actor, *, recent=(), trace=None):
    with connection() as db:
        rows = hybrid_retrieve(db, query, actor, settings.MEMORY_RETRIEVAL_LIMIT, recent=recent, trace=trace)
    return '', rows


# Spontaneous recall is deliberately narrower than interactive retrieval:
# use active, unexpired, sufficiently confident atoms with direct evidence.
# No keywords, new indexes, schema migration or memory writes are involved.
_BANTER_ATOM_CONDITION = """
    a.status='active' AND a.review_required=0 AND a.expires_at>?
    AND a.confidence>=0.7
    AND CASE WHEN json_valid(a.metadata) THEN
        json_extract(a.metadata,'$.evidence_type') IN ('direct_statement','roleplay_action','dialogue')
        ELSE 0 END
    AND EXISTS (SELECT 1 FROM memory_atom_sources mas
        WHERE mas.atom_id=a.id AND mas.memory_id=a.parent_memory_id AND mas.relation='direct')
"""


def choose_banter_memory(blocked, now, rng):
    """Select an eligible event ID; importance/age/confidence only, no semantics."""
    if not settings.MEMORY_ENABLED:
        return None
    with connection() as db:
        rows = db.execute(
            "SELECT m.id,m.importance,m.updated_at,MAX(a.confidence) AS confidence "
            "FROM memories m JOIN memory_atoms a ON a.parent_memory_id=m.id "
            "WHERE m.status='active' AND " + _BANTER_ATOM_CONDITION +
            " GROUP BY m.id ORDER BY RANDOM() LIMIT 256", (now,)
        ).fetchall()
    rows = [r for r in rows if "memory:{}".format(r["id"]) not in blocked]
    if not rows:
        return None
    weights = [(0.5 + max(0.0, min(1.0, float(r["importance"]) / 5.0)))
               * float(r["confidence"])
               * (0.6 + 0.4 / (1.0 + max(0.0, now - float(r["updated_at"])) / (30 * 86400)))
               for r in rows]
    return int(rng.choices(rows, weights=weights, k=1)[0]["id"])


def read_banter_memory(memory_id, now):
    """Resolve the same event again at generation time; never repeat stale cached facts."""
    if not settings.MEMORY_ENABLED:
        return []
    with connection() as db:
        db.execute("BEGIN")
        event = db.execute(
            "SELECT m.id,m.category,m.scope,m.event_status,m.content,t.event_date,t.evidence_type "
            "FROM memories m LEFT JOIN memory_temporal t ON t.memory_id=m.id "
            "WHERE m.id=? AND m.status='active'", (memory_id,)
        ).fetchone()
        if not event:
            return []
        atoms = db.execute(
            "SELECT a.id,a.atom_type,a.content,a.metadata,a.importance FROM memory_atoms a "
            "WHERE a.parent_memory_id=? AND " + _BANTER_ATOM_CONDITION +
            " ORDER BY a.importance DESC,a.id ASC LIMIT 5", (memory_id, now)
        ).fetchall()
        if not atoms:
            return []
        # Only use the parent summary when every atom meets the same eligibility
        # predicate. Otherwise reconstruct from eligible facts, never a retired
        # or unverified sibling. This follows the existing effective_summary rule.
        unsafe = db.execute(
            "SELECT 1 FROM memory_atoms a WHERE a.parent_memory_id=? AND "
            "COALESCE((" + _BANTER_ATOM_CONDITION + "),0)=0 LIMIT 1",
            (memory_id, now),
        ).fetchone()
        facts = [{"id": int(row["id"]), "type": row["atom_type"], "content": row["content"],
                  "evidence_type": json.loads(row["metadata"])["evidence_type"],
                  "source_linkage": "direct"} for row in atoms]
        summary = (event["content"] if not unsafe and event["evidence_type"] in
                   ("direct_statement", "roleplay_action", "dialogue") else "；".join(f["content"] for f in facts))
        return [{**dict(event), "content": summary, "facts": facts}]


def touch_context(atom_ids):
    if not atom_ids:
        return
    try:
        with connection(write=True, timeout=0.15) as db:
            _lifecycle.touch(db, atom_ids)
    except (sqlite3.OperationalError, ValueError):
        pass


def _event_date_epoch(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    offset = timedelta(hours=float(settings.LIFE_TIMEZONE_OFFSET_HOURS))
    return datetime.combine(day, datetime_time(12, 0), timezone(offset)).timestamp()


def _atom_type(event_category, event_status, supplied):
    try:
        return AtomType(supplied).value
    except (ValueError, TypeError):
        if event_category == 'preference':
            return AtomType.PREFERENCE.value
        if event_category == 'relationship':
            return AtomType.RELATIONAL.value
        if event_category in ('fact', 'habit'):
            return AtomType.FACTUAL.value
        if event_category in ('promise', 'unfinished') and event_status in ('pending', 'ongoing'):
            return AtomType.PLANNED.value
        if event_category in ('event', 'experience', 'roleplay', 'promise', 'unfinished'):
            return AtomType.EPISODIC.value
        return AtomType.UNKNOWN.value


def _insert_event(db, item, evidence_by_index, now):
    action = item['action']
    target_id = item.get('related_memory_id')
    if action == 'forget':
        if not target_id:
            raise ValueError('forget 操作缺少 related_memory_id')
        for index in item['source_indices']:
            row = evidence_by_index[index]
            db.execute('INSERT OR IGNORE INTO memory_sources(memory_id,history_index,evidence) VALUES(?,?,?)',
                       (target_id, index, json.dumps(row, ensure_ascii=False, separators=(',', ':'))))
        db.execute("UPDATE memories SET status='forgotten',updated_at=? WHERE id=?", (now, target_id))
        atom_rows = db.execute('SELECT id FROM memory_atoms WHERE parent_memory_id=?', (target_id,)).fetchall()
        ids = [int(row[0]) for row in atom_rows]
        if ids:
            marks = ','.join('?' for _ in ids)
            db.execute(f'DELETE FROM memory_atoms_fts WHERE atom_id IN ({marks})', ids)
            db.execute(f"UPDATE memory_atoms SET status='forgotten',expires_at=? WHERE id IN ({marks})", [now - _lifecycle.forget_delay_days*86400, *ids])
        db.execute('DELETE FROM memory_documents_fts WHERE memory_id=?', (target_id,))
        return target_id, 0

    if action == 'update':
        old = db.execute("SELECT * FROM memories WHERE id=? AND status IN ('active','review')", (target_id,)).fetchone()
        if old is None:
            raise ValueError('update 目标不存在或已停用')
        if old['category'] != item['category'] or old['scope'] != item['scope']:
            raise ValueError('事件类型或范围不一致，禁止覆盖')
        old_meta = db.execute('SELECT event_date FROM memory_temporal WHERE memory_id=?', (target_id,)).fetchone()
        new_date = item.get('event_date')
        # Distinct known event dates must not be merged into one event.
        if old_meta and old_meta['event_date'] and new_date and old_meta['event_date'] != new_date:
            raise ValueError('跨日期事件不能更新同一事件记录')
        participants = sorted(set(json.loads(old['participants'] or '[]')) | set(item['participants']))
        source = old['source'] if old['source'] == item['source'] else 'shared_experience'
        event_status = item['event_status'] if item['event_status'] != 'unspecified' else old['event_status']
        keywords = sorted(set(json.loads(old['keywords'] or '[]')) | set(item['keywords']))
        if item.get('review_required'):
            raise ValueError('待审核事件不能覆盖现有可信事件')
        db.execute(
            """UPDATE memories SET category=?,scope=?,source=?,participants=?,content=?,keywords=?,
               importance=max(importance,?),event_status=?,updated_at=? WHERE id=?""",
            (item['category'], item['scope'], source, json.dumps(participants, ensure_ascii=False),
             item['summary'], json.dumps(keywords, ensure_ascii=False), item['importance'],
             event_status, now, target_id),
        )
        memory_id = int(target_id)
    else:
        existing = db.execute(
            "SELECT id FROM memories WHERE category=? AND scope=? AND content=? AND status IN ('active','review')",
            (item['category'], item['scope'], item['summary']),
        ).fetchone()
        if existing:
            memory_id = int(existing['id'])
            old = db.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
            participants = sorted(set(json.loads(old['participants'] or '[]')) | set(item['participants']))
            keywords = sorted(set(json.loads(old['keywords'] or '[]')) | set(item['keywords']))
            source = old['source'] if old['source'] == item['source'] else 'shared_experience'
            event_status = item['event_status'] if item['event_status'] != 'unspecified' else old['event_status']
            db.execute('UPDATE memories SET participants=?,keywords=?,importance=max(importance,?),event_status=?,source=?,updated_at=? WHERE id=?',
                       (json.dumps(participants, ensure_ascii=False), json.dumps(keywords, ensure_ascii=False),
                        item['importance'], event_status, source, now, memory_id))
        else:
            cursor = db.execute(
                """INSERT INTO memories(category,scope,source,participants,content,keywords,importance,
                   event_status,created_at,updated_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (item['category'], item['scope'], item['source'], json.dumps(item['participants'], ensure_ascii=False),
                 item['summary'], json.dumps(item['keywords'], ensure_ascii=False), item['importance'],
                 item['event_status'], now, now, 'review' if item.get('review_required') else 'active'),
            )
            memory_id = int(cursor.lastrowid)

    if item.get('review_required'):
        db.execute("UPDATE memories SET status='review' WHERE id=?", (memory_id,))

    # Event date and evidence date are kept separate. Unknown dates remain NULL.
    temporal = item.get('temporal') or {}
    current = db.execute('SELECT evidence_date,event_date,evidence_type FROM memory_temporal WHERE memory_id=?', (memory_id,)).fetchone()
    evidence_date = temporal.get('evidence_date') or (current['evidence_date'] if current else None)
    event_date = temporal.get('event_date') or (current['event_date'] if current else None)
    evidence_type = item.get('evidence_type') or (current['evidence_type'] if current else 'unknown')
    db.execute(
        """INSERT INTO memory_temporal(memory_id,evidence_date,event_date,evidence_type) VALUES(?,?,?,?)
           ON CONFLICT(memory_id) DO UPDATE SET evidence_date=excluded.evidence_date,
           event_date=excluded.event_date,evidence_type=excluded.evidence_type""",
        (memory_id, evidence_date, event_date, evidence_type),
    )

    for index in item['source_indices']:
        row = evidence_by_index[index]
        db.execute('INSERT OR IGNORE INTO memory_sources(memory_id,history_index,evidence) VALUES(?,?,?)',
                   (memory_id, index, json.dumps(row, ensure_ascii=False, separators=(',', ':'))))
    for alias in item.get('recall_queries', []):
        db.execute('INSERT OR IGNORE INTO memory_aliases(memory_id,atom_id,alias,alias_type) VALUES(?,NULL,?,?)',
                   (memory_id, alias, 'event_recall'))
    return memory_id, len(item['source_indices'])


def _has_new_human_evidence(atom, evidence_by_index):
    return (atom.get('evidence_type') == 'direct_statement'
            and any(evidence_by_index[i].get('role') == 'user'
                    for i in atom['source_indices']))


def _entity_keys(values):
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except (TypeError, ValueError):
            return set()
    if not isinstance(values, list):
        return set()
    return {''.join(value.split()).casefold() for value in values
            if isinstance(value, str) and value.strip()}


def _load_supersede_target(db, atom, event):
    """Load and conservatively validate a correction target across parent events."""
    target_id = atom.get('target_atom_id')
    if type(target_id) is not int:
        return None
    target = db.execute(
        """SELECT a.*,m.scope AS parent_scope,m.status AS parent_status
           FROM memory_atoms a JOIN memories m ON m.id=a.parent_memory_id
           WHERE a.id=? AND a.status IN ('active','dormant')""",
        (target_id,),
    ).fetchone()
    if target is None or target['parent_status'] not in ('active', 'review'):
        return None
    if target['parent_scope'] != event.get('scope'):
        return None
    if target['atom_type'] != atom.get('atom_type'):
        return None
    old_entities = _entity_keys(target['entities'])
    new_entities = _entity_keys(atom.get('entities'))
    if not old_entities or not new_entities or not old_entities.intersection(new_entities):
        return None
    return target


def _evidence_allows(atom, event, evidence_by_index):
    """The same original-source gate applies to insert, confirmation and correction."""
    relation = atom.get('evidence_relation', 'retelling')
    action = atom.get('action', 'add')
    human = _has_new_human_evidence(atom, evidence_by_index)
    uncertain = bool(atom.get('review_required') or event.get('review_required'))
    if relation == 'retelling' or relation not in ('observation', 'confirmation', 'correction'):
        return False
    if action == 'reinforce':
        return relation == 'confirmation' and human and not uncertain
    if action == 'supersede':
        return relation == 'correction' and human and not uncertain
    if relation in ('confirmation', 'correction'):
        # Without a valid target, these are retained only as quarantined
        # proposals. They must never become a new trusted observation.
        return human and uncertain
    if relation != 'observation':
        return False
    # Observation is a new user statement or a currently occurring role interaction,
    # never a bot's unsupported claim about a human's old fact or preferences.
    if any(evidence_by_index[i].get('role') == 'user' for i in atom['source_indices']):
        return True
    return (atom.get('evidence_type') in ('roleplay_action', 'dialogue')
            and atom.get('atom_type') in ('episodic', 'planned')
            and event.get('scope') in ('roleplay', 'dialogue'))


def _atom_duplicate(db, memory_id, content):
    return db.execute(
        "SELECT id,status,review_required FROM memory_atoms WHERE parent_memory_id=? "
        "AND replace(content,' ','')=? ORDER BY id DESC",
        (memory_id, ''.join(content.split())),
    ).fetchall()


def _prepare_event(db, event, evidence_by_index):
    """Reject unsupported atom operations before they can modify parent prose."""
    if event['action'] == 'forget':
        return event
    event = dict(event)
    parent = event.get('related_memory_id') if event['action'] == 'update' else None
    if parent is None and event['action'] == 'add':
        found = db.execute("SELECT id FROM memories WHERE category=? AND scope=? AND content=? "
                           "AND status IN ('active','review')",
                           (event['category'], event['scope'], event['summary'])).fetchone()
        if found:
            parent = int(found[0])
            # Quarantined proposals must not overwrite a trusted parent.
            if event.get('review_required'):
                return None
            event['action'], event['related_memory_id'] = 'update', parent
    accepted = []
    for atom in event['atoms']:
        if not _evidence_allows(atom, event, evidence_by_index):
            continue
        atom = dict(atom)
        action = atom.get('action', 'add')
        if action == 'reinforce':
            target = db.execute("SELECT * FROM memory_atoms WHERE id=? AND parent_memory_id=? "
                                "AND status IN ('active','dormant')",
                                (atom.get('target_atom_id'), parent)).fetchone()
            if target is None or (action == 'reinforce' and target['review_required']):
                continue
        elif action == 'supersede':
            target = _load_supersede_target(db, atom, event)
            if target is None:
                # A correction with an absent/ambiguous/incompatible target is
                # retained for review; the old fact remains fully active.
                atom['action'] = 'add'
                atom['target_atom_id'] = None
                atom['review_required'] = True
            # No self-supersession; identical text is not a factual rewrite.
            elif ''.join(target['content'].split()) == ''.join(atom['content'].split()):
                continue
        else:
            duplicates = _atom_duplicate(db, parent, atom['content']) if parent is not None else []
            live = next((row for row in duplicates if row['status'] in ('active','dormant')
                         and not row['review_required']), None)
            if live:
                if atom.get('evidence_relation') == 'confirmation' and _has_new_human_evidence(atom, evidence_by_index) and not atom.get('review_required'):
                    atom['action'], atom['target_atom_id'] = 'reinforce', int(live['id'])
                else:
                    continue
            elif any(row['status'] in ('superseded','forgotten') for row in duplicates):
                # Retired atoms can only be replaced via an explicit supported correction.
                continue
            elif not _has_new_human_evidence(atom, evidence_by_index) and db.execute(
                    "SELECT 1 FROM memory_atoms WHERE status='superseded' AND replace(content,' ','')=? LIMIT 1",
                    (''.join(atom['content'].split()),)).fetchone():
                continue
        accepted.append(atom)
    if not accepted:
        return None
    # Two references to the same existing atom in one batch are not two confirmations.
    seen_targets = set()
    unique = []
    for atom in accepted:
        target = atom.get('target_atom_id')
        if atom.get('action') in ('reinforce', 'supersede'):
            if target in seen_targets:
                continue
            seen_targets.add(target)
        unique.append(atom)
    rejected = len(unique) != len(event['atoms'])
    event['atoms'] = unique
    only_bot_evidence = not any(evidence_by_index[i].get('role') == 'user'
                                for a in unique for i in a['source_indices'])
    has_supersede = any(a.get('action') == 'supersede' for a in unique)
    has_review_atoms = any(a.get('review_required') for a in unique)
    if rejected or (event['action'] == 'add' and only_bot_evidence) or (event['action'] == 'add' and (has_supersede or has_review_atoms)):
        event['source_indices'] = sorted({i for a in unique for i in a['source_indices']})
        event['keywords'] = []
        event['recall_queries'] = []
        trusted_text = '；'.join(a['content'] for a in unique if not a.get('review_required'))
        review_text = '；'.join(a['content'] for a in unique if a.get('review_required'))
        if trusted_text:
            event['summary'] = trusted_text
        elif review_text:
            event['summary'] = '待审核记忆：' + review_text
        else:
            event['summary'] = '；'.join(a['content'] for a in unique)
    if event['action'] == 'update':
        old = db.execute('SELECT * FROM memories WHERE id=?', (parent,)).fetchone()
        if old is None:
            return None
        # Keep the old parent until the atom operations succeed; only new evidence
        # may change its factual text. A repeated old summary is not evidence.
        event['summary'] = old['content']
        event['keywords'] = []
        event['recall_queries'] = []
        if not any((a.get('action') == 'add' and not a.get('review_required')) or a.get('action') == 'supersede'
                   for a in unique):
            event['event_status'] = 'unspecified'
            event['importance'] = old['importance']
            event['participants'] = json.loads(old['participants'] or '[]')
            event['source'] = old['source']
            date_row = db.execute('SELECT event_date FROM memory_temporal WHERE memory_id=?', (parent,)).fetchone()
            event['event_date'] = date_row[0] if date_row else None
            event['temporal'] = dict(event.get('temporal') or {}, event_date=event['event_date'])
    return event


def _refresh_updated_summary(db, memory_id, new_facts, corrected):
    from modules.memory_bank.retrieval import effective_summary
    from modules.memory_bank.extractor import SUMMARY_LIMIT
    old = db.execute('SELECT category,scope,content FROM memories WHERE id=?', (memory_id,)).fetchone()
    deferred = False
    if corrected or new_facts:
        safe = effective_summary(db, memory_id, old['content'])
        if safe == old['content'] and not corrected and new_facts:
            # Commit new atoms and evidence first. A large pending update must
            # not replace the last usable prose with an ever-growing append.
            candidate = '；'.join(dict.fromkeys([safe, *new_facts])).strip('；')
            if len(candidate) <= SUMMARY_LIMIT:
                safe = candidate
            else:
                deferred = True
        # A correction/retirement always takes priority over size. Never
        # restore old prose containing a retired fact on compression failure.
    else:
        return False
    if not safe or safe == old['content']:
        return deferred
    if db.execute('SELECT 1 FROM memories WHERE id!=? AND category=? AND scope=? AND content=?',
                  (memory_id, old['category'], old['scope'], safe)).fetchone():
        safe = f'[事件#{memory_id}] ' + safe
    db.execute('UPDATE memories SET content=? WHERE id=?', (safe, memory_id))
    return deferred


def _record_correction_relation(db, new_memory_id, old_memory_id, old_atom_id,
                                new_atom_id, source_indices, evidence_by_index, now):
    """Record one event-to-event correction edge and retain per-atom lineage."""
    if int(new_memory_id) == int(old_memory_id):
        return
    human_indices = sorted({int(i) for i in source_indices
                            if i in evidence_by_index and evidence_by_index[i].get('role') == 'user'})
    if not human_indices:
        raise ValueError('跨事件纠正关系缺少真人证据索引')
    evidence_index = human_indices[0]
    row = db.execute(
        """SELECT id,metadata FROM memory_relations
           WHERE memory_id=? AND related_memory_id=? AND relation_type='correction_history'
             AND evidence_index=?""",
        (int(new_memory_id), int(old_memory_id), evidence_index),
    ).fetchone()
    correction = {
        'old_atom_id': int(old_atom_id),
        'new_atom_id': int(new_atom_id),
        'source_indices': human_indices,
    }
    if row:
        try:
            metadata = json.loads(row['metadata'] or '{}')
        except (TypeError, ValueError):
            metadata = {'legacy_metadata': row['metadata']}
        if not isinstance(metadata, dict):
            metadata = {'legacy_metadata': metadata}
        corrections = metadata.setdefault('corrections', [])
        if not isinstance(corrections, list):
            corrections = []
            metadata['corrections'] = corrections
        if correction not in corrections:
            corrections.append(correction)
        db.execute('UPDATE memory_relations SET status=?,metadata=? WHERE id=?',
                   ('corrected', json.dumps(metadata, ensure_ascii=False, separators=(',', ':')), row['id']))
    else:
        metadata = {'kind': 'atom_correction', 'corrections': [correction]}
        db.execute(
            """INSERT INTO memory_relations(
                   memory_id,related_memory_id,relation_type,status,evidence_index,metadata,created_at
               ) VALUES(?,?, 'correction_history','corrected',?,?,?)""",
            (int(new_memory_id), int(old_memory_id), evidence_index,
             json.dumps(metadata, ensure_ascii=False, separators=(',', ':')), now),
        )


def _refresh_parent_after_cross_correction(db, memory_id, now):
    """Remove superseded prose from the old parent without deleting its evidence."""
    from modules.memory_bank.retrieval import effective_summary

    parent = db.execute('SELECT category,scope,content FROM memories WHERE id=?', (memory_id,)).fetchone()
    if parent is None:
        return
    trusted = db.execute(
        """SELECT count(*) FROM memory_atoms WHERE parent_memory_id=?
           AND status IN ('active','dormant') AND review_required=0""", (memory_id,)
    ).fetchone()[0]
    review_rows = db.execute(
        """SELECT content FROM memory_atoms WHERE parent_memory_id=?
           AND status IN ('active','dormant') AND review_required=1 ORDER BY id LIMIT 8""", (memory_id,)
    ).fetchall()
    if trusted:
        safe = effective_summary(db, memory_id, parent['content'])
        if not safe:
            db.execute("UPDATE memories SET status='superseded',updated_at=? WHERE id=?", (now, memory_id))
            db.execute('DELETE FROM memory_documents_fts WHERE memory_id=?', (memory_id,))
            return
        clash = db.execute(
            'SELECT 1 FROM memories WHERE id!=? AND category=? AND scope=? AND content=? LIMIT 1',
            (memory_id, parent['category'], parent['scope'], safe),
        ).fetchone()
        if clash:
            safe = f'[事件#{memory_id}] ' + safe
        db.execute("UPDATE memories SET content=?,status='active',updated_at=? WHERE id=?",
                   (safe, now, memory_id))
    elif review_rows:
        safe = '待审核记忆：' + '；'.join(row['content'] for row in review_rows)
        db.execute("UPDATE memories SET content=?,status='review',updated_at=? WHERE id=?",
                   (safe, now, memory_id))
    else:
        # Keep the original parent and source evidence for audit, but make it
        # impossible for the fully superseded event to enter normal retrieval.
        db.execute("UPDATE memories SET status='superseded',updated_at=? WHERE id=?", (now, memory_id))
        db.execute('DELETE FROM memory_documents_fts WHERE memory_id=?', (memory_id,))
        return
    index_memory(db, memory_id)


def _insert_atom(db, memory_id, event, atom, evidence_by_index, now):
    action = atom.get('action', 'add')
    target_atom_id = atom.get('target_atom_id')
    if action == 'reinforce' and target_atom_id:
        target = db.execute("SELECT parent_memory_id FROM memory_atoms WHERE id=? AND status IN ('active','dormant') AND review_required=0", (target_atom_id,)).fetchone()
        if target and int(target['parent_memory_id']) == memory_id:
            new_sources = [i for i in atom['source_indices'] if evidence_by_index[i].get('role') == 'user'
                           and not db.execute('SELECT 1 FROM memory_atom_sources WHERE atom_id=? AND memory_id=? AND history_index=?',
                                              (target_atom_id, memory_id, i)).fetchone()]
            if not new_sources:
                return int(target_atom_id), 'unchanged', None
            if not _lifecycle.reinforce(db, int(target_atom_id), atom.get('confidence')):
                raise ValueError('无法强化已停用原子')
            for index in atom['source_indices']:
                db.execute('INSERT OR IGNORE INTO memory_atom_sources(atom_id,memory_id,history_index,relation) VALUES(?,?,?,?)',
                           (target_atom_id, memory_id, index, 'confirmation' if evidence_by_index[index].get('role') == 'user' else 'parent_context'))
            for alias in atom.get('recall_queries', []):
                db.execute('INSERT OR IGNORE INTO memory_aliases(memory_id,atom_id,alias,alias_type) VALUES(?,?,?,?)',
                           (memory_id, target_atom_id, alias, 'atom_recall'))
            index_atom(db, int(target_atom_id))
            return int(target_atom_id), 'reinforced', None
        raise ValueError('强化目标已失效或待审核')

    supersedes = None
    superseded_parent_id = None
    if action == 'supersede' and target_atom_id:
        old = _load_supersede_target(db, atom, event)
        if old is None:
            raise ValueError('纠正目标已不存在或已被取代')
        supersedes = int(old['id'])
        superseded_parent_id = int(old['parent_memory_id'])
        db.execute("UPDATE memory_atoms SET status='superseded' WHERE id=?", (supersedes,))
        db.execute('DELETE FROM memory_atoms_fts WHERE atom_id=?', (supersedes,))

    # A repeated observation is not reinforcement. This also handles duplicates
    # within an event or across multiple extracted events in the same transaction.
    duplicates = _atom_duplicate(db, memory_id, atom['content'])
    duplicate = next((row for row in duplicates if row['status'] in ('active','dormant')
                      and not row['review_required']), None)
    if duplicate and supersedes is None and not atom.get('review_required') and not event.get('review_required'):
        atom_id = int(duplicate['id'])
        if atom.get('evidence_relation') != 'confirmation' or not _has_new_human_evidence(atom, evidence_by_index):
            return atom_id, 'unchanged', None
        if not any(evidence_by_index[i].get('role') == 'user'
                   and not db.execute('SELECT 1 FROM memory_atom_sources WHERE atom_id=? AND memory_id=? AND history_index=?',
                                      (atom_id, memory_id, i)).fetchone()
                   for i in atom['source_indices']):
            return atom_id, 'unchanged', None
        _lifecycle.reinforce(db, atom_id, atom.get('confidence'))
        result = 'reinforced'
    else:
        atom_type = _atom_type(event['category'], event['event_status'], atom.get('atom_type'))
        importance = max(0.0, min(1.0, (float(atom.get('importance', event['importance'])) - 1.0) / 4.0))
        confidence = max(0.0, min(1.0, float(atom.get('confidence', 0.7))))
        if event.get('review_required') or atom.get('review_required'):
            confidence = min(confidence, 0.4)
        event_time = _event_date_epoch(event.get('event_date'))
        ttl, decay = compute_ttl(atom_type, importance, 0, event_time)
        retention = 'protected' if importance >= 0.75 else 'normal'
        metadata = {
            'evidence_type': atom.get('evidence_type') or event.get('evidence_type', 'unknown'),
            'evidence_relation': atom.get('evidence_relation', 'retelling'),
            'retention': retention,
            'review_required': bool(event.get('review_required') or atom.get('review_required')),
            'event_date': event.get('event_date'),
        }
        review_required = int(metadata['review_required'])
        status = AtomStatus.DORMANT.value if review_required else AtomStatus.ACTIVE.value
        cursor = db.execute(
            """INSERT INTO memory_atoms(parent_memory_id,atom_type,content,entities,importance,confidence,
               created_at,last_accessed_at,last_reinforced_at,event_time,ttl_days,expires_at,status,
               review_required,reinforcement_count,decay_type,metadata,supersedes_atom_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (memory_id, atom_type, atom['content'], json.dumps(atom.get('entities') or event['participants'], ensure_ascii=False),
             importance, confidence, now, now, None, event_time, ttl, now + ttl * 86400.0, status,
             review_required, 0, decay.value, json.dumps(metadata, ensure_ascii=False), supersedes),
        )
        atom_id = int(cursor.lastrowid)
        result = 'added'

    for index in atom['source_indices']:
        if index not in evidence_by_index:
            raise ValueError('原子引用的证据不在本批历史中')
        relation = atom.get('evidence_relation')
        link_type = ('direct' if relation == 'observation' else
                     relation if evidence_by_index[index].get('role') == 'user' else 'parent_context')
        db.execute('INSERT OR IGNORE INTO memory_atom_sources(atom_id,memory_id,history_index,relation) VALUES(?,?,?,?)',
                   (atom_id, memory_id, index, link_type))
    for alias in atom.get('recall_queries', []):
        db.execute('INSERT OR IGNORE INTO memory_aliases(memory_id,atom_id,alias,alias_type) VALUES(?,?,?,?)',
                   (memory_id, atom_id, alias, 'atom_recall'))
    index_atom(db, atom_id)
    correction = None
    if supersedes is not None and superseded_parent_id != int(memory_id):
        correction = {
            'old_parent_id': superseded_parent_id,
            'old_atom_id': supersedes,
            'new_atom_id': atom_id,
            'source_indices': list(atom['source_indices']),
        }
    return atom_id, result, correction


def save_batch(db, start, records, events, *, touched=None, summary_jobs=None):
    """Persist event summaries, atomic facts and evidence in one SQLite transaction."""
    if not isinstance(events, list):
        raise ValueError('记忆提取结果必须为列表')
    expected = next_evidence_index(db)
    if int(start) != expected:
        raise RuntimeError(f'证据游标不连续：expected={expected}, got={start}')
    evidence_by_index = {start + offset: row for offset, row in enumerate(records)}
    now = time.time()
    stats = {'events_added': 0, 'events_updated': 0, 'atoms_added': 0,
             'atoms_reinforced': 0, 'atoms_superseded': 0, 'forgotten': 0}
    for event in events:
        event = _prepare_event(db, event, evidence_by_index)
        if event is None:
            continue
        if event['action']=='add' and db.execute("SELECT 1 FROM memories WHERE category=? AND scope=? AND content=? AND status='forgotten'",(event['category'],event['scope'],event['summary'])).fetchone():
            # An explicitly forgotten identical event must not poison or stall the FIFO.
            continue
        memory_id, _ = _insert_event(db, event, evidence_by_index, now)
        if event['action'] == 'forget':
            stats['forgotten'] += 1
            continue
        if event['action'] == 'update':
            stats['events_updated'] += 1
        else:
            stats['events_added'] += 1
        new_facts = []
        corrected_in_parent = False
        cross_corrections = []
        for atom in event['atoms']:
            atom_id, result, correction = _insert_atom(db, memory_id, event, atom, evidence_by_index, now)
            if result == 'added':
                stats['atoms_added'] += 1
                if not atom.get('review_required') and not event.get('review_required'):
                    new_facts.append(atom['content'])
            elif result == 'reinforced':
                stats['atoms_reinforced'] += 1
            if atom.get('action') == 'supersede' and result == 'added':
                stats['atoms_superseded'] += 1
                if correction:
                    cross_corrections.append(correction)
                else:
                    corrected_in_parent = True
        old_parents = set()
        for correction in cross_corrections:
            _record_correction_relation(
                db, memory_id, correction['old_parent_id'], correction['old_atom_id'],
                correction['new_atom_id'], correction['source_indices'], evidence_by_index, now,
            )
            old_parents.add(correction['old_parent_id'])
        for old_parent_id in old_parents:
            _refresh_parent_after_cross_correction(db, old_parent_id, now)
            if touched is not None:
                touched.add(old_parent_id)
        deferred_summary = False
        if event['action'] == 'update':
            deferred_summary = _refresh_updated_summary(db, memory_id, new_facts, corrected_in_parent)
        if db.execute("SELECT 1 FROM memory_atoms WHERE parent_memory_id=? AND status IN ('active','dormant') AND review_required=0",(memory_id,)).fetchone():
            db.execute("UPDATE memories SET status='active' WHERE id=?",(memory_id,))
        elif event.get('review_required') or any(a.get('review_required') for a in event['atoms']):
            db.execute("UPDATE memories SET status='review' WHERE id=?",(memory_id,))
        index_memory(db, memory_id)
        if touched is not None:
            touched.add(memory_id)
        if summary_jobs is not None and (new_facts or corrected_in_parent):
            summary_jobs[memory_id] = bool(summary_jobs.get(memory_id) or deferred_summary)
    end = int(start) + len(records)
    db.execute('INSERT INTO extraction_batches(start_index,end_index,updated_at) VALUES(?,?,?)',
               (int(start), end, now))
    return stats


def run_lifecycle_maintenance():
    with connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        result = _lifecycle.run_maintenance(db)
        return result


def get_stats():
    with connection() as db:
        docs = db.execute('SELECT status,COUNT(*) FROM memories GROUP BY status').fetchall()
        atoms = db.execute('SELECT status,COUNT(*) FROM memory_atoms GROUP BY status').fetchall()
        types = db.execute('SELECT atom_type,COUNT(*) FROM memory_atoms GROUP BY atom_type').fetchall()
        return {
            'documents': {row[0]: int(row[1]) for row in docs},
            'atoms': {row[0]: int(row[1]) for row in atoms},
            'atom_types': {row[0]: int(row[1]) for row in types},
        }
