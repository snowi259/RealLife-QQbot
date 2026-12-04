"""Evidence-bound calendar dates; no dates inferred from extraction time."""
from datetime import date, datetime, timedelta, timezone
import math
import re
from modules import settings

REL = {'前天':-2,'昨天':-1,'昨晚':-1,'今天':0,'今早':0,'今晚':0,'明天':1,'后天':2}
ABS = re.compile(r'(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?')
REL_RE = re.compile('|'.join(REL))


def clean_time(row, entry):
    stamp=row.get('timestamp'); offset=row.get('utc_offset_minutes')
    if type(stamp) in (int,float) and 0 < stamp < 253402214400 and math.isfinite(stamp):
        entry['timestamp']=stamp
        if type(offset) is int and -1439<=offset<=1439: entry['utc_offset_minutes']=offset
    return entry


def stamp_fields(stamp):
    return {'timestamp':stamp,'utc_offset_minutes':int(settings.LIFE_TIMEZONE.utcoffset(None).total_seconds()/60)}


def record_date(row):
    if 'timestamp' not in clean_time(row,{}): return None
    offset=row.get('utc_offset_minutes')
    if type(offset) is not int or not -1439<=offset<=1439: return None
    try: return datetime.fromtimestamp(row['timestamp'],timezone(timedelta(minutes=offset))).date()
    except (ValueError,OverflowError,OSError): return None


def resolve_date(expression, row):
    if not isinstance(expression,str) or not expression or expression not in row.get('content',''): return None
    match=ABS.fullmatch(expression)
    if match:
        try: return date(*map(int,match.groups())).isoformat()
        except ValueError: return None
    base=record_date(row)
    if base and expression in REL: return (base+timedelta(days=REL[expression])).isoformat()
    return None


def time_window(query, now=None):
    """Return a single supported calendar window; ambiguous or unsupported => unknown."""
    today=(now or datetime.now(settings.LIFE_TIMEZONE)).date()
    dates=set()
    for match in ABS.finditer(query):
        try: dates.add(date(*map(int,match.groups())))
        except ValueError: return None
    for token in REL_RE.findall(query): dates.add(today+timedelta(days=REL[token]))
    if re.search(r'上(?:个|一)?(?:周|星期|月)|去年|今年',query) and dates: return None
    if len(dates)==1:
        day=dates.pop(); return day.isoformat(),day.isoformat()
    if dates: return None
    if re.search(r'上(?:个|一)?(?:周|星期)',query):
        start=today-timedelta(days=today.weekday()+7); return start.isoformat(),(start+timedelta(days=6)).isoformat()
    if re.search(r'上(?:个|一)?月',query):
        end=today.replace(day=1)-timedelta(days=1); return end.replace(day=1).isoformat(),end.isoformat()
    return None


def metadata(row, evidence, records):
    # Evidence timestamps are conversation/commit times, never an event occurrence claim.
    dates={d.isoformat() for item in evidence if (d:=record_date(item)) is not None}
    evidence_date=next(iter(dates)) if len(dates)==1 and all(record_date(item) is not None for item in evidence) else None
    evidence_type=row.get('evidence_type')
    if evidence_type not in ('direct_statement','roleplay_action','dialogue','speculation'):
        evidence_type='dialogue'
    if evidence_type=='direct_statement' and not any(e['role']=='user' for e in evidence): evidence_type='dialogue'
    # Uncertainty cannot be elevated to a confirmed outcome by the extraction model.
    if evidence_type=='speculation' or (not any(e['role']=='user' for e in evidence) and any(re.search(r'可能|也许|大概|恐怕|猜|说不定|应该是|怕是|估计|会不会|是不是|要是|如果',e['content']) for e in evidence)):
        evidence_type='speculation'
    index=row.get('date_source_index'); event_date=None
    if type(index) is int and index in records and index in row.get('source_indices',[]):
        source=records[index]
        # A speculative or second-hand role statement cannot establish a calendar plan for the owner.
        if evidence_type!='speculation' and (source['role']=='user' or (evidence_type in ('roleplay_action','dialogue') and '主人' not in row.get('content','') and row.get('scope')!='reported')):
            event_date=resolve_date(row.get('date_expression'),source)
        if row.get('date_expression')=='current_event' and row.get('category') in ('event','experience','roleplay','relationship') and evidence_type!='speculation' and not re.search(r'上次|以前|之前|曾经|那天|回忆|想起|记得|昨天|前天|明天|后天',source.get('content','')):
            if source['role']=='user' or (source['role']=='assistant' and evidence_type in ('roleplay_action','dialogue') and row.get('scope')!='reported'):
                day=record_date(source)
                event_date=day.isoformat() if day else None
    related=row.get('related_memory_id')
    relation=row.get('relation')
    if relation not in ('same_event','correction','conflict','related'): relation='related'
    return dict(relation=relation,evidence_date=evidence_date,event_date=event_date,evidence_type=evidence_type,related_memory_id=related if type(related) is int and related>0 else None)
