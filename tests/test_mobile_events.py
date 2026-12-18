import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor
import http.cookiejar

from modules import event_store
from tools.mobile_app_server import start_app_server, stop_app_server

APP = Path('F:/TMP/EMS-app')


class DeviceEventApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = str(Path(self.temp.name)/'events.jsonl')
        self.patch_path = mock.patch.object(event_store, 'events_path', return_value=self.log)
        self.patch_path.start(); self.addCleanup(self.patch_path.stop)
        self.db = Path(self.temp.name)/'phone.sqlite3'
        self.server, self.thread = start_app_server('127.0.0.1', 0, APP, self.db)
        self.addCleanup(stop_app_server, self.server, self.thread)
        self.cookiejar = http.cookiejar.CookieJar()
        self.client = build_opener(HTTPCookieProcessor(self.cookiejar))
        self.unbound = build_opener()
        self.pair_id = None
        self.token = None

    def request(self, path, method='GET', data=None):
        headers = {'X-EMS-Client':'mobile'}
        if self.token:
            headers['Cookie'] = 'ems_pair_v1=' + self.token
        if data is not None:
            headers['Content-Type']='application/json'
            headers['Origin']='http://'+self.server.authority
            data=json.dumps(data).encode()
        req=Request(self.server.url+path, data=data, headers=headers, method=method)
        return self.client.open(req, timeout=4)

    def bind(self):
        code = self.server.pairings.issue()
        self.pair_id, self.token = self.server.pairings.bind(code)

    def test_event_filters_ack_conflict_notes_and_contacts(self):
        fall=event_store.record_event('alert','fall_suspected','跌倒风险提示','正在语音核实',location='客厅',path=self.log)
        severe=event_store.record_event('alert','emergency_confirmed','已确认险情','未报平安',location='客厅',
            relatedId=fall['id'],handling='open',delivery='app_pending',path=self.log)
        event_store.record_event('activity','wake','起床活动','卧室',path=self.log)
        with self.assertRaises(HTTPError): self.unbound.open(self.server.url+'api/contacts')
        with self.assertRaises(HTTPError): self.unbound.open(self.server.url+'api/events')
        self.bind()
        with self.request('api/events?category=alert') as response: alerts=json.load(response)['events']
        self.assertEqual([e['id'] for e in alerts],[severe['id'],fall['id']])
        with self.assertRaises(HTTPError) as invalid:
            self.request('api/events?category=unknown')
        self.assertEqual(invalid.exception.code, 400)

    def test_ack_and_notes_are_synchronized_and_idempotent(self):
        fall=event_store.record_event('alert','emergency_confirmed','已确认险情','未报平安',handling='open',delivery='app_pending',path=self.log)
        fall['id']=event_store.read_events(path=self.log)[0]['id']
        self.bind()
        def post(action,note):
            with self.request(f"api/events/{fall['id']}/ack",'POST',{'handling':action,'by':'林女士','note':note}) as r:
                return json.load(r)['event']
        received=post('received','App已送达')
        self.assertEqual(received['handling'],'received')
        self.assertEqual(received['history'][-1]['by'],'林女士')
        contacted=post('contacted','已电话联系，正在核实')
        self.assertEqual(contacted['handling'],'contacted')
        with self.assertRaises(HTTPError) as conflict:
            post('received','迟到的接收确认')
        self.assertEqual(conflict.exception.code,400)
        with self.request('api/events') as response:
            snapshot=json.load(response)['events']
        current={e['id']:e for e in event_store.read_events(path=self.log)}[fall['id']]
        self.assertEqual(current['handling'],'contacted')
        self.assertEqual(current['history'][-1]['note'],'已电话联系，正在核实')
        safe=post('safe','长者状态平稳')
        self.assertEqual(safe['handling'],'safe')
        self.assertEqual(safe['ack']['note'],'长者状态平稳')
        self.assertEqual(event_store.read_events(path=self.log)[0]['handling'],'safe')

    def test_note_is_independent_and_retry_is_idempotent(self):
        self.bind()
        event=event_store.record_event('alert','fall_suspected','跌倒风险提示')
        for _ in range(2):
            with self.request('api/notes','POST',{'eventId':event['id'],'by':'小李','note':'正在赶往现场'}) as res:
                updated=json.load(res)['event']
        self.assertEqual(updated['handling'],'open')
        self.assertEqual(len(updated['history']),2)
        self.assertNotIn('ack',updated)
