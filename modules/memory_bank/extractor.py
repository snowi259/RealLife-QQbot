import json
from modules import settings
from modules.context.budget import input_budget, size_messages, fit_text
from modules.memory_bank.consolidation import parse_result
from modules.api.client import provider_for
from modules.memory_bank.temporal import record_date

from modules.prompts import MEMORY_EXTRACTION_PROMPT as PROMPT


def extract_batch(start, records, previous_summary, related_memories=()):
    from modules.deepseek import _deepseek_text
    if not settings.MEMORY_API_KEY:
        raise RuntimeError('未配置 MEMORY_API_KEY')
    provider = provider_for(settings.MEMORY_MODEL,settings.MEMORY_API_BASE_URL,settings.MEMORY_API_PROVIDER)
    output_limit = 2048
    budget = input_budget(settings.MEMORY_MODEL,output_limit)
    rows = [dict({k:v for k,v in row.items() if k!='message_key'},index=start+i,local_date=d.isoformat() if (d:=record_date(row)) else None) for i,row in enumerate(records)]
    related_memories=list(related_memories)[:5]
    def messages(group,summary,related):
        return [{'role':'system','content':PROMPT},{'role':'user','content':json.dumps({'previous_summary':summary,'related_memories':related,'records':group},ensure_ascii=False,separators=(',',':'))}]
    # Oversized batches are split only if needed. Every record remains present in the raw JSON.
    summary = previous_summary
    result=[]
    while rows:
        group=[]
        related=list(related_memories)
        while related and budget and size_messages(messages([rows[0]],summary,related))>budget:
            related.pop()
        allowed_ids={r['id'] for r in related}
        while rows:
            candidate=group+[rows[0]]
            if budget and size_messages(messages(candidate,summary,related))>budget:
                if group: break
                # One exceptionally long line cannot fit this model; pause safely, never advance cursor.
                raise ValueError('单条历史超过记忆模型输入预算；请改用长上下文模型')
            group.append(rows.pop(0))
        req=messages(group,summary,related)
        raw=_deepseek_text(req,'memory_extract','',max_tokens=output_limit,temperature=.3,
                           api_key=settings.MEMORY_API_KEY, model=settings.MEMORY_MODEL,
                           base_url=settings.MEMORY_API_BASE_URL,provider=provider,actor='记忆库',thinking=False)
        summary, extracted=parse_result(raw,{row['index']:row for row in group},allowed_ids)
        result.extend(extracted)
    return summary,result
