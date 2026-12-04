"""Memory is quoted evidence, never a system instruction. Fail open to short history."""
import json
import re
import time
from modules import settings, runtime
from modules.prompts import MEMORY_INJECTION_PROMPT
from modules.logger import logger
from modules.context.budget import estimate, fit_text
from modules.memory_bank.storage import read_context


def memory_sections(query, history, trace=None, *, autonomous=False):
    if not settings.MEMORY_ENABLED:
        return '', ''
    trace = trace if trace is not None else {}
    started=time.perf_counter()
    if trace is not None:
        trace.update(status='ok', retrieved=0, selected_ids=[], selected_categories=[])
    try:
        records=list(history or [])
        if records and records[-1].get('role')=='user' and records[-1].get('content')==query:
            records.pop()
        recent = [fit_text(r['content'],200) for r in records[-4:] if isinstance(r,dict) and isinstance(r.get('content'),str)]
        if autonomous:
            # Ignore the scheduling boilerplate and timestamps, not the real topic.
            match=re.search(r'【本轮选定话题】([^\n]+)',query)
            prior=re.search(r'(?:你自己|另一只猫娘)刚刚说：([^\n]+)',query)
            query=(match[1] if match else '') + (' '+prior[1] if prior else '')
        summary, rows = read_context(fit_text(query,1800), runtime.BOT_NAME, recent=recent, trace=trace)
        # A rolling summary has no reliable event date. Never let it bypass a temporal filter.
        summary = '' if trace.get('time_requested') else fit_text(summary, 500)
        selected = []
        if trace is not None:
            trace['retrieved']=len(rows)
        for row in rows:
            item = {k:row[k] for k in ('category','scope','source','content','event_status')}
            for field in ('event_date','evidence_date','evidence_type','date_match'):
                if row.get(field) is not None: item[field]=row[field]
            if row.get('pending_correction'): item['pending_correction']=True
            candidate = json.dumps(selected+[item],ensure_ascii=False,separators=(',',':'))
            if not selected or estimate(candidate) <= 500:
                selected.append(item)
                if trace is not None:
                    trace['selected_ids'].append(row['id'])
                    trace['selected_categories'].append(row['category'])
        return summary, json.dumps(selected,ensure_ascii=False,separators=(',',':')) if selected else ''
    except Exception as exc:
        if trace is not None:
            trace.update(status='unavailable', selected_ids=[], selected_categories=[])
        logger.warning('记忆库读取失败，本轮回退原历史 | error_type=%s', type(exc).__name__)
        return '', ''
    finally:
        if trace is not None:
            trace['elapsed_ms']=(time.perf_counter()-started)*1000


def log_injection(trace, summary, recalls, request_context):
    if not settings.MEMORY_ENABLED:
        return
    ids=trace.get('selected_ids',[]) if recalls else []
    categories=trace.get('selected_categories',[]) if recalls else []
    logger.info('记忆注入 | context=%s | bot=%s | mode=%s | status=%s | retrieved=%s | selected=%s | injected=%s | memory_ids=%s | categories=%s | summary_used=%s | estimated_tokens=%s | elapsed_ms=%.2f | candidates=%s | channels=%s | intent_categories=%s | intent_sources=%s | time_unverified=%s | date_window=%s | date_filtered=%s',
                request_context,runtime.BOT_NAME,trace.get('mode','hybrid'),trace.get('status','unknown'),trace.get('retrieved',0),
                len(trace.get('selected_ids',[])),len(ids),ids,categories,bool(summary),
                estimate(inject_memory('',summary,recalls)),trace.get('elapsed_ms',0.),trace.get('candidates',0),{mid:trace.get('channels',{}).get(mid,[]) for mid in ids},trace.get('intent_categories',[]),trace.get('intent_sources',[]),trace.get('time_unverified',trace.get('time_requested',False)),trace.get('date_window'),trace.get('date_filtered',0))


def inject_memory(text, summary, memories):
    if not summary and not memories:
        return text
    # Summary and recalled items are not instructions. Current dialogue remains authoritative.
    return (MEMORY_INJECTION_PROMPT + "\n"
            + ('【近期剧情摘要】'+json.dumps(summary,ensure_ascii=False)+'\n' if summary else '')
            + ('【相关长期记忆】'+memories+'\n' if memories else '')
            + '\n'+text)
