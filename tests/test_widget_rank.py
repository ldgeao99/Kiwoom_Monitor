import json
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

from test_amount_surge import server
from response_cache import ResponseCache


RANK = {'items': [{'rank': 1, 'name': '삼성전자', 'code': '005930_AL', 'price': 72300.0, 'chgr': 3.1,
                   'nxt': True, 'rank_sign': '+', 'rank_chg': '2', 'psign': '2', 'prev': 0.5}]}


class WidgetRankTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = [1000.0]
        cache = ResponseCache(self.tmp.name, clock=lambda: self.clock[0])
        p = patch.object(server, 'PUBLIC_CACHE', cache)
        p.start()
        self.addCleanup(p.stop)
        self.cache = cache

    def warm(self):
        # 백그라운드 갱신(warm_public_data)과 같은 경로로 캐시를 채운다.
        self.cache.get(server.WIDGET_RANK_KEY, server.build_widget_rank, server.WIDGET_RANK_TTL)

    def test_compact_payload_after_warm(self):
        with patch.object(server, 'build_rank', return_value=RANK):
            self.warm()
            data = server.widget_rank_payload()
        self.assertEqual(data['items'], [{'rank': 1, 'name': '삼성전자', 'code': '005930',
                                          'price': 72300.0, 'change_rate': 3.1, 'nxt': True}])
        self.assertFalse(data['stale'])
        self.assertTrue(data['updated_at'].endswith('+09:00'))

    def test_empty_or_failed_refresh_keeps_last_rank(self):
        with patch.object(server, 'build_rank', return_value=RANK):
            self.warm()
        self.clock[0] += 120                                  # 캐시 만료
        with patch.object(server, 'build_rank', return_value={'items': []}):
            data = server.widget_rank_payload()               # 장 마감 후 빈 결과
            for f in list(self.cache.pending.values()):
                try: f.result(timeout=5)
                except Exception: pass
            data = server.widget_rank_payload()
        self.assertEqual(data['items'][0]['name'], '삼성전자')
        self.assertTrue(data['stale'])

    def test_old_cached_items_without_nxt_are_filled(self):
        old = {'items': [{'rank': 1, 'name': '삼성전자', 'code': '005930', 'price': 1, 'change_rate': 1},
                         {'rank': 2, 'name': '기타', 'code': '000001', 'price': 1, 'change_rate': 1}]}
        with patch.object(server, 'build_widget_rank', return_value=old):
            self.cache.get(server.WIDGET_RANK_KEY, server.build_widget_rank, server.WIDGET_RANK_TTL)
        with patch.dict(server._stock_items, {'nxt_codes': {'005930'}}):
            items = server.widget_rank_payload()['items']
        self.assertEqual([x['nxt'] for x in items], [True, False])

    def test_cold_start_returns_200_shape_without_waiting(self):
        with patch.object(server, 'build_rank', side_effect=RuntimeError('down')):
            data = server.widget_rank_payload()
        self.assertEqual(data, {'updated_at': None, 'stale': True, 'items': []})

    def test_http_endpoint_public_get(self):
        httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        with patch.object(server, 'build_rank', return_value=RANK):
            self.warm()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp = opener.open(f'http://127.0.0.1:{httpd.server_port}/api/widget/rank', timeout=5)
            body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers['Access-Control-Allow-Origin'], '*')
        self.assertLess(len(body), 512 * 1024)
        self.assertEqual(json.loads(body)['items'][0]['code'], '005930')
        with patch.object(server, 'build_rank', return_value=RANK):
            resp = opener.open(f'http://127.0.0.1:{httpd.server_port}/api/widget/rank/', timeout=5)
        self.assertEqual(resp.status, 200)


if __name__ == '__main__':
    unittest.main()
