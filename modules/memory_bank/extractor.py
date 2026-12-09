"""One-call-per-batch event and atomic-fact extraction."""
from __future__ import annotations

from modules import prompts as p
import json
import re

from modules import settings
from modules.context.budget import input_budget, size_messages
from modules.memory_bank.temporal import record_date, metadata as temporal_metadata


# Shared semantic instructions for extraction, updates and compression.
MEMORY_SEMANTICS = p.MEMORY_SEMANTICS_PROMPT
COMPRESSION_RULES = p.MEMORY_COMPRESSION_PROMPT + "\n" + MEMORY_SEMANTICS
PROMPT = p.MEMORY_EXTRACTION_PROMPT + "\n\n" + MEMORY_SEMANTICS


_CATEGORIES = {'preference','habit','fact','promise','experience','relationship','event','unfinished','roleplay'}
_SCOPES = {'reported','roleplay','dialogue'}
_STATES = {'pending','ongoing','completed','cancelled','unspecified'}
_EVIDENCE_TYPES = {'direct_statement','roleplay_action','dialogue','speculation'}
_ATOM_TYPES = {'episodic','factual','relational','preference','planned','unknown'}
_EVIDENCE_RELATIONS = {'observation', 'confirmation', 'correction', 'retelling'}
_FORGET_CUES = re.compile(r'(?:请|帮我|麻烦|把|我想让你|我希望你).{0,12}(?:忘掉|忘记|删除|清除)|(?:忘掉这条记忆|忘记这条记忆|删除这条记忆|清除这条记忆|不再记住|不要再记住)')
_FORGET_NEGATION = re.compile(r'不要忘记|别忘记|不能忘记|不许忘记|不要删除|别删除|不能删除|不想删除|不要清除|别清除|不能清除|不想清除|不要忘掉|别忘掉|不能忘掉|不想忘记')


def _clean_json(raw: str) -> str:
    raw = str(raw or '').strip()
    if raw.startswith('```') and raw.endswith('```'):
        raw = raw.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    return raw


def _entity_keys(values):
    if not isinstance(values, list):
        return set()
    return {re.sub(r'\s+', '', value).casefold() for value in values
            if isinstance(value, str) and value.strip()}


def _correction_candidate_matches(candidate, scope, atom_type, entities):
    """Conservative parser-side guard; storage repeats every check against SQLite."""
    if not isinstance(candidate, dict) or candidate.get('scope') != scope:
        return False
    old_type = candidate.get('type')
    if not isinstance(old_type, str) or old_type != atom_type:
        return False
    old_entities = _entity_keys(candidate.get('entities'))
    new_entities = _entity_keys(entities)
    return bool(old_entities and new_entities and old_entities.intersection(new_entities))


def parse_result(raw, records, related_memories=()):
    obj = json.loads(_clean_json(raw))
    if not isinstance(obj, dict) or not isinstance(obj.get('events'), list):
        raise ValueError('原子记忆输出结构错误')
    if len(obj['events']) > 6:
        raise ValueError('事件数量超限')
    allowed_memory_ids = {int(row['id']) for row in related_memories if isinstance(row, dict) and type(row.get('id')) is int}
    allowed_atom_ids = {
        int(fact['id']) for row in related_memories if isinstance(row, dict)
        for fact in row.get('facts', []) if isinstance(fact, dict) and type(fact.get('id')) is int
    }
    atom_parent_ids = {
        int(fact['id']): int(row['id']) for row in related_memories if isinstance(row, dict)
        for fact in row.get('facts', []) if isinstance(fact, dict) and type(fact.get('id')) is int
    }
    atom_candidates = {
        int(fact['id']): {
            'parent_memory_id': int(row['id']),
            'scope': row.get('scope'),
            'type': fact.get('type'),
            'entities': fact.get('entities', []),
        }
        for row in related_memories if isinstance(row, dict) and type(row.get('id')) is int
        for fact in row.get('facts', []) if isinstance(fact, dict) and type(fact.get('id')) is int
    }
    candidates = {row['id']: row for row in related_memories if isinstance(row, dict) and type(row.get('id')) is int}
    result = []
    total_atoms = 0
    for event in obj['events']:
        if not isinstance(event, dict):
            raise ValueError('无效事件')
        action = event.get('action', 'add')
        if action not in ('add', 'update', 'forget'):
            raise ValueError('未知事件操作')
        target = event.get('related_memory_id')
        if action in ('update', 'forget') and (type(target) is not int or target not in allowed_memory_ids):
            raise ValueError('事件更新目标不在本批候选记忆中')
        indices = event.get('source_indices')
        if not isinstance(indices, list) or not indices or any(type(i) is not int or i not in records for i in indices):
            raise ValueError('事件证据缺失或越界')
        indices = sorted(set(indices))
        # Atom evidence rows have a composite FK to memory_sources(memory_id, history_index).
        # Therefore every atom's valid source index must also exist on its parent event.
        # Models sometimes cite a valid batch record for an atom but omit it from the
        # event-level source_indices; normalize the parent evidence set before persistence.
        atoms_for_evidence = event.get('atoms', [])
        if isinstance(atoms_for_evidence, list):
            atom_evidence_indices = set()
            for atom_for_evidence in atoms_for_evidence:
                if not isinstance(atom_for_evidence, dict):
                    continue
                atom_source_indices = atom_for_evidence.get('source_indices')
                if isinstance(atom_source_indices, list):
                    if any(type(i) is not int or i not in records for i in atom_source_indices):
                        raise ValueError('原子事实必须引用本批次中的有效原始证据')
                    atom_evidence_indices.update(atom_source_indices)
            indices = sorted(set(indices) | atom_evidence_indices)
        evidence = [records[i] for i in indices]
        if action == 'forget':
            if not any(row.get('role') == 'user' and _FORGET_CUES.search(row.get('content', '')) and not _FORGET_NEGATION.search(row.get('content', '')) for row in evidence):
                raise ValueError('forget 操作没有明确的用户删除请求')
            result.append({'action': action, 'related_memory_id': target, 'source_indices': indices, 'atoms': []})
            continue

        category = event.get('category')
        scope = event.get('scope')
        state = event.get('event_status', 'unspecified')
        evidence_type = event.get('evidence_type', 'dialogue')
        summary = event.get('summary')
        importance = event.get('importance', 2)
        if category not in _CATEGORIES or scope not in _SCOPES or state not in _STATES or evidence_type not in _EVIDENCE_TYPES:
            raise ValueError('事件类型或状态无效')
        review_required = event.get('review_required') is True
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError(f'events[{len(result)}].summary 必须是非空字符串；实际类型={type(summary).__name__}')
        summary = summary.strip()
        if type(importance) is not int or not 1 <= importance <= 5:
            raise ValueError('事件重要程度无效')
        participants = event.get('participants', [])
        if not isinstance(participants, list) or any(not isinstance(x, str) for x in participants):
            raise ValueError('事件参与者格式无效')
        participants = sorted(set(x.strip() for x in participants if x.strip()))
        # Keep the evidence speakers as participants without guessing the event subject.
        participants = sorted(set(participants) | {row.get('bot_name') for row in evidence if row.get('role') == 'assistant' and row.get('bot_name')} | ({'真人'} if any(row.get('role') == 'user' for row in evidence) else set()))
        if action == 'add' and scope == 'reported' and not any(row.get('role') == 'user' for row in evidence):
            scope = 'dialogue'
        keywords = event.get('keywords', [])
        if not isinstance(keywords, list) or any(not isinstance(x, str) for x in keywords):
            raise ValueError('事件关键词格式无效')
        keywords = list(dict.fromkeys(x.strip()[:40] for x in keywords if x.strip()))[:12]
        aliases = event.get('recall_queries', [])
        if not isinstance(aliases, list):
            aliases = []
        aliases = list(dict.fromkeys(x.strip()[:80] for x in aliases if isinstance(x, str) and 4 <= len(x.strip()) <= 80))[:3]
        temporal = temporal_metadata(event, evidence, records)
        if action == 'update':
            old = candidates[target]
            if any(old.get(k) is not None and old[k] != v for k, v in [('category', category), ('scope', scope)]):
                raise ValueError('update 的 category/scope 必须与候选事件一致；独立事件请 add')
            if old.get('event_date') and temporal.get('event_date') and old['event_date'] != temporal['event_date']:
                raise ValueError('update 日期与候选事件不同；延续旧事件请保留旧日期，独立事件请 add')
        if temporal.get('event_date') and not summary.startswith(temporal['event_date']):
            summary = temporal['event_date'] + '，' + summary
        if any(row.get('important') is True for row in evidence):
            importance = max(4, importance)
        atoms = event.get('atoms', [])
        if not isinstance(atoms, list) or not atoms or len(atoms) > 5:
            raise ValueError('事件必须包含1至5条原子事实')
        clean_atoms = []
        for atom in atoms:
            if not isinstance(atom, dict):
                raise ValueError('无效原子事实')
            atom_action = atom.get('action', 'add')
            target_atom = atom.get('target_atom_id')
            if atom_action not in ('add', 'reinforce', 'supersede'):
                raise ValueError('未知原子操作')
            atom_type = atom.get('atom_type', 'unknown')
            content = atom.get('content')
            if atom_type not in _ATOM_TYPES or not isinstance(content, str) or not content.strip():
                raise ValueError(f'events[{len(result)}].atoms[{len(clean_atoms)}] 类型无效或 content 不是非空字符串')
            atom_indices = atom.get('source_indices')
            if not isinstance(atom_indices, list) or not atom_indices or any(type(i) is not int or i not in indices for i in atom_indices):
                raise ValueError('原子事实必须引用所属事件的原始证据')
            atom_evidence_type = atom.get('evidence_type', evidence_type)
            if atom_evidence_type not in _EVIDENCE_TYPES:
                raise ValueError('原子证据类型无效')
            evidence_relation = atom.get('evidence_relation')
            if evidence_relation not in _EVIDENCE_RELATIONS:
                raise ValueError('原子证据关系缺失或无效')
            atom_importance = atom.get('importance', importance)
            confidence = atom.get('confidence', 0.7)
            if type(atom_importance) is not int or not 1 <= atom_importance <= 5:
                raise ValueError('原子重要程度无效')
            if type(confidence) not in (int, float) or not 0 <= float(confidence) <= 1:
                raise ValueError('原子置信度无效')
            entities = atom.get('entities', participants)
            if not isinstance(entities, list) or any(not isinstance(x, str) for x in entities):
                raise ValueError('原子实体格式无效')
            entities = sorted(set(x.strip() for x in entities if x.strip()))
            atom_indices = sorted(set(atom_indices))
            human_evidence = any(records[i].get('role') == 'user' for i in atom_indices)
            direct_human_correction = (
                atom_evidence_type == 'direct_statement'
                and evidence_relation == 'correction'
                and human_evidence
            )
            atom_review_required = atom.get('review_required') is True
            if atom_action == 'reinforce':
                if (type(target_atom) is not int or target_atom not in allowed_atom_ids
                        or action != 'update' or atom_parent_ids.get(target_atom) != target):
                    raise ValueError('reinforce 必须指向同一父事件中的候选原子')
            elif atom_action == 'supersede':
                target_info = atom_candidates.get(target_atom) if type(target_atom) is int else None
                compatible = (
                    direct_human_correction
                    and not atom_review_required
                    and not review_required
                    and _correction_candidate_matches(target_info, scope, atom_type, entities)
                )
                if not compatible:
                    # A malformed or ambiguous correction is retained for review;
                    # it must never silently retire an existing fact.
                    atom_action, target_atom = 'add', None
                    atom_review_required = True
            elif evidence_relation in ('confirmation', 'correction') and not atom_review_required:
                # Confirmation/correction without a valid target is not a new
                # verified observation. Keep it quarantined instead.
                atom_review_required = True
            atom_aliases = atom.get('recall_queries', [])
            if not isinstance(atom_aliases, list):
                atom_aliases = []
            atom_aliases = list(dict.fromkeys(x.strip()[:80] for x in atom_aliases if isinstance(x, str) and 4 <= len(x.strip()) <= 80))[:2]
            if any(row.get('important') is True for row in evidence):
                atom_importance = max(4, atom_importance)
            if atom_review_required and atom_action != 'add':
                atom_action, target_atom = 'add', None
            clean_atoms.append({
                'action': atom_action,
                'target_atom_id': target_atom,
                'atom_type': atom_type,
                'content': content.strip(),
                'entities': sorted(set(x.strip() for x in entities if x.strip())),
                'importance': atom_importance,
                'confidence': float(confidence),
                'evidence_type': atom_evidence_type,
                'evidence_relation': evidence_relation,
                'source_indices': atom_indices,
                'review_required': atom_review_required,
                'recall_queries': atom_aliases,
            })
        total_atoms += len(clean_atoms)
        # Explicitly uncertain event summaries are quarantined; otherwise only
        # uncertain atoms are hidden. The valid siblings remain retrievable.
        if review_required:
            for atom in clean_atoms:
                atom['review_required'] = True
        if action == 'update' and review_required:
            # Preserve uncertain output as a separate review record; never replace
            # an existing trusted event with a partially supported summary.
            action = 'add'
            target = None
            for atom in clean_atoms:
                atom['action'] = 'add'
                atom['target_atom_id'] = None
        result.append({
            'action': action,
            'related_memory_id': target,
            'category': category,
            'scope': scope,
            'source': 'shared_experience' if any(row.get('source') == 'autonomous' for row in evidence) and any(row.get('role') == 'user' for row in evidence) else ('autonomous_dialogue' if any(row.get('source') == 'autonomous' for row in evidence) else 'owner_dialogue'),
            'participants': participants,
            'summary': summary.strip(),
            'keywords': keywords,
            'importance': importance,
            'event_status': state,
            'evidence_type': evidence_type,
            'source_indices': indices,
            'temporal': temporal,
            'event_date': temporal.get('event_date'),
            'review_required': review_required,
            'recall_queries': aliases,
            'atoms': clean_atoms,
        })
    if total_atoms > 24:
        raise ValueError('原子事实总数超限')
    return result


# A soft trigger for consolidation, never a maximum accepted summary length.
SUMMARY_LIMIT = 500


def summary_tool():
    properties = {
        'summary': {'type': 'string'},
        'covered_atom_ids': {'type': 'array', 'items': {'type': 'integer'}},
        'omitted_atom_ids': {'type': 'array', 'items': {'type': 'integer'}},
        'information_complete': {'type': 'boolean'},
    }
    return {'type': 'function', 'function': {
        'name': 'submit_memory_summary', 'strict': True,
        'description': p.SUMMARY_TOOL_DESCRIPTION,
        'parameters': {'type': 'object', 'properties': properties,
                       'required': list(properties), 'additionalProperties': False},
    }}


def validate_summary_result(result, atoms, event_date=None):
    """Structural coverage only; the model's semantic self-check is not proof."""
    expected = {a['id'] for a in atoms}
    if not isinstance(result, dict) or set(result) != {
            'summary', 'covered_atom_ids', 'omitted_atom_ids', 'information_complete'}:
        raise ValueError('摘要严格输出字段不符')
    summary = result['summary']
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError('摘要为空')
    covered = result['covered_atom_ids']
    omitted = result['omitted_atom_ids']
    if (not isinstance(covered, list) or any(type(i) is not int for i in covered)
            or len(covered) != len(set(covered)) or set(covered) != expected
            or not isinstance(omitted, list) or omitted
            or result['information_complete'] is not True):
        raise ValueError('摘要未完整覆盖有效原子或自检未通过')
    summary = summary.strip()
    if event_date and event_date not in summary:
        summary = event_date + '，' + summary
    return summary


def consolidate_summary(snapshot):
    """One existing compression request; no extra semantic-review API round."""
    from modules.deepseek import _deepseek_text
    atoms = snapshot['atoms']
    original = snapshot['content']
    source = {'event': {k: snapshot[k] for k in ('id', 'category', 'scope', 'event_status', 'event_date', 'participants', 'evidence_type')},
              'previous_summary': original, 'active_atoms': atoms,
              'soft_length_reference': SUMMARY_LIMIT}
    request = [{'role': 'system', 'content': COMPRESSION_RULES},
               {'role': 'user', 'content': json.dumps(source, ensure_ascii=False, separators=(',', ':'))}]
    # Long legitimate stories may need more output than the old 500-char goal.
    # Do not truncate the input or accept a partial result if a limit is hit.
    output_limit = min(16384, max(4096, size_messages(request)))
    budget = input_budget(settings.MEMORY_MODEL, output_limit)
    if budget and size_messages(request) > budget:
        raise ValueError('摘要完整输入超过模型预算；保留原摘要与全部原子')
    result = _deepseek_text(request, 'memory_compress', '', max_tokens=output_limit,
        temperature=0.2, api_key=settings.MEMORY_API_KEY, model=settings.MEMORY_MODEL,
        actor='记忆库', thinking=False, strict_tool=summary_tool())
    return validate_summary_result(result, atoms, snapshot['event_date'])


def extract_batch(start, records, related_memories=()):
    from modules.deepseek import _deepseek_text
    if not settings.MEMORY_API_KEY:
        raise RuntimeError('未配置 MEMORY_API_KEY')
    output_limit = 4096
    budget = input_budget(settings.MEMORY_MODEL, output_limit)
    rows = [dict({k: v for k, v in row.items() if k != 'message_key'}, index=start + i,
                 local_date=d.isoformat() if (d := record_date(row)) else None)
            for i, row in enumerate(records)]
    related_memories = list(related_memories)[:5]

    def messages(group, related):
        payload = {'related_memories': related, 'records': group}
        return [{'role': 'system', 'content': PROMPT},
                {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}]

    result = []
    while rows:
        group = []
        related = list(related_memories)
        while related and budget and size_messages(messages([rows[0]], related)) > budget:
            related.pop()
        while rows:
            candidate = group + [rows[0]]
            if budget and size_messages(messages(candidate, related)) > budget:
                if group:
                    break
                raise ValueError('单条历史超过记忆模型输入预算；请改用长上下文模型')
            group.append(rows.pop(0))
        record_map = {row['index']: row for row in group}
        request = messages(group, related)
        for attempt in range(2):
            raw = _deepseek_text(
                request, 'memory_extract', '', max_tokens=output_limit, temperature=0.2,
                api_key=settings.MEMORY_API_KEY, model=settings.MEMORY_MODEL,
                actor='记忆库', thinking=False,
            )
            try:
                parsed = parse_result(raw, record_map, related)
            except (ValueError, TypeError) as exc:
                if attempt:
                    raise
                from modules.logger import logger
                logger.warning('原子记忆输出校验失败，纠错一次 | error=%s', exc)
                request = messages(group, related)
                request[0]['content'] += '\n上次输出校验失败：' + str(exc)[:300] + '。' + p.MEMORY_RETRY_PROMPT
                if budget and size_messages(request) > budget:
                    raise
            else:
                # Preserve independently extracted atom text verbatim; no lossy second compression.
                result.extend(parsed)
                break
    return result
