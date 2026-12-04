"""Validate model output before persistence. Model proposes bounded operations; storage validates them."""
import json
import re
from modules.context.budget import fit_text
from modules.memory_bank.temporal import metadata

CATEGORIES = {'preference','habit','fact','promise','experience','relationship','event','unfinished','roleplay'}
EVENT_STATES = {'pending','ongoing','completed','cancelled','unspecified'}


def parse_result(raw, records, allowed_ids=()):
    allowed_ids = set(allowed_ids)
    raw = raw.strip()
    if raw.startswith('```') and raw.endswith('```'):
        raw = raw.split('\n',1)[1].rsplit('```',1)[0].strip()
    obj = json.loads(raw)
    if not isinstance(obj,dict) or not isinstance(obj.get('summary'),str) or not isinstance(obj.get('memories'),list):
        raise ValueError('记忆输出结构错误')
    if len(obj['memories']) > 10:
        raise ValueError('记忆条数超限')
    valid = []
    for row in obj['memories']:
        if not isinstance(row,dict): raise ValueError('无效记忆')
        action=row.get('action','add')
        if action not in ('add','update','delete','none'): raise ValueError('未知记忆操作')
        if action=='none': continue
        target=row.get('related_memory_id')
        if type(target) is not int or target not in allowed_ids: target=None
        if action!='add' and target is None:
            # Invalid destructive suggestion invalidates its summary as well.
            raise ValueError('记忆操作目标不在候选范围内')
        indices=row.get('source_indices')
        if not isinstance(indices,list) or not indices or any(type(i) is not int or i not in records for i in indices):
            raise ValueError('记忆证据缺失或越界')
        indices = sorted(set(indices))
        evidence = [records[i] for i in indices]
        has_user = any(x['role']=='user' for x in evidence)
        if action=='delete':
            valid.append(dict(action=action,related_memory_id=target,source_indices=indices))
            continue
        category, content = row.get('category'), row.get('content')
        if category not in CATEGORIES or not isinstance(content,str) or not content.strip() or len(content)>300:
            raise ValueError('无效记忆类别或正文')
        has_auto = any(x.get('source')=='autonomous' for x in evidence)
        has_other = any(x.get('source')!='autonomous' for x in evidence)
        source = 'shared_experience' if has_auto and has_other else 'autonomous_dialogue' if has_auto else 'owner_dialogue'
        participants = sorted({x.get('bot_name') or '未知角色' for x in evidence if x['role']=='assistant'} | ({'真人'} if has_user else set()))
        scope = row.get('scope')
        if scope not in ('reported','roleplay','dialogue'):
            raise ValueError('未知记忆范围')
        if not has_user and scope=='reported':
            scope='dialogue'
        importance=row.get('importance')
        if type(importance) is not int or not 1<=importance<=5:
            raise ValueError('无效重要程度')
        if any(e['role']=='assistant' and e.get('important') is True for e in evidence):
            importance = max(importance, 4)
        event_status=row.get('event_status','unspecified')
        if event_status not in EVENT_STATES: raise ValueError('无效事件状态')
        keywords=row.get('keywords',[])
        if not isinstance(keywords,list) or any(not isinstance(k,str) for k in keywords):
            raise ValueError('无效关键词')
        # Optional aliases never invalidate a valid factual memory. Bounded text only.
        aliases=row.get('recall_queries',[])
        if not isinstance(aliases,list): aliases=[]
        aliases=list(dict.fromkeys(re.sub(r'\s+',' ',a).strip()[:80] for a in aliases[:12] if isinstance(a,str) and 4<=len(a.strip())<=120 and not any(c in a for c in '<>{}[]')) )[:4]
        extra=metadata(row,evidence,records)
        if row.get('scope')=='reported' and not has_user:
            extra['evidence_type']='speculation'
        extra['related_memory_id']=target
        if category in ('event','experience','roleplay','relationship') and extra['event_date'] and not content.strip().startswith(extra['event_date']):
            content=extra['event_date']+'，'+content.strip()
            if len(content)>300: raise ValueError('含日期的事件正文超限')
        merge_ids=row.get('merge_ids',[])
        if not isinstance(merge_ids,list) or len(merge_ids)>4 or any(type(i) is not int or i not in allowed_ids or i==target for i in merge_ids):
            raise ValueError('无效合并目标')
        valid.append(dict(**extra,action=action,merge_ids=list(dict.fromkeys(merge_ids)) if action=='update' else [],recall_queries=aliases,category=category,content=content.strip(),source_indices=indices,source=source,participants=participants,scope=scope,importance=importance,event_status=event_status,keywords=[k.strip()[:40] for k in keywords[:12] if k.strip()]))
    return fit_text(obj['summary'].strip(),500),valid
