"""Append-only event log shared by the desktop app and the mobile service.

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
_LOCK = threading.Lock()


def events_path() -> str:
    return resource_path(os.path.join("records", "events.jsonl"))


def record_event(category, type_, title, detail="", location="客厅", path=None):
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
    target = path or events_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with _LOCK, open(target, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def ack_event(event_id, by="家属", note="家属已确认平安。", path=None):
    """Mark an event as acknowledged by a family member. Returns the event or None."""
    target = path or events_path()
    if not os.path.exists(target):
        return None
    found = None
    with _LOCK:
        with open(target, encoding="utf-8") as fh:
            lines = fh.readlines()
        out = []
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                out.append(line)
                continue
            if item.get("id") == event_id:
                item["ack"] = {
                    "by": str(by)[:20] or "家属",
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "note": str(note)[:200] or "家属已确认平安。",
                }
                found = item
            out.append(json.dumps(item, ensure_ascii=False) + "\n")
        if found:
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(out)
            os.replace(tmp, target)
    return found


def read_events(limit=200, category=None, path=None):
    target = path or events_path()
    if not os.path.exists(target):
        return []
    events = []
    with _LOCK, open(target, encoding="utf-8") as fh:
        for line in fh:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if category and item.get("category") != category:
                continue
            events.append(item)
    events.sort(key=lambda e: e.get("time", ""), reverse=True)
    return events[:limit]
