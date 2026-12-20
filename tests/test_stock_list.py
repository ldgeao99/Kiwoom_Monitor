import unittest
from unittest.mock import Mock, patch

from test_amount_surge import server


def page(rows, cont='N', key=''):
    r = Mock(headers={'cont-yn': cont, 'next-key': key})
    r.json.return_value = {'return_code': 0, 'list': rows}
    return r


class StockListPagingTests(unittest.TestCase):
    def test_reads_all_pages_so_later_kosdaq_nxt_codes_are_included(self):
        first = [{'code': '000001', 'name': '앞종목', 'nxtEnable': 'Y'}]
        second = [{'code': '053800', 'name': '안랩', 'nxtEnable': 'Y'},
                  {'code': '000002', 'name': '비NXT', 'nxtEnable': 'N'}]
        with patch.object(server.time, 'sleep'), \
                patch.object(server.requests, 'post',
                             side_effect=[page(first, 'Y', 'k1'), page(second)]) as post:
            rows = server.fetch_stock_list('t', '10')
        self.assertEqual([r['code'] for r in rows], ['000001', '053800', '000002'])
        self.assertEqual(post.call_args.kwargs['headers']['cont-yn'], 'Y')
        self.assertEqual(post.call_args.kwargs['headers']['next-key'], 'k1')

    def test_nxt_codes_include_second_page(self):
        pages = {'0': [page([{'code': '005930', 'name': '삼성전자', 'nxtEnable': 'Y'}])],
                 '10': [page([{'code': '000001', 'name': '앞종목', 'nxtEnable': 'N'}], 'Y', 'k'),
                        page([{'code': '053800', 'name': '안랩', 'nxtEnable': 'Y'}])]}
        def post(url, headers, json, timeout):
            return pages[json['mrkt_tp']].pop(0)
        with patch.object(server.time, 'sleep'), patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server.requests, 'post', side_effect=post), \
                patch.dict(server._stock_items, {'date': None, 'items': None}):
            server.stock_items()
            self.assertEqual(server._stock_items['nxt_codes'], {'005930', '053800'})


if __name__ == '__main__':
    unittest.main()
