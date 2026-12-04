# Schema v4: temporal evidence and conflict audit; v3 recall index; v2 archive generations. Memories retain IDs.
SCHEMA = '''
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS history_generations(id INTEGER PRIMARY KEY, created_at REAL NOT NULL, anchor_count INTEGER NOT NULL, anchor_fingerprint TEXT NOT NULL, retired_at REAL, closed_cursor INTEGER, closed_fingerprint TEXT);
CREATE TABLE IF NOT EXISTS extraction_batches(generation INTEGER NOT NULL REFERENCES history_generations(id), start_index INTEGER NOT NULL, end_index INTEGER NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, PRIMARY KEY(generation,start_index));
CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, category TEXT NOT NULL, scope TEXT NOT NULL, source TEXT NOT NULL, participants TEXT NOT NULL, content TEXT NOT NULL, keywords TEXT NOT NULL, importance INTEGER NOT NULL, event_status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active', UNIQUE(category,scope,content));
CREATE TABLE IF NOT EXISTS memory_sources(memory_id INTEGER NOT NULL REFERENCES memories(id), generation INTEGER NOT NULL REFERENCES history_generations(id), history_index INTEGER NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(memory_id,generation,history_index));
CREATE TABLE IF NOT EXISTS memory_terms(term TEXT NOT NULL, memory_id INTEGER NOT NULL REFERENCES memories(id), PRIMARY KEY(term,memory_id));
CREATE TABLE IF NOT EXISTS memory_recall_queries(memory_id INTEGER NOT NULL REFERENCES memories(id), query TEXT NOT NULL, PRIMARY KEY(memory_id,query));
CREATE TABLE IF NOT EXISTS memory_recall_terms(term TEXT NOT NULL, memory_id INTEGER NOT NULL REFERENCES memories(id), PRIMARY KEY(term,memory_id));
CREATE INDEX IF NOT EXISTS idx_memories_recall_category ON memories(status,category,importance DESC,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_recall_source ON memories(status,source,importance DESC,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_recall_state ON memories(status,event_status,importance DESC,updated_at DESC);
CREATE TABLE IF NOT EXISTS memory_temporal(memory_id INTEGER PRIMARY KEY REFERENCES memories(id), evidence_date TEXT, event_date TEXT, evidence_type TEXT NOT NULL DEFAULT 'unknown');
CREATE TABLE IF NOT EXISTS memory_conflicts(id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id), related_memory_id INTEGER NOT NULL REFERENCES memories(id), generation INTEGER NOT NULL REFERENCES history_generations(id), batch_start INTEGER NOT NULL, proposed_status TEXT NOT NULL, resolution TEXT NOT NULL, UNIQUE(memory_id,related_memory_id,generation,batch_start));
CREATE INDEX IF NOT EXISTS idx_memory_conflicts_related ON memory_conflicts(related_memory_id,resolution,proposed_status);
CREATE INDEX IF NOT EXISTS idx_memory_temporal_date ON memory_temporal(event_date,evidence_date);
CREATE TABLE IF NOT EXISTS summaries(generation INTEGER NOT NULL REFERENCES history_generations(id), batch_start INTEGER NOT NULL, content TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(generation,batch_start));
'''


def _ensure_legacy_schema(db):
    """Run inside BEGIN IMMEDIATE; no executescript (implicit commit)."""
    tables = ('extraction_batches', 'memory_sources', 'summaries')
    old = [table for table in tables if (cols := db.execute(f'PRAGMA table_info({table})').fetchall()) and 'generation' not in {col[1] for col in cols}]
    if old and len(old) != len(tables):
        raise RuntimeError('记忆数据库结构不完整，拒绝自动迁移')
    for table in old:
        db.execute(f'ALTER TABLE {table} RENAME TO {table}_v1')
    for statement in SCHEMA.split(';'):
        if statement.strip():
            db.execute(statement)
    meta = dict(db.execute('SELECT key,value FROM metadata'))
    if meta.get('version') not in (None, '1', '2', '3', '4'):
        raise RuntimeError('不支持的记忆数据库版本')
    if old:
        if 'cursor' in meta:
            if 'generation' in meta or meta.get('version') in ('2','3','4'):
                raise RuntimeError('历史世代元数据与旧表冲突')
            import time
            db.execute('INSERT INTO history_generations(id,created_at,anchor_count,anchor_fingerprint) VALUES(1,?,?,?)',
                       (time.time(), int(meta['cursor']), meta['fingerprint']))
            db.execute("INSERT INTO metadata VALUES('generation','1')")
        elif any(db.execute(f'SELECT 1 FROM {table}_v1 LIMIT 1').fetchone() for table in old):
            raise RuntimeError('旧记忆批次缺少历史进度，拒绝迁移')
        db.execute('INSERT INTO extraction_batches SELECT 1,start_index,end_index,fingerprint,status,attempts,updated_at FROM extraction_batches_v1')
        db.execute('INSERT INTO memory_sources SELECT memory_id,1,history_index,evidence FROM memory_sources_v1')
        db.execute('INSERT INTO summaries SELECT 1,batch_start,content,updated_at FROM summaries_v1')
        for table in old:
            db.execute(f'DROP TABLE {table}_v1')
    if 'cursor' in meta:
        current = db.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()
        if current is None or db.execute('SELECT 1 FROM history_generations WHERE id=? AND retired_at IS NULL', (int(current[0]),)).fetchone() is None:
            raise RuntimeError('记忆库缺少有效的当前历史世代')
    db.execute("INSERT INTO metadata VALUES('version','4') ON CONFLICT(key) DO UPDATE SET value='4'")


# v5: the only durable ordering is a monotonically increasing evidence index.
# No queue, archive cursor, fingerprint, or generation is persisted.
BATCH_SCHEMA = {
    'extraction_batches': 'CREATE TABLE extraction_batches(start_index INTEGER PRIMARY KEY, end_index INTEGER NOT NULL, updated_at REAL NOT NULL)',
    'memory_sources': 'CREATE TABLE memory_sources(memory_id INTEGER NOT NULL REFERENCES memories(id), history_index INTEGER NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(memory_id,history_index))',
    'memory_conflicts': 'CREATE TABLE memory_conflicts(id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id), related_memory_id INTEGER NOT NULL REFERENCES memories(id), batch_start INTEGER NOT NULL, proposed_status TEXT NOT NULL, resolution TEXT NOT NULL, UNIQUE(memory_id,related_memory_id,batch_start))',
    'summaries': 'CREATE TABLE summaries(batch_start INTEGER PRIMARY KEY, content TEXT NOT NULL, updated_at REAL NOT NULL)',
}


def ensure_schema(db):
    """One-time v4 -> v5 migration; preserve every committed memory/evidence."""
    has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone()
    if has_meta:
        row = db.execute("SELECT value FROM metadata WHERE key='version'").fetchone()
        if row and row[0] == '5':
            return
    # Legacy migration is only invoked once, never by the normal worker loop.
    _ensure_legacy_schema(db)
    db.execute('DROP INDEX IF EXISTS idx_memory_conflicts_related')
    for table, statement in BATCH_SCHEMA.items():
        db.execute(f'ALTER TABLE {table} RENAME TO {table}_legacy')
        db.execute(statement)
    # Some older databases contain evidence/terms for already deleted memories.
    # Preserve these rows verbatim outside the live index, where reused IDs cannot
    # accidentally attach them to an unrelated new memory.
    import json
    orphans = {
        'memory_sources_legacy': 'memory_id NOT IN (SELECT id FROM memories)',
        'memory_conflicts_legacy': 'memory_id NOT IN (SELECT id FROM memories) OR related_memory_id NOT IN (SELECT id FROM memories)',
        'memory_terms': 'memory_id NOT IN (SELECT id FROM memories)',
        'memory_recall_queries': 'memory_id NOT IN (SELECT id FROM memories)',
        'memory_recall_terms': 'memory_id NOT IN (SELECT id FROM memories)',
        'memory_temporal': 'memory_id NOT IN (SELECT id FROM memories)',
    }
    for table, condition in orphans.items():
        rows = db.execute(f'SELECT * FROM {table} WHERE {condition}').fetchall()
        if rows:
            columns = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
            db.execute('CREATE TABLE IF NOT EXISTS legacy_orphan_rows(source_table TEXT NOT NULL, payload TEXT NOT NULL)')
            db.executemany('INSERT INTO legacy_orphan_rows VALUES(?,?)', [(table.removesuffix('_legacy'),json.dumps(dict(zip(columns,row)),ensure_ascii=False)) for row in rows])
            db.execute(f'DELETE FROM {table} WHERE {condition}')
    offset = 0
    for (old_id,) in db.execute('SELECT id FROM history_generations ORDER BY id').fetchall():
        # Preserve source order within each legacy generation, with nonoverlapping
        # index ranges across generations. Unfinished batches are intentionally discarded.
        maximum = 0
        for table, column, extra in (
            ('extraction_batches','end_index'," AND status='completed'"),
            ('memory_sources','history_index+1',''),
            ('memory_conflicts','batch_start+1',''),
            ('summaries','batch_start+1',''),
        ):
            value = db.execute(f'SELECT max({column}) FROM {table}_legacy WHERE generation=?{extra}', (old_id,)).fetchone()[0]
            maximum = max(maximum, value or 0)
        db.execute("INSERT INTO extraction_batches SELECT start_index+?,end_index+?,updated_at FROM extraction_batches_legacy WHERE generation=? AND status='completed'", (offset,offset,old_id))
        db.execute('INSERT INTO memory_sources SELECT memory_id,history_index+?,evidence FROM memory_sources_legacy WHERE generation=?', (offset,old_id))
        db.execute('INSERT INTO memory_conflicts SELECT id,memory_id,related_memory_id,batch_start+?,proposed_status,resolution FROM memory_conflicts_legacy WHERE generation=?', (offset,old_id))
        db.execute('INSERT INTO summaries SELECT batch_start+?,content,updated_at FROM summaries_legacy WHERE generation=?', (offset,old_id))
        offset += maximum
    for table in BATCH_SCHEMA:
        db.execute(f'DROP TABLE {table}_legacy')
    db.execute('DROP TABLE history_generations')
    db.execute('CREATE INDEX idx_memory_conflicts_related ON memory_conflicts(related_memory_id,resolution,proposed_status)')
    db.execute("DELETE FROM metadata WHERE key IN ('cursor','fingerprint','generation')")
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise RuntimeError('记忆库迁移后仍有无效引用，已回滚')
    db.execute("UPDATE metadata SET value='5' WHERE key='version'")
