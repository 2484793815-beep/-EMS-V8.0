"""Device event log shared by the desktop app and the mobile service.

Events are stored one JSON object per line in records/events.jsonl.
Fields: id, time (ISO 8601, local time with offset), category
(activity | device | alert), type, title, detail, location.
"""
import json
import os
import threading
import uuid
from datetime import datetime

from modules._resource import resource_path

CATEGORIES = {"activity", "device", "alert"}
_LOCK = threading.RLock()


def events_path() -> str:
    return resource_path(os.path.join("records", "events.jsonl"))


def record_event(category, type_, title, detail="", location="客厅", path=None, **extra):
    if category not in CATEGORIES:
        raise ValueError(f"unknown category: {category}")
    event = {
        "id": uuid.uuid4().hex[:12],
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "category": category,
        "type": type_,
        "title": title,
        "detail": detail,
        "location": location,
    }
    if category == 'alert':
        event['handling'] = 'open'
        event['history'] = [{'action': type_, 'at': event['time'], 'detail': detail}]
    if extra.get('relatedId'):
        event['relatedId'] = extra['relatedId']
    target = path or events_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with _LOCK, open(target, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def _change(event_id, apply, path=None):
    target = os.fspath(path or events_path())
    with _LOCK:
        if not os.path.exists(target):
            return None
        with open(target, encoding='utf-8') as stream:
            lines = stream.readlines()
        for index, line in enumerate(lines):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get('id') != event_id:
                continue
            if not apply(event):
                return event
            lines[index] = json.dumps(event, ensure_ascii=False) + '\n'
            tmp = target + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as stream:
                stream.writelines(lines)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, target)
            return event
    return None


def advance_incident(event_id, stage, detail, path=None):
    # Keep the original id, time and fall_suspected type used by the ringtone feed.
    def apply(event):
        if event.get('stage') == stage:
            return False
        event.update(stage=stage, detail=detail)
        event.setdefault('history', []).append({'action': stage, 'detail': detail,
            'at': datetime.now().astimezone().isoformat(timespec='seconds')})
        return True
    return _change(event_id, apply, path)


def family_action(event_id, action, by, note='', *, path=None):
    if action not in ('contacted', 'safe', 'note', 'received'):
        raise ValueError('处理状态无效')
    if not isinstance(by, str) or not isinstance(note, str):
        raise ValueError('请填写有效的处理人和备注')
    by, note = by.strip(), note.strip()
    if not by or len(by) > 32 or len(note) > 200 or (action == 'note' and not note):
        raise ValueError('处理人限 1–32 字，备注限 200 字')

    def apply(event):
        if event.get('testOnly'):
            raise ValueError('该记录不支持此操作')
        if action != 'note' and event.get('category') != 'alert':
            raise ValueError('只有报警事件可以更新家属处理状态')
        history = event.setdefault('history', [])
        if action == 'note':
            if any(x.get('action') == 'note' and x.get('by') == by and x.get('note') == note for x in history):
                return False
            at = datetime.now().astimezone().isoformat(timespec='seconds')
            history.append(dict(action='note', by=by, note=note, at=at))
            event.setdefault('notes', []).append({'by':by,'note':note,'at':at})
            return True
        if any((x.get('action'), x.get('by'), x.get('note')) == (action, by, note) for x in history):
            return False
        if action != 'note':
            ranks = {'open': 0, 'received': 1, 'contacted': 2, 'safe': 3}
            ack = event.get('ack') if isinstance(event.get('ack'), dict) else {}
            legacy_safe = bool(ack.get('by') and ack.get('at'))
            previous = event.get('handling') or ('safe' if legacy_safe else 'open')
            if action == 'received' and previous == 'open' and legacy_safe:
                # Preserve old event confirmations and migrate them to the ordered history.
                event.setdefault('history', []).append({'action': 'safe', 'by': str(ack['by'])[:32],
                    'note': str(ack.get('note') or '旧版已确认平安。')[:200], 'at': ack['at'], 'legacy': True})
                event['handling'] = 'safe'
                history = event['history']
                return True
            if ranks.get(previous, 0) >= ranks[action]:
                raise ValueError('处理状态已更新，请刷新；补充内容请使用备注')
        at = datetime.now().astimezone().isoformat(timespec='seconds')
        history.append(dict(action=action, by=by, note=note, at=at))
        if action == 'received':
            event['handling'] = 'received'
        elif action in ('contacted', 'safe'):
            event['handling'] = action
            if action == 'safe':
                event['ack'] = dict(handling=action, by=by, note=note, at=at)
        return True
    return _change(event_id, apply, path)


def ack_event(event_id, by='家属', note='家属已确认平安。', path=None):
    return family_action(event_id, 'safe', by, note, path=path)


def _read_items(target):
    if not os.path.exists(target):
        return []
    events = []
    with open(target, encoding="utf-8") as fh:
        for line in fh:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                events.append(item)
    return events


def read_events(limit=200, category=None, path=None, *, type_=None):
    target = path or events_path()
    with _LOCK:
        events = [event for event in _read_items(target)
                  if (category is None or event.get("category") == category)
                  and (type_ is None or event.get("type") == type_)]
    events.reverse()
    events.sort(key=lambda event: event.get("time", ""), reverse=True)
    return events[:limit]
