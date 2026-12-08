from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_amount_surge import server


def item(code, nm, enm, rate):
    return {'stk_cd': code, 'stk_nm': nm, 'stk_enm': enm, 'cur_prc': '+52.3100', 'flu_rt': rate}


def response(rows, cont='N', key=''):
    r = Mock(headers={'cont-yn': cont, 'next-key': key})
    r.json.return_value = {'return_code': 0, 'result_list': rows}
    return r


class LeverageFilterTests(unittest.TestCase):
    def test_leverage_names(self):
        for nm, enm in (('애플 레버리지 2배 ETF', ''), ('반도체 3배 불', ''),
                        ('', 'ProShares UltraPro QQQ'), ('', 'Direxion Daily TSLA Bull 2X'),
                        ('', 'Tesla 1.5X Long')):
            self.assertTrue(server.is_leveraged_etf({'stk_nm': nm, 'stk_enm': enm}), (nm, enm))
        for nm, enm in (('반도체 ETF', 'iShares Semiconductor'), ('S&P500 인버스', 'Short S&P500'),
                        ('', 'SPDR S&P 500 ETF')):
            self.assertFalse(server.is_leveraged_etf({'stk_nm': nm, 'stk_enm': enm}), (nm, enm))

    def test_pages_until_ten_non_leveraged(self):
        page1 = [item(f'L{i}', '레버리지', '', '+9') for i in range(5)] + \
                [item(f'A{i}', 'ETF', '', '+5') for i in range(6)]
        page2 = [item(f'B{i}', 'ETF', '', '+3') for i in range(6)]
        with patch.object(server.requests, 'post',
                          side_effect=[response(page1, 'Y', 'k1'), response(page2)]) as post:
            got = server.fetch_us_etf_change_top('t')
        self.assertEqual([x['stk_cd'] for x in got],
                         [f'A{i}' for i in range(6)] + [f'B{i}' for i in range(4)])
        self.assertEqual(post.call_args.kwargs['headers']['next-key'], 'k1')
        self.assertEqual(post.call_args.kwargs['json']['sort_tp'], '1')


class UsEtfScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patches = [patch.object(server, 'DATA_DIR', self.temp.name),
                   patch.object(server, '_us_etf_top_sent', set()),
                   patch.object(server, 'TELEGRAM_BOT_TOKEN', 'x'),
                   patch.object(server, 'TELEGRAM_CHAT_ID', 'x'),
                   patch.object(server, 'cached_token', return_value='t'),
                   patch.object(server, 'fetch_us_etf_change_top',
                                return_value=[item('URNM', '우라늄 ETF', '', '+6.84')]),
                   patch.object(server, 'send_telegram_message', return_value=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.send = server.send_telegram_message

    def at(self, s):
        return datetime.fromisoformat(s + '+09:00')

    def test_two_slots_weekdays_and_dedup(self):
        for t in ('2026-12-09T09:29', '2026-12-09T10:30', '2026-12-12T09:30'):
            server.maybe_send_us_etf_top(self.at(t))
        self.send.assert_not_called()
        server.maybe_send_us_etf_top(self.at('2026-12-09T09:30'))
        server.maybe_send_us_etf_top(self.at('2026-12-09T09:45'))
        self.assertEqual(self.send.call_count, 1)
        msg = self.send.call_args.args[0]
        self.assertTrue(msg.startswith('🇺🇸 미국 ETF 등락률 상위 (2026-12-09, 09:30)'))
        self.assertIn(' 1위 | 우라늄 ETF(URNM) | $52.31 | +6.84%', msg)
        server._us_etf_top_sent.clear()          # 재시작 가정: 파일로 중복 방지
        server.maybe_send_us_etf_top(self.at('2026-12-09T09:50'))
        self.assertEqual(self.send.call_count, 1)
        server.maybe_send_us_etf_top(self.at('2026-12-09T10:00'))
        self.assertEqual(self.send.call_count, 2)
        state = (Path(self.temp.name) / '.us_etf_top_sent').read_text().split('\n')
        self.assertEqual(state, ['2026-12-09 09:30', '2026-12-09 10:00'])

    def test_failed_send_retries(self):
        self.send.side_effect = [False, True]
        server.maybe_send_us_etf_top(self.at('2026-12-09T10:00'))
        server.maybe_send_us_etf_top(self.at('2026-12-09T10:01'))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('2026-12-09 10:00', server._us_etf_top_sent)


if __name__ == '__main__':
    unittest.main()
