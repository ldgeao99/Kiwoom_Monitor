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

    def test_us_detection(self):
        for nm, idx in (('TIGER 미국S&P500', ''), ('KODEX 미국나스닥100', ''),
                        ('ACE 테슬라밸류체인액티브', ''), ('SOL 필라델피아반도체', ''),
                        ('KODEX 빅테크10', ''), ('어떤 ETF', 'NYSE FANG+ Index'),
                        ('어떤 ETF', 'Solactive US AI Index')):
            self.assertTrue(server.is_us_etf({'stk_nm': nm, 'trace_idex_nm': idx}), (nm, idx))
        for nm, idx in (('KODEX 200', '코스피 200'), ('TIGER 반도체', 'KRX 반도체'),
                        ('KODEX 일본TOPIX100', 'TOPIX 100'), ('TIGER 차이나전기차', ''),
                        ('KODEX 2차전지산업', None), ('KODEX K-메타버스액티브', '')):
            self.assertFalse(server.is_us_etf({'stk_nm': nm, 'trace_idex_nm': idx}), (nm, idx))

    def test_all_pages_filtered_and_sorted(self):
        page1 = [item('L1', 'KODEX 레버리지', '+9.00')] + \
                [item(f'A{i}', 'ETF', f'+{i}.00') for i in range(6)]
        page2 = [item(f'B{i}', 'ETF', f'+{i}.50') for i in range(6)] + [item('', '', '+99')]
        with patch.object(server.time, 'sleep'), \
                patch.object(server.requests, 'post',
                             side_effect=[response(page1, 'Y', 'k1'), response(page2)]) as post:
            got = server.fetch_etf_change_top('t')
        self.assertEqual([x['stk_cd'] for x in got],
                         ['B5', 'A5', 'B4', 'A4', 'B3', 'A3', 'B2', 'A2', 'B1', 'A1'])
        self.assertEqual(post.call_args.kwargs['headers']['next-key'], 'k1')
        self.assertEqual(post.call_args.kwargs['headers']['api-id'], 'ka40004')


class EtfQuotesWebTests(unittest.TestCase):
    def test_us_flag_for_web_filter(self):
        rows = [{'stk_cd': '360750', 'stk_nm': 'TIGER 미국S&P500', 'trace_idex_nm': 'S&P 500',
                 'close_pric': '20000', 'pre_rt': '+1.00', 'trde_qty': '10'},
                {'stk_cd': '091160', 'stk_nm': 'KODEX 반도체', 'trace_idex_nm': 'KRX 반도체',
                 'close_pric': '30000', 'pre_rt': '+2.00', 'trde_qty': '10'},
                {'stk_cd': '999999', 'stk_nm': '어떤 ETF', 'trace_idex_nm': 'NYSE FANG+ Index',
                 'close_pric': '10000', 'pre_rt': '-1.00', 'trde_qty': '10'}]
        with patch.object(server, '_etf_quotes_cache', {'ts': 0, 'data': None}), \
                patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server.requests, 'post', return_value=response(rows)):
            data = server.build_etf_quotes()
        self.assertEqual({x['code']: x['us'] for x in data['items']},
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

    def test_two_slots_trading_days_and_dedup(self):
        for t in ('2026-12-09T09:09', '2026-12-09T10:30', '2026-12-12T09:20',
                  '2026-12-25T09:20'):
            server.maybe_send_etf_top(self.at(t))
        self.send.assert_not_called()
        server.maybe_send_etf_top(self.at('2026-12-09T09:10'))
        server.maybe_send_etf_top(self.at('2026-12-09T09:15'))
        self.assertEqual(self.send.call_count, 1)
        server.maybe_send_etf_top(self.at('2026-12-09T09:20'))     # 09:10 발송 후에도 09:20 회차 발송
        server.maybe_send_etf_top(self.at('2026-12-09T09:35'))
        self.assertEqual(self.send.call_count, 2)
        msg = self.send.call_args.args[0]
        self.assertTrue(msg.startswith('🟢 🇰🇷 국내 ETF 등락률 상위 (2026-12-09, 09:20)\n\n'))
        self.assertIn(' 1위 | KODEX 반도체(091160) | +6.84%', msg)
        self.assertTrue(msg.endswith('\n\n기준: 전일 대비 상승률 · 레버리지(단일종목 포함) 제외'))
        server._etf_top_sent.clear()          # 재시작 가정: 파일로 중복 방지
        server.maybe_send_etf_top(self.at('2026-12-09T09:45'))
        self.assertEqual(self.send.call_count, 2)
        server.maybe_send_etf_top(self.at('2026-12-09T10:00'))
        self.assertEqual(self.send.call_count, 3)
        state = (Path(self.temp.name) / '.etf_top_sent').read_text().split('\n')
        self.assertEqual(state, ['2026-12-09 09:10', '2026-12-09 09:20', '2026-12-09 10:00'])

    def test_failed_slot_retry_stops_at_next_slot(self):
        self.send.return_value = False
        server.maybe_send_etf_top(self.at('2026-12-09T09:10'))
        server.maybe_send_etf_top(self.at('2026-12-09T09:19'))
        self.send.return_value = True
        server.maybe_send_etf_top(self.at('2026-12-09T09:20'))
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(server._etf_top_sent, {'2026-12-09 09:20'})

    def test_failed_send_retries(self):
        self.send.side_effect = [False, True]
        server.maybe_send_etf_top(self.at('2026-12-09T10:00'))
        server.maybe_send_etf_top(self.at('2026-12-09T10:01'))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('2026-12-09 10:00', server._etf_top_sent)


if __name__ == '__main__':
    unittest.main()
