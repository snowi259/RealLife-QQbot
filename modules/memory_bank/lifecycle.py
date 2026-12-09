"""Lightweight LivingMemory-style atom lifecycle maintenance."""
from __future__ import annotations

import json
import sqlite3
import time

from modules.memory_bank.atoms import AtomStatus, AtomType, compute_ttl


class AtomLifecycleManager:
    """Owns atom reinforcement, decay, archive and delayed purge."""

    def __init__(self, forget_delay_days: float = 7.0, purge_delay_days: float = 30.0):
        self.forget_delay_days = max(1.0, float(forget_delay_days))
        self.purge_delay_days = max(self.forget_delay_days, float(purge_delay_days))

    @staticmethod
    def _reindex_atom(db: sqlite3.Connection, atom_id: int) -> None:
        from modules.memory_bank.retrieval import index_atom
        index_atom(db, atom_id)

    def reinforce(self, db: sqlite3.Connection, atom_id: int, new_confidence: float | None = None) -> bool:
        row = db.execute(
            "SELECT * FROM memory_atoms WHERE id=? AND status IN ('active','dormant') AND review_required=0",
            (atom_id,),
        ).fetchone()
        if row is None:
            return False
        now = time.time()
        count = int(row["reinforcement_count"]) + 1
        confidence = float(row["confidence"])
        if new_confidence is not None:
            confidence = confidence * 0.7 + max(0.0, min(1.0, float(new_confidence))) * 0.3
        ttl, decay = compute_ttl(row["atom_type"], row["importance"], count, row["event_time"])
        db.execute(
            """UPDATE memory_atoms SET reinforcement_count=?,confidence=?,ttl_days=?,expires_at=?,
               decay_type=?,last_accessed_at=?,last_reinforced_at=?,status='active' WHERE id=?""",
            (count, confidence, ttl, now + ttl * 86400.0, decay.value, now, now, atom_id),
        )
        self._reindex_atom(db, atom_id)
        return True

    def touch(self, db: sqlite3.Connection, atom_ids: list[int]) -> int:
        ids = sorted({int(value) for value in atom_ids if int(value) > 0})
        if not ids:
            return 0
        now = time.time()
        changed = 0
        for atom_id in ids:
            row = db.execute("SELECT * FROM memory_atoms WHERE id=? AND status IN ('active','dormant') AND review_required=0", (atom_id,)).fetchone()
            if row is None:
                continue
            if row["status"] == "dormant":
                ttl, decay = compute_ttl(row["atom_type"], row["importance"], row["reinforcement_count"], row["event_time"])
                db.execute(
                    "UPDATE memory_atoms SET status='active',last_accessed_at=?,ttl_days=?,expires_at=?,decay_type=? WHERE id=?",
                    (now, ttl, now + ttl * 86400.0, decay.value, atom_id),
                )
            elif now - float(row['last_accessed_at']) >= 86400:
                db.execute("UPDATE memory_atoms SET last_accessed_at=? WHERE id=?", (now, atom_id))
            else:
                continue
            changed += 1
        return changed

    def run_maintenance(self, db: sqlite3.Connection, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else float(now)
        result = {"expired": 0, "dormant": 0, "forgotten": 0, "purged": 0, "parents_forgotten": 0, "parents_purged": 0}

        # Expired high-value facts are archived (dormant), not destroyed.
        rows = db.execute(
            "SELECT id,parent_memory_id,importance,metadata FROM memory_atoms WHERE status='active' AND expires_at>0 AND expires_at<?",
            (now,),
        ).fetchall()
        affected = {int(row['parent_memory_id']) for row in rows}
        for row in rows:
            metadata = json.loads(row["metadata"] or "{}")
            protected = float(row["importance"]) >= 0.75 or metadata.get("retention") == "protected"
            status = AtomStatus.DORMANT.value if protected else AtomStatus.EXPIRED.value
            db.execute("UPDATE memory_atoms SET status=? WHERE id=?", (status, row["id"]))
            if not protected:
                db.execute('DELETE FROM memory_atoms_fts WHERE atom_id=?',(row['id'],))
            result["dormant" if protected else "expired"] += 1

        forget_cutoff = now - self.forget_delay_days * 86400.0
        forgotten = db.execute(
            "SELECT id FROM memory_atoms WHERE status='expired' AND expires_at<?", (forget_cutoff,)
        ).fetchall()
        if forgotten:
            ids = [int(row["id"]) for row in forgotten]
            marks = ",".join("?" for _ in ids)
            db.execute(f"DELETE FROM memory_atoms_fts WHERE atom_id IN ({marks})", ids)
            db.execute(f"UPDATE memory_atoms SET status='forgotten' WHERE id IN ({marks})", ids)
            result["forgotten"] = len(ids)

        purge_cutoff = now - (self.forget_delay_days + self.purge_delay_days) * 86400.0
        purge = db.execute(
            "SELECT id FROM memory_atoms WHERE status='forgotten' AND expires_at<?", (purge_cutoff,)
        ).fetchall()
        if purge:
            ids = [int(row["id"]) for row in purge]
            marks = ",".join("?" for _ in ids)
            db.execute(f"DELETE FROM memory_atoms_fts WHERE atom_id IN ({marks})", ids)
            affected.update(int(r[0]) for r in db.execute(f'SELECT DISTINCT parent_memory_id FROM memory_atoms WHERE id IN ({marks})',ids))
            # Rewrite the parent while retired atoms are still visible. After
            # deleting them, the old prose must not reappear as valid context.
            from modules.memory_bank.retrieval import effective_summary
            for parent_id in affected:
                parent = db.execute('SELECT content,status FROM memories WHERE id=?',(parent_id,)).fetchone()
                if parent and parent['status']=='active':
                    safe = effective_summary(db,parent_id,parent['content'])
                    if safe and safe!=parent['content']:
                        # Preserve uniqueness without altering the factual text.
                        clash=db.execute('SELECT 1 FROM memories WHERE id!=? AND category=(SELECT category FROM memories WHERE id=?) AND scope=(SELECT scope FROM memories WHERE id=?) AND content=?',(parent_id,parent_id,parent_id,safe)).fetchone()
                        if clash: safe=f'[事件#{parent_id}] '+safe
                        db.execute('UPDATE memories SET content=? WHERE id=?',(safe,parent_id))
            db.execute(f'UPDATE memory_atoms SET supersedes_atom_id=NULL WHERE supersedes_atom_id IN ({marks})',ids)
            db.execute(f"DELETE FROM memory_atoms WHERE id IN ({marks})", ids)
            result["purged"] = len(ids)

        # A parent event must not remain searchable after all of its facts have
        # expired, been forgotten or been superseded.
        stale_parents = db.execute(
            "SELECT m.id FROM memories m WHERE m.status='active' AND NOT EXISTS("
            "SELECT 1 FROM memory_atoms a WHERE a.parent_memory_id=m.id "
            "AND a.status IN ('active','dormant') AND a.review_required=0)"
        ).fetchall()
        if stale_parents:
            parent_ids = [int(row['id']) for row in stale_parents]
            marks = ','.join('?' for _ in parent_ids)
            db.execute(f"UPDATE memories SET status='forgotten',updated_at=? WHERE id IN ({marks})", [now, *parent_ids])
            db.execute(f"DELETE FROM memory_documents_fts WHERE memory_id IN ({marks})", parent_ids)
            result['parents_forgotten'] = len(parent_ids)

        # Evidence is retained through the atom's full forgotten delay. Once
        # every atom under a forgotten parent has been physically purged, its
        # source rows and aliases can also be removed to reclaim disk space.
        purge_parents = db.execute(
            "SELECT id FROM memories m WHERE status='forgotten' AND NOT EXISTS "
            "(SELECT 1 FROM memory_atoms a WHERE a.parent_memory_id=m.id)"
        ).fetchall()
        if purge_parents:
            parent_ids = [int(row['id']) for row in purge_parents]
            marks = ','.join('?' for _ in parent_ids)
            db.execute(f"DELETE FROM memory_sources WHERE memory_id IN ({marks})", parent_ids)
            db.execute(f"DELETE FROM memory_aliases WHERE memory_id IN ({marks})", parent_ids)
            db.execute(f"DELETE FROM memory_temporal WHERE memory_id IN ({marks})", parent_ids)
            db.execute(
                f"UPDATE memories SET content='[purged:' || id || ']',participants='[]',keywords='[]',source='purged',event_status='unspecified',status='purged',updated_at=? WHERE id IN ({marks})",
                [now, *parent_ids],
            )
            db.execute(f"DELETE FROM memory_documents_fts WHERE memory_id IN ({marks})", parent_ids)
            result['parents_purged'] = len(parent_ids)
        from modules.memory_bank.retrieval import index_memory
        for parent_id in affected:
            index_memory(db,parent_id)
        return result


__all__ = ["AtomLifecycleManager"]
