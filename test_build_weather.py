"""Тести збирача погоди: правила MET Norway (номери — як у шапці build_weather.py). Запуск: python3 -m unittest"""

import gzip
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message

import build_weather as bw

NOW = datetime(2026, 12, 9, 3, 47, tzinfo=timezone.utc)


def headers(**kv):
    m = Message()
    for k, v in kv.items():
        m[k.replace('_', '-')] = v
    return m


def forecast(start=datetime(2026, 12, 9, 0, tzinfo=timezone.utc), hours=72, temp=lambda i: -1.0):
    return {'properties': {'timeseries': [
        {'time': (start + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M:%SZ'),
         'data': {'instant': {'details': {'air_temperature': temp(i)}}}} for i in range(hours)]}}


class Resp:
    def __init__(self, status, body, hdrs):
        self.status, self._body, self.headers = status, body, hdrs

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """Записує запити; відповідає функцією answer(req) → Resp або виняток."""

    def __init__(self, answer):
        self.answer, self.requests = answer, []

    def open(self, req, timeout=None):
        self.requests.append(req)
        return self.answer(req)


def ok(body=None, gz=False, status=200, **hdrs):
    raw = json.dumps(body or forecast()).encode()
    h = {'Last_Modified': 'Tue, 09 Dec 2026 03:10:00 GMT', 'Expires': 'Tue, 09 Dec 2026 04:20:00 GMT', **hdrs}
    if gz:
        raw, h['Content_Encoding'] = gzip.compress(raw), 'gzip'
    return lambda req: Resp(status, raw, headers(**h))


def run(opener, state=None, now=NOW):
    logs = []
    st = bw.update_points(state or {}, now, opener=opener, sleep=lambda s: None, log=logs.append)
    return st, logs


class Requests(unittest.TestCase):
    def test_1_2_user_agent_https_get_gzip(self):
        op = FakeOpener(ok())
        run(op)
        r = op.requests[0]
        self.assertEqual(r.get_method(), 'GET')
        self.assertTrue(r.full_url.startswith('https://api.met.no/weatherapi/locationforecast/2.0/compact?'))
        self.assertEqual(r.get_header('User-agent'), 'MoeAvto/1.0 moeavto.support@gmail.com')
        self.assertIn('gzip', r.get_header('Accept-encoding'))
        self.assertNotIn('Mozilla', bw.USER_AGENT)

    def test_3_coordinates_max_4_decimals(self):
        op = FakeOpener(ok())
        run(op)
        for r in op.requests:
            q = dict(p.split('=') for p in r.full_url.split('?')[1].split('&'))
            for v in q.values():
                self.assertLessEqual(len(v.split('.')[1]) if '.' in v else 0, 4)

    def test_4_one_request_per_point_kyiv_shared(self):
        op = FakeOpener(ok())
        st, _ = run(op)
        self.assertEqual(len(op.requests), 24)  # 25 областей, Київ і Київська область — одна точка
        urls = [r.full_url for r in op.requests]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(len(st['points']), 24)

    def test_4_not_before_expires(self):
        st, _ = run(FakeOpener(ok(Expires='Tue, 09 Dec 2026 23:00:00 GMT')))
        op = FakeOpener(ok())
        run(op, st, NOW + timedelta(hours=2))
        self.assertEqual(op.requests, [])

    def test_5_if_modified_since_equals_previous_last_modified_and_304_keeps_data(self):
        st, _ = run(FakeOpener(ok()))
        before = st['points']['50.45,30.52']

        def not_modified(req):
            raise urllib.error.HTTPError(req.full_url, 304, 'Not Modified',
                                         headers(Expires='Wed, 10 Dec 2026 06:00:00 GMT'), None)
        op = FakeOpener(not_modified)
        st2, _ = run(op, st, NOW + timedelta(days=1))
        self.assertEqual(op.requests[0].get_header('If-modified-since'), 'Tue, 09 Dec 2026 03:10:00 GMT')
        after = st2['points']['50.45,30.52']
        self.assertEqual(after['days'], before['days'])
        self.assertEqual(after['fetchedAt'], before['fetchedAt'])
        self.assertEqual(after['expires'], 'Wed, 10 Dec 2026 06:00:00 GMT')

    def test_7_429_and_403_stop_all_requests_and_keep_previous(self):
        st, _ = run(FakeOpener(ok()))
        for code in (429, 403):
            def limited(req, code=code):
                raise urllib.error.HTTPError(req.full_url, code, 'x', headers(), None)
            op = FakeOpener(limited)
            st2, logs = run(op, st, NOW + timedelta(days=1))
            self.assertEqual(len(op.requests), 1)
            self.assertEqual(st2['points'], st['points'])
            self.assertTrue(any('зупиняємо' in l for l in logs))

    def test_7_203_warns_but_uses_data(self):
        st, logs = run(FakeOpener(ok(status=203)))
        self.assertEqual(len(st['points']), 24)
        self.assertTrue(any('застарілою' in l for l in logs))

    def test_gzip_body(self):
        st, _ = run(FakeOpener(ok(gz=True)))
        self.assertEqual(len(st['points']), 24)

    def test_redirect_only_to_api_met_no(self):
        h = bw._SameHostRedirect()
        req = bw.urllib.request.Request('https://api.met.no/x')
        with self.assertRaises(urllib.error.HTTPError):
            h.redirect_request(req, None, 301, 'Moved', headers(), 'https://evil.example/x')
        with self.assertRaises(urllib.error.HTTPError):
            h.redirect_request(req, None, 301, 'Moved', headers(), 'http://api.met.no/x')

    def test_network_error_keeps_previous(self):
        st, _ = run(FakeOpener(ok()))

        def down(req):
            raise urllib.error.URLError('offline')
        st2, _ = run(FakeOpener(down), st, NOW + timedelta(days=1))
        self.assertEqual(st2['points'], st['points'])


class Means(unittest.TestCase):
    def test_kyiv_days_and_min_samples(self):
        # 72 години з 00:00 UTC = з 02:00 за Києвом: 9 грудня — 22 значення, 10-го — 24, 11-го — 24, 12-го — 2.
        days = bw.daily_means(forecast(temp=lambda i: float(i % 24)))
        self.assertEqual([d for d, _ in days], ['2026-12-09', '2026-12-10', '2026-12-11'])

    def test_bad_values_ignored(self):
        data = forecast(hours=6, temp=lambda i: [1.0, 'x', None, 999.0, 3.0, True][i])
        self.assertEqual(bw.daily_means(data), [])  # лише 2 придатні значення — менше 4
        self.assertEqual(bw.daily_means({}), [])


class Files(unittest.TestCase):
    def test_9_files_have_source_license_time_and_signature(self):
        st, _ = run(FakeOpener(ok()))
        with tempfile.TemporaryDirectory() as d:
            n = bw.write_files(d, st, lambda b: 'a' * 128)
            self.assertEqual(n, 25)
            with open(os.path.join(d, 'weather', 'v1', 'kyiv_oblast.txt'), encoding='utf-8') as f:
                text = f.read()
            sig, payload = text.split('\n', 1)
            self.assertEqual(sig, 'a' * 128)
            p = json.loads(payload)
            self.assertEqual(p['city'], 'kyiv_oblast')
            self.assertEqual(p['source'], 'MET Norway')
            self.assertEqual(p['license'], 'CC BY 4.0, NLOD 2.0')
            self.assertEqual(p['fetchedAt'], '2026-12-09T03:47:00Z')
            self.assertTrue(p['days'])


if __name__ == '__main__':
    unittest.main()
