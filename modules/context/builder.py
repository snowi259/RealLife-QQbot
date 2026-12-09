"""Inject bounded event summaries and atomic facts as historical data, not instructions."""
from modules import prompts as p
import time

from modules import settings, runtime
from modules.logger import logger
from modules.context.budget import estimate, fit_text
from modules.memory_bank.storage import read_context, read_banter_memory, touch_context


MEMORY_TOKEN_BUDGET = 750


def memory_sections(query, history, trace=None, *, autonomous=False, event_id=None, autonomous_query=None):
    if not settings.MEMORY_ENABLED:
        return '', ''
    trace = trace if trace is not None else {}
    started = time.perf_counter()
    trace.update(status='ok', mode='bm25+rrf', retrieved=0, selected_ids=[], selected_atom_ids=[], selected_categories=[])
    try:
        records = list(history or [])
        if records and records[-1].get('role') == 'user' and records[-1].get('content') == query:
            records.pop()
        recent = [fit_text(r['content'], 160) for r in records[-4:]
                  if isinstance(r, dict) and isinstance(r.get('content'), str)]
        if event_id is not None:
            rows = read_banter_memory(event_id, time.time())
            trace.update(mode='autonomous_event', selected_ids=[r['id'] for r in rows])
        else:
            if autonomous:
                # Pass explicit title/previous line, rather than parsing prompts.
                query = autonomous_query or ''
            _, rows = read_context(fit_text(query, 1200), runtime.BOT_NAME, recent=recent, trace=trace) if query.strip() else ('', [])
        retrieved_ids = list(trace.get('selected_ids', []))
        trace['retrieved_ids'] = retrieved_ids
        trace['selected_ids'] = []
        trace['selected_atom_ids'] = []
        trace['selected_categories'] = []
        selected_blocks = []
        for row in rows:
            facts = row.get('facts', [])
            if not facts:
                continue
            header = f"[事件#{row['id']} | {row['category']} | {row.get('event_date') or '日期未确认'} | {row['event_status']}]"
            summary_line = '摘要：' + row['content']
            def fact_line(fact):
                return f"事实[{fact['type']}/{fact.get('evidence_type', 'unknown')}]：{fact['content']}"
            def combined(ls):
                return '\n\n'.join(selected_blocks + ['\n'.join(ls)])
            # Prioritize a complete matching atom. A large summary may not
            # consume the full budget or suppress every following event.
            first = next((fact for fact in facts
                          if estimate(combined([header, fact_line(fact)])) <= MEMORY_TOKEN_BUDGET), None)
            if first is None:
                continue
            lines = [header, fact_line(first)]
            if estimate(combined([header, summary_line, fact_line(first)])) <= MEMORY_TOKEN_BUDGET:
                lines = [header, summary_line, fact_line(first)]
            elif selected_blocks and first.get('source_linkage') == 'parent_context':
                continue
            used = [first['id']]
            for fact in facts:
                if fact['id'] in used:
                    continue
                trial = lines + [fact_line(fact)]
                if estimate(combined(trial)) <= MEMORY_TOKEN_BUDGET:
                    lines = trial
                    used.append(fact['id'])
            selected_blocks.append('\n'.join(lines))
            trace['selected_ids'].append(row['id'])
            trace['selected_atom_ids'].extend(used)
            trace['selected_categories'].append(row['category'])
        trace['retrieved'] = len(rows)
        recalls = '\n\n'.join(selected_blocks) if selected_blocks else ''
        return '', recalls
    except Exception as exc:
        trace.update(status='unavailable', selected_ids=[], selected_atom_ids=[], selected_categories=[])
        logger.warning('原子记忆读取失败，本轮回退短期历史 | error_type=%s', type(exc).__name__)
        return '', ''
    finally:
        trace['elapsed_ms'] = (time.perf_counter() - started) * 1000


def log_injection(trace, summary, recalls, request_context):
    if not settings.MEMORY_ENABLED:
        return
    if recalls:
        touch_context(trace.get('selected_atom_ids', []))
    else:
        trace.update(selected_ids=[], selected_atom_ids=[], selected_categories=[])
    logger.info(
        '原子记忆注入 | context=%s | bot=%s | mode=%s | status=%s | events=%s | event_ids=%s | atom_ids=%s | summary_used=%s | estimated_tokens=%s | elapsed_ms=%.2f | candidates=%s | channels=%s',
        request_context, runtime.BOT_NAME, trace.get('mode', 'bm25+rrf'), trace.get('status', 'unknown'),
        len(trace.get('selected_ids', [])), trace.get('selected_ids', []), trace.get('selected_atom_ids', []),
        bool(summary), estimate(inject_memory('', summary, recalls)), trace.get('elapsed_ms', 0.0),
        trace.get('candidates', 0), trace.get('channels', {}),
    )


def inject_memory(text, summary, memories):
    if not summary and not memories:
        return text
    return (
        p.MEMORY_INJECTION_PROMPT + '\n'
        + ('【相关事件与原子事实】' + memories + '\n' if memories else '')
        + '\n' + text
    )
