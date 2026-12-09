"""LivingMemory-style BM25 retrieval and RRF fusion on local SQLite FTS5."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from modules.memory_bank.atoms import AtomType, compute_decay_score


_TOKEN_RE = re.compile(r'[\u3400-\u9fff]+|[a-zA-Z0-9_]+')
_STOP = {
    '什么','怎么','哪个','哪里','那个','这个','我们','你们','时候','事情','已经',
    '上次','之前','记得','今天','昨天','明天','一下','一个','还是','可以','觉得',
}
_STOP_CHARS = set('的了是我你他她它这那有无不吗呢啊呀吧喵和与及而但又就都也还在把被从向为对请要能会很最个些一二三几')
RRF_K = 60


def terms(text: str) -> list[str]:
    """Chinese-friendly tokens: whole CJK spans plus character bigrams."""
    found: set[str] = set()
    for part in _TOKEN_RE.findall(str(text or '').lower()):
        if re.fullmatch(r'[\u3400-\u9fff]+', part):
            if len(part) == 1:
                if part not in _STOP_CHARS:
                    found.add(part)
            else:
                if len(part) <= 4:
                    found.add(part)
                found.update(part[i:i + 2] for i in range(len(part) - 1))
                found.update(ch for ch in part if ch not in _STOP_CHARS)
        elif len(part) >= 2:
            found.add(part[:64])
    return sorted(token for token in found if token not in _STOP)[:160]


def fts_text(text: str) -> str:
    return ' '.join(terms(text))


def _match_query(query: str) -> str:
    tokens = terms(query)[:48]
    if not tokens:
        return ''
    return ' OR '.join('"' + token.replace('"', '""') + '"' for token in tokens)


def effective_summary(db, memory_id: int, original: str) -> str:
    # A parent summary must never resurrect a retired/uncertain fact.
    if db.execute("SELECT 1 FROM memory_atoms WHERE parent_memory_id=? AND (status NOT IN ('active','dormant') OR review_required=1) LIMIT 1", (memory_id,)).fetchone():
        # A safety rebuild is not semantic compression. Include every
        # surviving fact, not just an arbitrary first eight/500 characters.
        return '；'.join(dict.fromkeys(r[0] for r in db.execute(
            "SELECT content FROM memory_atoms WHERE parent_memory_id=? "
            "AND status IN ('active','dormant') AND review_required=0 ORDER BY id", (memory_id,))))
    return original


def index_memory(db, memory_id: int) -> None:
    row = db.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
    db.execute('DELETE FROM memory_documents_fts WHERE memory_id=?', (memory_id,))
    if row is None or row['status'] not in ('active','review'):
        return
    aliases = [r[0] for r in db.execute(
        'SELECT alias FROM memory_aliases WHERE memory_id=? AND atom_id IS NULL ORDER BY id', (memory_id,)
    )]
    participants = json.loads(row['participants'] or '[]')
    keywords = json.loads(row['keywords'] or '[]')
    summary = effective_summary(db, memory_id, row['content']) if row['status']=='active' else row['content']
    content = ' '.join([summary, *keywords, *participants, *aliases, row['category']])
    db.execute(
        'INSERT INTO memory_documents_fts(memory_id,content) VALUES(?,?)',
        (memory_id, fts_text(content)),
    )


def index_atom(db, atom_id: int) -> None:
    row = db.execute('SELECT * FROM memory_atoms WHERE id=?', (atom_id,)).fetchone()
    db.execute('DELETE FROM memory_atoms_fts WHERE atom_id=?', (atom_id,))
    if row is None or row['status'] not in ('active', 'dormant'):
        return
    aliases = [r[0] for r in db.execute(
        'SELECT alias FROM memory_aliases WHERE atom_id=? ORDER BY id', (atom_id,)
    )]
    entities = json.loads(row['entities'] or '[]')
    content = ' '.join([row['content'], *entities, *aliases])
    db.execute('INSERT INTO memory_atoms_fts(atom_id,content) VALUES(?,?)', (atom_id, fts_text(content)))


def rebuild_indexes(db) -> dict[str, int]:
    db.execute('DELETE FROM memory_atoms_fts')
    db.execute('DELETE FROM memory_documents_fts')
    docs = db.execute("SELECT id FROM memories WHERE status IN ('active','review') ORDER BY id").fetchall()
    atoms = db.execute("SELECT id FROM memory_atoms WHERE status IN ('active','dormant') ORDER BY id").fetchall()
    for row in docs:
        index_memory(db, int(row[0]))
    for row in atoms:
        index_atom(db, int(row[0]))
    return {'documents': len(docs), 'atoms': len(atoms)}


def _bm25(db, table: str, id_column: str, query: str, limit: int, *, include_review=False) -> list[int]:
    match = _match_query(query)
    if not match:
        return []
    if table not in ('memory_atoms_fts', 'memory_documents_fts'):
        raise ValueError('invalid FTS table')
    if id_column not in ('atom_id', 'memory_id'):
        raise ValueError('invalid FTS id column')
    try:
        rows = db.execute(
            f'SELECT {table}.{id_column},bm25({table}) AS score FROM {table} '
            + ('JOIN memory_atoms a ON a.id=memory_atoms_fts.atom_id JOIN memories m ON m.id=a.parent_memory_id ' if table=='memory_atoms_fts' else 'JOIN memories m ON m.id=memory_documents_fts.memory_id ')
            + f'WHERE {table} MATCH ? '
            + ("AND m.status IN ('active','review') " if include_review else "AND m.status='active' " + ("AND a.review_required=0 AND a.status IN ('active','dormant') " if table=='memory_atoms_fts' else ''))
            + 'ORDER BY score ASC LIMIT ?',
            (match, int(limit)),
        ).fetchall()
        return [int(row[0]) for row in rows]
    except Exception:
        return []


def _add_rank(scores: dict[int, float], item_id: int, rank: int, weight: float = 1.0) -> None:
    scores[item_id] = scores.get(item_id, 0.0) + weight / (RRF_K + rank + 1)



def hybrid_retrieve(db, query: str, actor: str, limit: int, *, recent=(), trace=None) -> list[dict]:
    """Fuse atom BM25, parent-event BM25 and bounded recent-context BM25.

    A hit on one atom expands to a few sibling facts from the same parent event,
    preserving the event's causal sequence without loading the whole database.
    """
    if limit <= 0 or not str(query or '').strip():
        return []
    scores: dict[int, float] = {}
    channels: dict[int, set[str]] = {}

    def add_atom_rank(atom_id: int, rank: int, channel: str, weight: float = 1.0):
        _add_rank(scores, atom_id, rank, weight)
        channels.setdefault(atom_id, set()).add(channel)

    atom_hits = _bm25(db, 'memory_atoms_fts', 'atom_id', query, 40)
    doc_hits = _bm25(db, 'memory_documents_fts', 'memory_id', query, 24)
    for rank, atom_id in enumerate(atom_hits):
        add_atom_rank(atom_id, rank, 'atom_bm25')

    # A parent-summary hit contributes to its facts, with a small sibling rank
    # penalty. This is the document route of LivingMemory's dual-route design.
    for doc_rank, memory_id in enumerate(doc_hits):
        sibling_rows = db.execute(
            """SELECT id FROM memory_atoms WHERE parent_memory_id=?
               AND status IN ('active','dormant') AND review_required=0
               ORDER BY importance DESC,id ASC LIMIT 5""",
            (memory_id,),
        ).fetchall()
        for sibling_rank, sibling in enumerate(sibling_rows):
            add_atom_rank(int(sibling['id']), doc_rank + sibling_rank, 'document_bm25', 0.8)

    recent_queries = [str(item) for item in tuple(recent)[-4:] if isinstance(item, str) and item.strip()]
    for recent_rank, recent_query in enumerate(reversed(recent_queries)):
        hits = _bm25(db, 'memory_atoms_fts', 'atom_id', recent_query, 12)
        for rank, atom_id in enumerate(hits):
            add_atom_rank(atom_id, rank + recent_rank * 2, 'recent_context', 0.45)

    if not scores:
        if trace is not None:
            trace.update(mode='bm25+rrf', candidates=0, channels={}, selected_ids=[])
        return []

    now = time.time()
    query_terms = set(terms(query))
    event_terms_cache: dict[int, set[str]] = {}
    ranked = []
    for atom_id, rrf_score in scores.items():
        row = db.execute(
            """SELECT a.*,m.category,m.scope,m.source,m.participants,m.content AS event_summary,
                      m.event_status,m.importance AS event_importance,m.status AS event_memory_status,
                      t.event_date,t.evidence_date,t.evidence_type
               FROM memory_atoms a JOIN memories m ON m.id=a.parent_memory_id
               LEFT JOIN memory_temporal t ON t.memory_id=m.id
               WHERE a.id=? AND m.status='active' AND a.status IN ('active','dormant')
                     AND a.review_required=0""",
            (atom_id,),
        ).fetchone()
        if row is None:
            continue
        atom_metadata = json.loads(row['metadata'] or '{}')
        event_date = row['event_date'] or atom_metadata.get('event_date')
        age_days = max(0.0, (now - float(row['last_accessed_at'])) / 86400.0)
        temporal_score = compute_decay_score(row['decay_type'], row['ttl_days'], age_days)
        if row['status'] == 'dormant':
            temporal_score = max(0.05, temporal_score)
        importance_factor = 0.8 + 0.2 * max(0.0, min(1.0, float(row['importance'])))
        status_factor = 0.85 if row['status'] == 'dormant' else 1.0
        memory_id = int(row['parent_memory_id'])
        if memory_id not in event_terms_cache:
            parent = db.execute('SELECT content,keywords,participants FROM memories WHERE id=?', (memory_id,)).fetchone()
            siblings = db.execute("SELECT content FROM memory_atoms WHERE parent_memory_id=? AND status IN ('active','dormant') AND review_required=0", (memory_id,)).fetchall()
            aliases = db.execute('SELECT alias FROM memory_aliases WHERE memory_id=?', (memory_id,)).fetchall()
            parent_text = ' '.join([parent['content'], parent['keywords'], parent['participants'],
                                    *[x['content'] for x in siblings], *[x['alias'] for x in aliases]]) if parent else ''
            event_terms_cache[memory_id] = set(terms(parent_text))
        coverage = (len(query_terms.intersection(event_terms_cache[memory_id])) / max(1, len(query_terms)))
        coverage_factor = 0.35 + 0.65 * coverage
        final_score = rrf_score * temporal_score * importance_factor * status_factor * coverage_factor
        ranked.append((final_score, atom_id, row, event_date, atom_metadata, coverage))

    ranked.sort(key=lambda item: (item[0], item[2]['importance'], item[1]), reverse=True)
    grouped: dict[int, dict] = {}
    selected_atom_ids: list[int] = []
    for score, atom_id, row, event_date, atom_metadata, coverage in ranked:
        memory_id = int(row['parent_memory_id'])
        if memory_id not in grouped:
            if len(grouped) >= limit:
                continue
            grouped[memory_id] = {
                'id': memory_id,
                'category': row['category'],
                'scope': row['scope'],
                'source': row['source'],
                'participants': json.loads(row['participants'] or '[]'),
                'content': row['event_summary'],
                'event_status': row['event_status'],
                'importance': int(row['event_importance']),
                'event_date': event_date,
                'evidence_date': row['evidence_date'],
                'evidence_type': row['evidence_type'],
                'facts': [],
                '_seen': set(),
                '_score': score,
                'match_coverage': round(coverage, 3),
            }
        event = grouped[memory_id]
        if atom_id in event['_seen'] or len(event['facts']) >= 5:
            continue
        event['_seen'].add(atom_id)
        fact = {
            'id': atom_id,
            'type': row['atom_type'],
            'content': row['content'],
            'entities': json.loads(row['entities'] or '[]'),
            'importance': round(float(row['importance']), 3),
            'confidence': round(float(row['confidence']), 3),
            'status': row['status'],
            'evidence_type': atom_metadata.get('evidence_type', row['evidence_type'] or 'unknown'),
            'source_linkage': atom_metadata.get('source_linkage','direct'),
        }
        event['facts'].append(fact)
        selected_atom_ids.append(atom_id)

    # Event expansion: add a few sibling facts even when only one fact matched.
    # This is what keeps a multi-step scene understandable to the chat model.
    for memory_id, event in grouped.items():
        if len(event['facts']) < 5:
            existing = event['_seen']
            siblings = db.execute(
                """SELECT id,atom_type,content,entities,importance,confidence,status,metadata
                   FROM memory_atoms WHERE parent_memory_id=? AND status IN ('active','dormant')
                     AND review_required=0 ORDER BY importance DESC,id ASC LIMIT 8""",
                (memory_id,),
            ).fetchall()
            for sibling in siblings:
                atom_id = int(sibling['id'])
                if atom_id in existing:
                    continue
                existing.add(atom_id)
                meta = json.loads(sibling['metadata'] or '{}')
                event['facts'].append({
                    'id': atom_id,
                    'type': sibling['atom_type'],
                    'content': sibling['content'],
                    'entities': json.loads(sibling['entities'] or '[]'),
                    'importance': round(float(sibling['importance']), 3),
                    'confidence': round(float(sibling['confidence']), 3),
                    'status': sibling['status'],
                    'evidence_type': meta.get('evidence_type', 'unknown'),
                    'source_linkage': meta.get('source_linkage','direct'),
                })
                selected_atom_ids.append(atom_id)
                if len(event['facts']) >= 5:
                    break
        event.pop('_seen', None)
        event.pop('_score', None)
        event['content'] = effective_summary(db, memory_id, event['content'])

    results = list(grouped.values())
    if trace is not None:
        trace.update(
            mode='bm25+rrf',
            candidates=len(scores),
            channels={mid: sorted({ch for atom_id, chs in channels.items()
                                   if (r := db.execute('SELECT parent_memory_id FROM memory_atoms WHERE id=?', (atom_id,)).fetchone()) and int(r[0]) == mid
                                   for ch in chs}) for mid in grouped},
            selected_ids=[item['id'] for item in results],
            selected_atom_ids=sorted(set(selected_atom_ids)),
        )
    return results


def related_candidates(db, records, limit: int = 5, *, recent=()) -> list[dict]:
    query = ' '.join(str(row.get('content', '')) for row in records if isinstance(row, dict))
    if not query.strip():
        return []
    results = hybrid_retrieve(db, query, '', limit, recent=recent)
    # Reserve at most one of the existing five candidate slots for a matching
    # review document/atom. It can be corrected, but never goes to chat.
    review_hits = _bm25(db, 'memory_documents_fts', 'memory_id', query, limit*3, include_review=True)
    review_atoms = _bm25(db, 'memory_atoms_fts', 'atom_id', query, 20, include_review=True)
    atom_review = next((r[0] for aid in review_atoms if (r := db.execute("SELECT parent_memory_id FROM memory_atoms WHERE id=? AND review_required=1 AND status IN ('active','dormant')",(aid,)).fetchone())), None)
    review_id = atom_review if atom_review is not None else next((mid for mid in review_hits if db.execute("SELECT 1 FROM memories m WHERE m.id=? AND (m.status='review' OR EXISTS(SELECT 1 FROM memory_atoms a WHERE a.parent_memory_id=m.id AND a.review_required=1 AND a.status IN ('active','dormant')))", (mid,)).fetchone()), None)
    if review_id is not None and all(item['id'] != review_id for item in results):
        row = db.execute('SELECT m.*,t.event_date FROM memories m LEFT JOIN memory_temporal t ON t.memory_id=m.id WHERE m.id=?',(review_id,)).fetchone()
        results = results[:max(0,limit-1)] + [{'id':review_id,'category':row['category'],'scope':row['scope'],'participants':json.loads(row['participants']),'importance':row['importance'],'content':row['content'],'event_status':row['event_status'],'event_date':row['event_date'],'facts':[]}]
    candidates = []
    for item in results:
        review_facts = [dict(id=r['id'],type=r['atom_type'],content=r['content'],
                             entities=json.loads(r['entities'] or '[]'),review_required=True)
                        for r in db.execute("SELECT id,atom_type,content,entities FROM memory_atoms WHERE parent_memory_id=? AND review_required=1 AND status IN ('active','dormant') ORDER BY id LIMIT 2",(item['id'],))]
        candidates.append({
            'id': item['id'],
            'category': item['category'],
            'scope': item['scope'],
            'participants': item['participants'],
            'importance': item['importance'],
            'summary': item['content'],
            'review_required': bool(review_facts),
            'event_status': item['event_status'],
            'event_date': item['event_date'],
            'facts': [{'id': fact['id'], 'type': fact['type'], 'content': fact['content'],
                       'entities': fact.get('entities', [])}
                      for fact in item['facts'][:max(0,5-len(review_facts))]] + review_facts,
        })
    return candidates


__all__ = ['terms', 'fts_text', 'index_memory', 'index_atom', 'rebuild_indexes', 'hybrid_retrieve', 'related_candidates']
