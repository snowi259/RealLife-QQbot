"""Evidence-bound event dates; evidence timestamps are not event dates."""
from datetime import date, datetime, timedelta, timezone
import re
from modules import settings

REL = {'前天': -2, '昨天': -1, '昨晚': -1, '今天': 0, '今早': 0, '今晚': 0, '明天': 1, '后天': 2}
ABS = re.compile(r'(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?')


def clean_time(row, entry):
    stamp = row.get('timestamp')
    offset = row.get('utc_offset_minutes')
    if type(stamp) in (int, float) and 0 < stamp < 253402214400:
        entry['timestamp'] = stamp
        if type(offset) is int and -1439 <= offset <= 1439:
            entry['utc_offset_minutes'] = offset
    return entry


def stamp_fields(stamp):
    return {'timestamp': stamp, 'utc_offset_minutes': int(settings.LIFE_TIMEZONE.utcoffset(None).total_seconds() / 60)}


def record_date(row):
    if 'timestamp' not in clean_time(row, {}):
        return None
    offset = row.get('utc_offset_minutes')
    if type(offset) is not int or not -1439 <= offset <= 1439:
        return None
    try:
        return datetime.fromtimestamp(row['timestamp'], timezone(timedelta(minutes=offset))).date()
    except (ValueError, OverflowError, OSError):
        return None


def resolve_date(expression, row):
    if not isinstance(expression, str) or not expression:
        return None
    if expression == 'current_event':
        day = record_date(row)
        return day.isoformat() if day else None
    if expression not in row.get('content', ''):
        return None
    match = ABS.fullmatch(expression)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            return None
    base = record_date(row)
    if base and expression in REL:
        return (base + timedelta(days=REL[expression])).isoformat()
    return None


def metadata(row, evidence, records):
    """Return separate evidence/event dates, using only the cited source message."""
    dates = {d.isoformat() for item in evidence if (d := record_date(item)) is not None}
    evidence_date = next(iter(dates)) if len(dates) == 1 and all(record_date(item) is not None for item in evidence) else None
    evidence_type = row.get('evidence_type')
    if evidence_type not in ('direct_statement', 'roleplay_action', 'dialogue', 'speculation'):
        evidence_type = 'dialogue'
    if evidence_type == 'direct_statement' and not any(item.get('role') == 'user' for item in evidence):
        evidence_type = 'dialogue'
    event_date = None
    index = row.get('date_source_index')
    if type(index) is int and index in records and index in row.get('source_indices', []) and evidence_type != 'speculation':
        event_date = resolve_date(row.get('date_expression'), records[index])
    return {'evidence_date': evidence_date, 'event_date': event_date, 'evidence_type': evidence_type}
