"""Read-only incident view shared by home and the mobile timeline."""
from datetime import datetime, timedelta


def incidents(records):
    rows = {}
    for item in records:
        if item.get('testOnly') or not item.get('id') or item['id'] in rows:
            continue
        try:
            local = datetime.fromisoformat(item['time']).astimezone()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        row = dict(item, time=local.isoformat())
        if row.get('category') == 'alert':
            ack = row.get('ack') or {}
            legacy = ack.get('by') and ack.get('at') and not ack.get('handling')
            if legacy or ack.get('handling') == 'safe':
                row['handling'] = 'safe'
            else:
                row['handling'] = row.get('handling') or ack.get('handling') or 'open'
        rows[row['id']] = row
    # Keep the original fall as the stable link and acknowledgement target.
    rank = {'open': 0, 'received': 1, 'contacted': 2, 'safe': 3}
    for key, row in list(rows.items()):
        parent = rows.get(row.get('relatedId'))
        if (row.get('type') not in ('emergency_confirmed', 'emergency_call') or
                not parent or parent.get('type') != 'fall_suspected'):
            continue
        parent.setdefault('relatedEvents', [dict(parent)]).append(row)
        parent['detail'] = '；'.join(filter(None, (parent.get('detail'), row.get('detail'))))
        if row.get('delivery'):
            parent['delivery'] = row['delivery']
        if rank.get(row.get('handling'), 0) > rank.get(parent.get('handling'), 0):
            parent.update(handling=row['handling'], ack=row.get('ack'))
        del rows[key]
    return sorted(rows.values(), key=lambda e: datetime.fromisoformat(e['time']), reverse=True)


def summary(server, query):
    events = incidents(server.event_reader(limit=None, category=None, type_=None))
    report = server.diagnostics.status(check=False)
    now = datetime.now().astimezone()
    day = now.date().isoformat()
    midnight = datetime.combine(now.date(), datetime.min.time())
    today = [e for e in events if e['time'][:10] == day]
    counts = {category: sum(e['category'] == category for e in today)
              for category in ('activity', 'device', 'alert')}
    counts['deviceCount'] = counts.pop('device')
    pending = [e for e in events if e['category'] == 'alert' and e['handling'] != 'safe']
    state = report['monitor']['state']
    result = dict(status='ok', online=True, device=report['device'], monitor=report['monitor'],
                  running=None if state == 'unknown' else state != 'stopped',
                  serverTime=now.isoformat(), sampledAt=report['sampledAt'], date=day,
                  deviceId=report['device']['id'], ttlMs=15000,
                  dayStart=midnight.astimezone().isoformat(),
                  dayEnd=(midnight + timedelta(days=1)).astimezone().isoformat(),
                  today=len(today), pending=len(pending), **counts,
                  firstPending=pending[0] if pending else None, recent=events[:4])
    if 'limit' in query:
        # Return the visible prefix and optional deep link from this same snapshot.
        limit = max(1, int(query['limit'][0]))
        category = query.get('category', [''])[0]
        date = query.get('date', [''])[0]
        target = query.get('target', [''])[0]
        selected = [e for e in events if (not category or e['category'] == category)
                    and (not date or e['time'][:10] == date)]
        page = selected[:limit]
        if target:
            match = next((e for e in selected[limit:] if e['id'] == target), None)
            if match:
                page.append(match)
        result.update(events=page, hasMore=len(selected) > len(page))
    return result
