"""LivingMemory-style atom model and time-decay algorithms, adapted to QQbot."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AtomType(str, Enum):
    EPISODIC = "episodic"
    FACTUAL = "factual"
    RELATIONAL = "relational"
    PREFERENCE = "preference"
    PLANNED = "planned"
    UNKNOWN = "unknown"


class DecayType(str, Enum):
    LINEAR = "linear"
    EXPONENTIAL = "exponential"
    STEP = "step"


class AtomStatus(str, Enum):
    ACTIVE = "active"
    DORMANT = "dormant"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    FORGOTTEN = "forgotten"


# LivingMemory's TTL calculation is retained; only the type defaults are tuned
# for long-running character/story memory rather than generic chat sessions.
_ATOM_TTL_CONFIG: dict[AtomType, dict[str, Any]] = {
    AtomType.EPISODIC: {"base_ttl": 180, "decay_type": DecayType.EXPONENTIAL},
    AtomType.PLANNED: {"base_ttl": 7, "decay_type": DecayType.STEP},
    AtomType.FACTUAL: {"base_ttl": 365, "decay_type": DecayType.EXPONENTIAL},
    AtomType.RELATIONAL: {"base_ttl": 365, "decay_type": DecayType.LINEAR},
    AtomType.PREFERENCE: {"base_ttl": 180, "decay_type": DecayType.EXPONENTIAL},
    AtomType.UNKNOWN: {"base_ttl": 30, "decay_type": DecayType.EXPONENTIAL},
}


def compute_decay_score(decay_type: DecayType | str, ttl_days: float, days_since: float) -> float:
    """LivingMemory's linear/exponential/step temporal decay multiplier."""
    effective_ttl = max(1.0, float(ttl_days))
    days_since = max(0.0, float(days_since))
    decay_value = getattr(decay_type, "value", str(decay_type))
    if decay_value == DecayType.LINEAR.value:
        return max(0.0, 1.0 - days_since / effective_ttl)
    if decay_value == DecayType.STEP.value:
        return 1.0 if days_since <= effective_ttl else 0.05
    half_life = effective_ttl / 2.0
    return math.exp(-math.log(2) * days_since / max(0.5, half_life))


def compute_ttl(
    atom_type: AtomType | str,
    importance: float = 0.5,
    reinforcement_count: int = 0,
    event_time: float | None = None,
) -> tuple[float, DecayType]:
    """LivingMemory TTL formula: type base × importance × reinforcement."""
    atom_type = AtomType(atom_type)
    config = _ATOM_TTL_CONFIG.get(atom_type, _ATOM_TTL_CONFIG[AtomType.UNKNOWN])
    base_ttl = float(config["base_ttl"])
    decay_type = DecayType(config["decay_type"])
    if atom_type == AtomType.PLANNED and event_time is not None:
        days_until_event = max(0.0, (float(event_time) - time.time()) / 86400.0)
        base_ttl += days_until_event
    importance_factor = 0.5 + max(0.0, min(1.0, float(importance)))
    reinforcement_factor = 1.0 + min(0.5, max(0, int(reinforcement_count)) * 0.1)
    return max(1.0, base_ttl * importance_factor * reinforcement_factor), decay_type


@dataclass(slots=True)
class MemoryAtom:
    parent_memory_id: int
    atom_type: AtomType = AtomType.UNKNOWN
    content: str = ""
    entities: list[str] = field(default_factory=list)
    importance: float = 0.5
    confidence: float = 0.7
    created_at: float = field(default_factory=time.time)
    last_accessed_at: float = field(default_factory=time.time)
    last_reinforced_at: float | None = None
    event_time: float | None = None
    ttl_days: float = 30.0
    expires_at: float = 0.0
    status: AtomStatus = AtomStatus.ACTIVE
    reinforcement_count: int = 0
    decay_type: DecayType = DecayType.EXPONENTIAL
    metadata: dict[str, Any] = field(default_factory=dict)
    atom_id: int = 0
    supersedes_atom_id: int | None = None

    def compute_temporal_score(self, reference_time: float | None = None) -> float:
        reference_time = time.time() if reference_time is None else reference_time
        days_since = max(0.0, (reference_time - self.last_accessed_at) / 86400.0)
        return compute_decay_score(self.decay_type, self.ttl_days, days_since)

    def is_expired(self, reference_time: float | None = None) -> bool:
        reference_time = time.time() if reference_time is None else reference_time
        return bool(self.expires_at and reference_time >= self.expires_at)


__all__ = [
    "MemoryAtom", "AtomType", "DecayType", "AtomStatus",
    "compute_decay_score", "compute_ttl",
]
