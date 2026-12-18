"""Device-local family notification fallback settings and pending acknowledgements."""
import json
import os
import threading
import time
from pathlib import Path

_LOCK=threading.RLock()
DEFAULT={'primaryChannel':'App','emailFallbackEnabled':True,'emailMode':'existing-recipient','acknowledgementTimeoutSeconds':120,'pendingAppAlerts':[]}

def path():
    override=os.getenv('EMS_FAMILY_PREFERENCES')
    return Path(override) if override else Path.home()/'.ems'/'family-preferences.json'

def read():
    try:
        with _LOCK,path().open(encoding='utf-8') as stream:
            value=json.load(stream)
        return {**DEFAULT,**value} if isinstance(value,dict) else dict(DEFAULT)
    except (OSError,ValueError):return dict(DEFAULT)

def _write(value):
    target=path();target.parent.mkdir(parents=True,exist_ok=True);temp=target.with_suffix(target.suffix+'.tmp')
    with _LOCK:
        with temp.open('w',encoding='utf-8') as stream:
            json.dump(value,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(temp,target)
    return value

def email_fallback_enabled():return read().get('emailFallbackEnabled') is True
def set_email_fallback(enabled):return _write({**read(),'emailFallbackEnabled':bool(enabled)})
def pending_alerts():return list(read().get('pendingAppAlerts') or [])
def note_alert_sent(event_id,frame_path=None):
    with _LOCK:
        state=read();items=state.get('pendingAppAlerts') or []
        if any(item.get('eventId')==event_id for item in items):return
        items.append({'eventId':event_id,'createdAt':time.time(),'framePath':str(frame_path) if frame_path else None,'emailFallbackAttempted':False})
        _write({**state,'pendingAppAlerts':items[-300:]})
def update_pending_alert(event_id,**updates):
    with _LOCK:
        state=read();items=list(state.get('pendingAppAlerts') or []);found=False
        for item in items:
            if item.get('eventId')==event_id:item.update(updates);found=True;break
        if not found:return False
        if updates.get('appReceived') or updates.get('handling') in {'received','contacted','safe'}:
            items=[item for item in items if item.get('eventId')!=event_id]
        _write({**state,'pendingAppAlerts':items});return True
def clear_pending_alert(event_id):
    with _LOCK:
        state=read();items=[item for item in state.get('pendingAppAlerts') or [] if item.get('eventId')!=event_id]
        _write({**state,'pendingAppAlerts':items})
