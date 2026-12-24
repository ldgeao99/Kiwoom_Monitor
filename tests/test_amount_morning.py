from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_amount_surge import server

NOW = datetime.fromisoformat('2026-12-21T10:00:00+09:00')


def rank_item(i, eok):
    return {'code': f'{i:06d}', 'name': f'종목{i}', 'amount_eok': eok, 'nxt': False,
            'rank': i, 'price': 1000, 'flu': 1.0}


class AmountMorningMessageTests(unittest.TestCase):
    def test_message_format_and_paging(self):
        index = {'001': {'trde_prica': '+12345678'}, '101': {'trde_prica': '8765432'}}
        pages = [{'items': [rank_item(i, e) for i, e in ((1, 81234.5), (2, 9876.4))], 'cont': 'Y', 'next': 'k'},
                 {'items': [rank_item(i, 500) for i in range(3, 20)], 'cont': 'N', 'next': ''}]
        with patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server, 'fetch_index', side_effect=lambda tok, cd: index[cd]), \
                patch.object(server, 'build_amount_rank', side_effect=pages) as rank:
            msg = server.build_amount_morning_message(NOW)
        lines = msg.split('\n')
        self.assertEqual(lines[:8], ['🟢 거래대금 (2026-12-21, 10:00)', '',
                                     '* 코스피 : 12.35조', '* 코스닥 : 8.77조', '',
                                     '순위 | 종목명 | 등락률 | 대금', '',
                                     '1위 | 종목1 | +1.0% | 8.12조'])
        self.assertEqual(lines[8], '2위 | 종목2 | +1.0% | 0.99조')
        self.assertEqual(lines[16], '10위 | 종목10 | +1.0% | 0.05조')
        self.assertEqual(lines[17:], ['', '* 거래대금 상위 10종목', '* 10시 발송, ETF/ETN제외'])
        self.assertEqual(rank.call_args_list[1].args, ('Y', 'k'))
        self.assertTrue(all(c.kwargs['exclude_etf_etn'] for c in rank.call_args_list))

    def test_falling_rate_sign(self):
        item = dict(rank_item(1, 13200), flu=-2.345)
        with patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server, 'fetch_index', return_value={'trde_prica': '100'}), \
                patch.object(server, 'build_amount_rank', return_value={'items': [item], 'cont': 'N', 'next': ''}):
            msg = server.build_amount_morning_message(NOW)
        self.assertIn('\n1위 | 종목1 | -2.3% | 1.32조\n', msg)

    def test_noon_title_and_footer(self):
        with patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server, 'fetch_index', return_value={'trde_prica': '100'}), \
                patch.object(server, 'build_amount_rank',
                             return_value={'items': [rank_item(1, 100)], 'cont': 'N', 'next': ''}):
            msg = server.build_amount_morning_message(datetime.fromisoformat('2026-12-21T12:03:00+09:00'))
        self.assertTrue(msg.startswith('🟢 거래대금 (2026-12-21, 12:03)\n'))
        self.assertTrue(msg.endswith('\n* 12시 발송, ETF/ETN제외'))

    def test_missing_index_value_is_error(self):
        with patch.object(server, 'cached_token', return_value='t'), \
                patch.object(server, 'fetch_index', return_value={'trde_prica': '0'}):
            with self.assertRaisesRegex(RuntimeError, '코스피 거래대금'):
                server.build_amount_morning_message(NOW)


class AmountMorningScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for p in (patch.object(server, 'DATA_DIR', self.temp.name),
                  patch.object(server, '_amount_morning_sent_day', None),
                  patch.object(server, 'TELEGRAM_BOT_TOKEN', 'x'),
                  patch.object(server, 'TELEGRAM_CHAT_ID', 'x'),
                  patch.object(server, 'build_amount_morning_message', return_value='msg'),
                  patch.object(server, 'send_telegram_message', return_value=True)):
            p.start(); self.addCleanup(p.stop)
        self.send = server.send_telegram_message

    def at(self, s):
        return datetime.fromisoformat(s + '+09:00')

    def test_10am_and_noon_trading_days_once_each(self):
        for t in ('2026-12-21T09:59', '2026-12-21T10:30', '2026-12-21T11:59', '2026-12-21T12:30',
                  '2026-12-19T10:00', '2026-12-25T12:00'):
            server.maybe_send_amount_morning(self.at(t))
        self.send.assert_not_called()
        server.maybe_send_amount_morning(self.at('2026-12-21T10:00'))
        server._amount_morning_sent_day = None          # 재시작 가정
        server.maybe_send_amount_morning(self.at('2026-12-21T10:05'))
        self.assertEqual(self.send.call_count, 1)
        server.maybe_send_amount_morning(self.at('2026-12-21T12:00'))
        server._amount_morning_sent_day = None
        server.maybe_send_amount_morning(self.at('2026-12-21T12:10'))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual((Path(self.temp.name) / '.amount_morning_sent').read_text(), '2026-12-21 12:00')
        server.maybe_send_amount_morning(self.at('2026-12-22T10:00'))   # 다음 날은 다시 발송
        self.assertEqual(self.send.call_count, 3)

    def test_legacy_state_file_means_10am_sent(self):
        (Path(self.temp.name) / '.amount_morning_sent').write_text('2026-12-21')
        server.maybe_send_amount_morning(self.at('2026-12-21T10:05'))
        self.send.assert_not_called()
        server.maybe_send_amount_morning(self.at('2026-12-21T12:00'))
        self.assertEqual(self.send.call_count, 1)

    def test_failure_retries(self):
        self.send.side_effect = [False, True]
        server.maybe_send_amount_morning(self.at('2026-12-21T12:00'))
        server.maybe_send_amount_morning(self.at('2026-12-21T12:01'))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(server._amount_morning_sent_day, '2026-12-21 12:00')


if __name__ == '__main__':
    unittest.main()
