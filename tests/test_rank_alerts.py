from datetime import datetime, timedelta
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / 'apps/rank_monitor/rank_monitor_main.py'
spec = importlib.util.spec_from_file_location('rank_monitor_main', path)
rank = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rank)


def snapshot(prefix='a'):
    return [{'stk_cd':f'{prefix}{i:05}', 'bigd_rank':str(i), 'rank_chg':'0',
             'prev_base_chgr':'+0.9'} for i in range(1, 21)]


class RankAlertTests(unittest.TestCase):
    def test_first_sample_ignores_api_jump_but_keeps_top_two_exception(self):
        items = snapshot()
        items[2]['rank_chg'] = '99'
        previous = {}
        changes = rank.compute_rank_changes(items, previous)
        self.assertTrue(all(value is None for value in changes.values()))
        self.assertEqual(len(previous), 20)
        self.assertEqual([r['bigd_rank'] for r in rank.find_surge_alerts(items, changes)], ['1', '2'])

    def test_new_third_place_alerts_despite_zero_api_change(self):
        previous = {}
        rank.compute_rank_changes(snapshot(), previous)
        items = snapshot()
        items[2].update(stk_cd='388050', stk_nm='지투파워', prev_base_chgr='+8.81')
        changes = rank.compute_rank_changes(items, previous)
        self.assertEqual(changes['388050'], 18)
        self.assertIn(items[2], rank.find_surge_alerts(items, changes))

    def test_new_entry_threshold_and_price_condition(self):
        previous = {}
        rank.compute_rank_changes(snapshot(), previous)
        items = snapshot('b')
        items[2]['prev_base_chgr'] = '+0.89'
        changes = rank.compute_rank_changes(items, previous)
        alerted = [int(r['bigd_rank']) for r in rank.find_surge_alerts(items, changes)]
        self.assertIn(16, alerted)  # 21 - 16 = 5
        self.assertNotIn(17, alerted)
        self.assertNotIn(3, alerted)

    def test_existing_ranks_use_actual_difference(self):
        previous = {}
        rank.compute_rank_changes(snapshot(), previous)
        items = snapshot()
        items[2]['stk_cd'], items[9]['stk_cd'] = items[9]['stk_cd'], items[2]['stk_cd']
        changes = rank.compute_rank_changes(items, previous)
        self.assertEqual(changes[items[2]['stk_cd']], 7)
        self.assertEqual(changes[items[9]['stk_cd']], -7)

    def test_removed_stock_does_not_keep_old_rank(self):
        previous = {}
        rank.compute_rank_changes(snapshot(), previous)
        rank.compute_rank_changes(snapshot('b'), previous)
        self.assertNotIn('a00003', previous)
        items = snapshot('b')
        items[2]['stk_cd'] = 'a00003'
        self.assertEqual(rank.compute_rank_changes(items, previous)['a00003'], 18)

    def test_incomplete_snapshots_do_not_replace_baseline(self):
        previous = {}
        rank.compute_rank_changes(snapshot(), previous)
        before = dict(previous)
        invalids = [[], snapshot()[:19], snapshot()+snapshot()[:1],
                    [dict(item, bigd_rank='3') for item in snapshot()],
                    [dict(item, stk_cd='same') for item in snapshot()]]
        for items in invalids:
            self.assertFalse(rank.is_complete_rank_snapshot(items))
            changes = rank.compute_rank_changes(items, previous)
            self.assertTrue(all(value is None for value in changes.values()))
            self.assertEqual(previous, before)

    def test_fetch_retries_partial_and_does_not_return_invalid_data(self):
        with patch.object(rank, 'fn_ka00198', side_effect=[{'item_inq_rank':snapshot()[:19]}, {'item_inq_rank':snapshot()}]), \
                patch.object(rank.time, 'sleep'):
            self.assertEqual(len(rank.fetch_rank_list('token', {})), 20)
        with patch.object(rank, 'fn_ka00198', return_value={'item_inq_rank':snapshot()[:19]}), \
                patch.object(rank.time, 'sleep'):
            self.assertIsNone(rank.fetch_rank_list('token', {}))

    def test_one_hour_cooldown_and_recording_windows_unchanged(self):
        item = {'stk_cd':'388050'}
        last = {}
        now = datetime.fromisoformat('2026-11-03T18:22:31+09:00')
        self.assertEqual(rank.filter_alert_cooldown([item], last, now), [item])
        self.assertEqual(rank.filter_alert_cooldown([item], last, now+timedelta(minutes=59)), [])
        self.assertEqual(rank.filter_alert_cooldown([item], last, now+timedelta(hours=1)), [item])
        self.assertTrue(rank.is_recording_hours(now))
        self.assertFalse(rank.is_notify_blackout(now))


def us_raw(prefix='U', size=20):
    return [{'rank':f'{i:02}', 'stk_cd':f'{prefix}{i}', 'stk_nm':f'미국{i}', 'sign':'', 'chg_val':'00',
             'curr_pric':'1097.2200', 'sign_for_gjga':'+', 'diff_rate_for_gjga':'4.3200',
             'sign_for_prev':'+', 'diff_rate_for_prev':'0.9000', 'stex_tp':'ND'} for i in range(1, size + 1)]


class UsRankTests(unittest.TestCase):
    def test_normalize_signs_rank_order_and_limit(self):
        raw = list(reversed(us_raw(size=25)))
        raw[-1].update(sign_for_prev='-', diff_rate_for_prev='0.1300')     # 1위: 직전비 하락
        raw[-2].update(sign_for_gjga='', diff_rate_for_gjga='0.0000')      # 2위: 보합
        items = rank.normalize_us_rank_items(raw + [{'rank':'xx'}, 'bad'])
        self.assertEqual([i['bigd_rank'] for i in items], [str(n) for n in range(1, 21)])
        self.assertEqual(items[0]['prev_base_chgr'], '-0.13')
        self.assertEqual(items[0]['base_comp_chgr'], '+4.32')
        self.assertEqual(items[1]['base_comp_chgr'], '+0.00')
        self.assertEqual(items[0]['past_curr_prc'], '1097.2200')
        self.assertEqual(items[0]['stex_tp'], 'ND')                        # 원본 필드 보존
        self.assertTrue(rank.is_complete_rank_snapshot(items, 20))

    def test_fetch_retries_short_and_accepts_partial_list_size(self):
        with patch.object(rank, 'fn_usa01980', side_effect=[{'result_list':us_raw(size=9)},
                                                            {'result_list':us_raw(size=15)}]), \
                patch.object(rank.time, 'sleep'):
            self.assertEqual(len(rank.fetch_us_rank_list('token', {})), 15)
        with patch.object(rank, 'fn_usa01980', return_value={'result_list':us_raw(size=9)}), \
                patch.object(rank.time, 'sleep'):
            self.assertIsNone(rank.fetch_us_rank_list('token', {}))
        gap = us_raw(); gap[4]['rank'] = '21'                                # 5위 누락
        with patch.object(rank, 'fn_usa01980', return_value={'result_list':gap}), \
                patch.object(rank.time, 'sleep'):
            self.assertIsNone(rank.fetch_us_rank_list('token', {}))

    def test_us_windows_follow_new_york_time_and_dst(self):
        kst = lambda text: datetime.fromisoformat(text + '+09:00')
        # 겨울(EST, KST-14h)
        self.assertTrue(rank.is_us_recording_hours(kst('2026-12-03T18:00:00')))    # ET 목 04:00
        self.assertFalse(rank.is_us_recording_hours(kst('2026-12-03T17:59:00')))
        self.assertTrue(rank.is_us_recording_hours(kst('2026-12-05T09:59:00')))    # ET 금 19:59(한국 토요일)
        self.assertFalse(rank.is_us_recording_hours(kst('2026-12-05T10:00:00')))   # ET 금 20:00
        self.assertFalse(rank.is_us_recording_hours(kst('2026-12-06T02:00:00')))   # ET 토
        self.assertTrue(rank.is_us_notify_blackout(kst('2026-12-03T23:30:30')))    # ET 09:30
        self.assertFalse(rank.is_us_notify_blackout(kst('2026-12-03T23:31:00')))
        # 여름(EDT, KST-13h)
        self.assertTrue(rank.is_us_recording_hours(kst('2026-07-01T17:00:00')))    # ET 04:00
        self.assertFalse(rank.is_us_recording_hours(kst('2026-07-01T16:59:00')))
        self.assertTrue(rank.is_us_notify_blackout(kst('2026-07-01T22:30:00')))    # ET 09:30

    def test_us_cycle_uses_domestic_rules_and_us_message(self):
        import tempfile
        market, state = rank.MARKET_CONFIGS['us'], rank.new_market_state()
        now = datetime.fromisoformat('2026-12-04T00:10:01+09:00')               # ET 12/03 10:10
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(rank, 'SNAPSHOT_DIR', tmp), \
                patch.object(rank, 'send_telegram_message') as send:
            first = rank.normalize_us_rank_items(us_raw())
            sent = rank.process_market_cycle(market, state, first, now)
            self.assertEqual([i['bigd_rank'] for i in sent], ['1', '2'])         # 첫 표본은 상위 2위 예외만
            message = send.call_args.args[0]
            self.assertTrue(message.startswith('🇺🇸 미국주식 조회순위 급등\n🟢 1위 | 미국1(U1) | $1,097.22 | +4.32%'))
            self.assertIn('(미국 동부 04:00, 09:30 직후엔 1분간 탐지스킵)', message)
            self.assertTrue((Path(tmp) / 'us_rank_snapshots_2026-12-03.jsonl').exists())

            nxt = us_raw(); nxt[2]['stk_cd'] = 'NEW'                             # 20위 밖 → 3위 신규 진입
            sent = rank.process_market_cycle(market, state, rank.normalize_us_rank_items(nxt),
                                             now + timedelta(seconds=30))
            self.assertEqual([i['stk_cd'] for i in sent], ['NEW'])               # 1·2위는 1시간 쿨다운

            with patch.object(rank, 'is_us_notify_blackout', return_value=True):
                market = dict(market, is_blackout=rank.is_us_notify_blackout)
                self.assertEqual(rank.process_market_cycle(market, state, first, now), [])

    def test_domestic_cycle_message_unchanged(self):
        import tempfile
        items = snapshot()
        for item in items:
            item.update(stk_nm='국내', past_curr_prc='+12300', base_comp_chgr='+3.10')
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(rank, 'SNAPSHOT_DIR', tmp), \
                patch.object(rank, 'send_telegram_message') as send:
            rank.process_market_cycle(rank.MARKET_CONFIGS['kr'], rank.new_market_state(), items,
                                      datetime.fromisoformat('2026-12-03T10:00:01+09:00'))
            self.assertTrue((Path(tmp) / 'rank_snapshots_2026-12-03.jsonl').exists())
        self.assertEqual(send.call_args.args[0].splitlines()[0], '🟢 1위 | 국내 | 12,300원 | +3.10%')
        self.assertIn('(08:00, 09:00 직후엔 1분간 탐지스킵)', send.call_args.args[0])
        self.assertIn('(20위 밖 신규 진입은 최소 상승폭으로 판정)', send.call_args.args[0])


class TokenRefreshTests(unittest.TestCase):
    def test_expired_token_is_refreshed_once_and_shared(self):
        calls = []
        def fetch(token):
            calls.append(token)
            if token == 'old':
                raise rank.TokenExpiredError('8005')
            return ['ok']
        market = {'label':'미국', 'fetch':fetch}
        box = {'token':'old'}
        with patch.object(rank, 'get_access_token', return_value='new'):
            self.assertEqual(rank.fetch_with_token_refresh(market, box), ['ok'])
        self.assertEqual((calls, box['token']), (['old', 'new'], 'new'))
        with patch.object(rank, 'get_access_token', return_value=None):
            self.assertIsNone(rank.fetch_with_token_refresh(market, {'token':'old'}))
