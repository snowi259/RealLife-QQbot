"""Atomic-memory schema. The shipped database is already version 6; no runtime migration."""

SCHEMA_VERSION = "6"

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extraction_batches(
    start_index INTEGER PRIMARY KEY,
    end_index INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memories(
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL,
    scope TEXT NOT NULL,
    source TEXT NOT NULL,
    participants TEXT NOT NULL,
    content TEXT NOT NULL,
    keywords TEXT NOT NULL,
    importance INTEGER NOT NULL,
    event_status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    UNIQUE(category,scope,content)
);
CREATE TABLE IF NOT EXISTS memory_sources(
    memory_id INTEGER NOT NULL REFERENCES memories(id),
    history_index INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    PRIMARY KEY(memory_id,history_index)
);
CREATE TABLE IF NOT EXISTS memory_temporal(
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id),
    evidence_date TEXT,
    event_date TEXT,
    evidence_type TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS memory_atoms(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    atom_type TEXT NOT NULL DEFAULT 'unknown',
    content TEXT NOT NULL,
    entities TEXT NOT NULL DEFAULT '[]',
    importance REAL NOT NULL DEFAULT 0.5,
    confidence REAL NOT NULL DEFAULT 0.7,
    created_at REAL NOT NULL,
    last_accessed_at REAL NOT NULL,
    last_reinforced_at REAL,
    event_time REAL,
    ttl_days REAL NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    review_required INTEGER NOT NULL DEFAULT 0,
    reinforcement_count INTEGER NOT NULL DEFAULT 0,
    decay_type TEXT NOT NULL DEFAULT 'exponential',
    metadata TEXT NOT NULL DEFAULT '{}',
    supersedes_atom_id INTEGER REFERENCES memory_atoms(id)
);
CREATE INDEX IF NOT EXISTS idx_atoms_parent ON memory_atoms(parent_memory_id,id);
CREATE INDEX IF NOT EXISTS idx_atoms_status_expires ON memory_atoms(status,expires_at);
CREATE INDEX IF NOT EXISTS idx_atoms_type_status ON memory_atoms(atom_type,status);
CREATE INDEX IF NOT EXISTS idx_memories_status_date ON memories(status,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sources_history ON memory_sources(history_index);
CREATE TABLE IF NOT EXISTS memory_atom_sources(
    atom_id INTEGER NOT NULL REFERENCES memory_atoms(id) ON DELETE CASCADE,
    memory_id INTEGER NOT NULL,
    history_index INTEGER NOT NULL,
    relation TEXT NOT NULL DEFAULT 'parent_context',
    PRIMARY KEY(atom_id,memory_id,history_index),
    FOREIGN KEY(memory_id,history_index) REFERENCES memory_sources(memory_id,history_index) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS memory_aliases(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    atom_id INTEGER REFERENCES memory_atoms(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    alias_type TEXT NOT NULL DEFAULT 'recall_query'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_alias_parent ON memory_aliases(memory_id,alias) WHERE atom_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_alias_atom ON memory_aliases(atom_id,alias) WHERE atom_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS memory_relations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL REFERENCES memories(id),
    related_memory_id INTEGER NOT NULL REFERENCES memories(id),
    relation_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    evidence_index INTEGER,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    UNIQUE(memory_id,related_memory_id,relation_type,evidence_index)
);
CREATE INDEX IF NOT EXISTS idx_memory_relations_related ON memory_relations(related_memory_id,relation_type,status);
CREATE TABLE IF NOT EXISTS legacy_orphan_rows(source_table TEXT NOT NULL,payload TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_atoms_fts USING fts5(content,atom_id UNINDEXED,tokenize='unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS memory_documents_fts USING fts5(content,memory_id UNINDEXED,tokenize='unicode61');
"""


def ensure_schema(db):
    """Create a fresh v6 database or validate the already migrated v6 database.

    Old schema migration deliberately does not run inside the bot. The release
    ships with its database already converted offline.
    """
    row = db.execute("SELECT value FROM metadata WHERE key='version'").fetchone() if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'"
    ).fetchone() else None
    if row and str(row[0]) != SCHEMA_VERSION:
        raise RuntimeError(f"记忆数据库版本不匹配：需要 v{SCHEMA_VERSION}，实际为 v{row[0]}；请使用随版本交付的数据库")
    if not row:
        for statement in SCHEMA.split(';'):
            if statement.strip():
                db.execute(statement)
        db.execute("INSERT INTO metadata(key,value) VALUES('version',?)", (SCHEMA_VERSION,))
        db.execute("INSERT INTO metadata(key,value) VALUES('history_cursor',?)",
                   ('{"position":0,"archive_id":null,"anchor":null}',))
        db.execute("PRAGMA user_version=6")
    else:
        required = ('memories','memory_sources','memory_atoms','memory_atom_sources','memory_aliases',
                    'memory_atoms_fts','memory_documents_fts','extraction_batches')
        existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        missing = [name for name in required if name not in existing]
        if missing:
            raise RuntimeError('v6 记忆数据库缺少必要结构：' + ', '.join(missing))
