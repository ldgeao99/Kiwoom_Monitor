from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_amount_surge import server


def item(code, nm, rate, drng='1'):
    return {'stk_cd': code, 'stk_nm': nm, 'close_pric': '+12345', 'pre_rt': rate, 'drng': drng}


def response(rows, cont='N', key=''):
    r = Mock(headers={'cont-yn': cont, 'next-key': key})
    r.json.return_value = {'return_code': 0, 'etfall_mrpr': rows}
    return r


class EtfTopFetchTests(unittest.TestCase):
    def test_leverage_detection(self):
        for nm, drng in (('KODEX 레버리지', '1'), ('TIGER 미국테크TOP10 2X', ''),
                         ('KODEX 200선물인버스2X', ''), ('ACE 테슬라 1.5배', ''),
                         ('어떤 ETF', '2'), ('어떤 ETF', '-2')):
            self.assertTrue(server.is_leveraged_etf({'stk_nm': nm, 'drng': drng}), (nm, drng))
        for nm, drng in (('KODEX 200', '1'), ('KODEX 인버스', '-1'), ('TIGER 2차전지테마', ''),
                         ('KODEX 반도체', None)):
            self.assertFalse(server.is_leveraged_etf({'stk_nm': nm, 'drng': drng}), (nm, drng))

    def test_overseas_detection(self):
        for nm in ('TIGER 미국S&P500', 'KODEX 글로벌AI', 'TIGER 차이나전기차SOLACTIVE'):
            self.assertTrue(server.is_overseas_etf(nm), nm)
        for nm in ('KODEX 200', 'TIGER 반도체', 'KODEX K-메타버스액티브', '', None):
            self.assertFalse(server.is_overseas_etf(nm), nm)

    def test_all_pages_filtered_and_sorted_via_web_quotes(self):
        def row(code, nm, rate):
            return {'stk_cd': code, 'stk_nm': nm, 'trace_idex_nm': '', 'close_pric': '1000',
                    'pre_rt': rate, 'trde_qty': '1'}
        page1 = [row('L1', 'KODEX 레버리지', '+9.00'), row('O1', 'TIGER 미국나스닥100', '+8.50'),
                 row('O2', 'KODEX 글로벌AI', '+8.20'), row('O3', 'TIGER 차이나전기차', '+8.10'),
                 row('X1', 'TIGER 200선물인버스2X', '+7.90')] + \
                [row(f'A{i}', 'ETF', f'+{i}.00') for i in range(6)]
        page2 = [row(f'B{i}', 'ETF', f'+{i}.50') for i in range(6)] + [row('', '', '+99')]
        with patch.object(server, '_etf_quotes_cache', {'ts': 0, 'data': None}), \
                patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server.time, 'sleep'), \
                patch.object(server.requests, 'post',
                             side_effect=[response(page1, 'Y', 'k1'), response(page2)]) as post:
            got = server.fetch_etf_change_top()
        self.assertEqual([x['stk_cd'] for x in got],
                         ['B5', 'A5', 'B4', 'A4', 'B3', 'A3', 'B2', 'A2', 'B1', 'A1'])
        self.assertEqual(got[0], {'stk_cd': 'B5', 'stk_nm': 'ETF', 'pre_rt': 5.5})
        self.assertEqual(post.call_args.kwargs['headers']['next-key'], 'k1')
        self.assertEqual(post.call_args.kwargs['headers']['api-id'], 'ka40004')

    def test_expired_token_is_refreshed(self):
        bad = Mock(headers={'cont-yn': 'N', 'next-key': ''})
        bad.json.return_value = {'return_code': 3, 'return_msg': '토큰 만료'}
        good = response([{'stk_cd': 'A1', 'stk_nm': 'KODEX 반도체', 'trace_idex_nm': '',
                          'close_pric': '1', 'pre_rt': '+3.00', 'trde_qty': '1'}])
        tokens = iter(['old', 'new'])
        with patch.object(server, '_etf_quotes_cache', {'ts': 0, 'data': None}), \
                patch.object(server, '_token_cache', {'token': None}), \
                patch.object(server, 'get_access_token', side_effect=lambda: next(tokens)), \
                patch.object(server.requests, 'post', side_effect=[bad, good]) as post:
            got = server.fetch_etf_change_top()
        self.assertEqual([x['stk_cd'] for x in got], ['A1'])
        self.assertEqual(post.call_args.kwargs['headers']['authorization'], 'Bearer new')


class EtfQuotesWebTests(unittest.TestCase):
    def test_overseas_flag_for_web_filter(self):
        rows = [{'stk_cd': '360750', 'stk_nm': 'TIGER 미국S&P500', 'trace_idex_nm': 'S&P 500',
                 'close_pric': '20000', 'pre_rt': '+1.00', 'trde_qty': '10'},
                {'stk_cd': '091160', 'stk_nm': 'KODEX 반도체', 'trace_idex_nm': 'KRX 반도체',
                 'close_pric': '30000', 'pre_rt': '+2.00', 'trde_qty': '10'},
                {'stk_cd': '999999', 'stk_nm': 'TIGER 차이나전기차', 'trace_idex_nm': '',
                 'close_pric': '10000', 'pre_rt': '-1.00', 'trde_qty': '10'}]
        with patch.object(server, '_etf_quotes_cache', {'ts': 0, 'data': None}), \
                patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server.requests, 'post', return_value=response(rows)):
            data = server.build_etf_quotes()
        self.assertEqual({x['code']: x['overseas'] for x in data['items']},
                         {'360750': True, '091160': False, '999999': True})
        self.assertNotIn('tracking_name', data['items'][0])


class EtfTopScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patches = [patch.object(server, 'DATA_DIR', self.temp.name),
                   patch.object(server, '_etf_top_sent', set()),
                   patch.object(server, 'TELEGRAM_BOT_TOKEN', 'x'),
                   patch.object(server, 'TELEGRAM_CHAT_ID', 'x'),
                   patch.object(server, 'cached_token', return_value='t'),
                   patch.object(server, 'fetch_etf_change_top',
                                return_value=[item('091160', 'KODEX 반도체', '+6.84')]),
                   patch.object(server, 'send_telegram_message', return_value=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.send = server.send_telegram_message

    def at(self, s):
        return datetime.fromisoformat(s + '+09:00')

    def test_hourly_slots_trading_days_and_dedup(self):
        self.assertEqual(len(server.ETF_TOP_SLOTS), 13)
        self.assertEqual((server.ETF_TOP_SLOTS[0], server.ETF_TOP_SLOTS[1], server.ETF_TOP_SLOTS[-1]),
                         ((9, 10), (9, 40), (15, 10)))
        for t in ('2026-12-09T09:09', '2026-12-09T15:40', '2026-12-09T16:10',
                  '2026-12-12T09:10', '2026-12-25T09:10'):
            server.maybe_send_etf_top(self.at(t))
        self.send.assert_not_called()
        server.maybe_send_etf_top(self.at('2026-12-09T09:10'))
        server.maybe_send_etf_top(self.at('2026-12-09T09:25'))
        self.assertEqual(self.send.call_count, 1)
        server.maybe_send_etf_top(self.at('2026-12-09T09:40'))
        self.assertEqual(self.send.call_count, 2)
        msg = self.send.call_args.args[0]
        self.assertTrue(msg.startswith('🟢 🇰🇷 국내 ETF 등락률 상위 (2026-12-09, 09:40)\n\n'))
        self.assertIn(' 1위 | KODEX 반도체(091160) | +6.84%', msg)
        self.assertTrue(msg.endswith('\n\n기준: 전일 대비 상승률 · 레버리지(단일종목 포함)·해외 제외'))
        server._etf_top_sent.clear()          # 재시작 가정: 파일로 중복 방지
        server.maybe_send_etf_top(self.at('2026-12-09T09:50'))
        self.assertEqual(self.send.call_count, 2)
        server.maybe_send_etf_top(self.at('2026-12-09T15:10'))
        self.assertEqual(self.send.call_count, 3)
        state = (Path(self.temp.name) / '.etf_top_sent').read_text().split('\n')
        self.assertEqual(state, ['2026-12-09 09:10', '2026-12-09 09:40', '2026-12-09 15:10'])

    def test_failed_slot_retries_until_next_slot(self):
        self.send.return_value = False
        server.maybe_send_etf_top(self.at('2026-12-09T09:10'))
        server.maybe_send_etf_top(self.at('2026-12-09T09:39'))
        self.assertEqual(self.send.call_count, 2)
        self.send.return_value = True
        server.maybe_send_etf_top(self.at('2026-12-09T09:40'))   # 다음 회차로 넘어감
        self.assertEqual(server._etf_top_sent, {'2026-12-09 09:40'})

    def test_failed_send_retries(self):
        self.send.side_effect = [False, True]
        server.maybe_send_etf_top(self.at('2026-12-09T10:10'))
        server.maybe_send_etf_top(self.at('2026-12-09T10:11'))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('2026-12-09 10:10', server._etf_top_sent)


if __name__ == '__main__':
    unittest.main()
