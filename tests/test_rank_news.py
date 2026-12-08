from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from test_rank_alerts import rank

NOW = datetime.fromisoformat('2026-12-09T10:00:00+09:00')


def resp(items, status=200):
    r = Mock(status_code=status, text='{"errorCode":"024"}')
    r.json.return_value = {'items': items}
    return r


def art(title, pub, link='https://n.news.naver.com/a'):
    return {'title': title, 'link': link, 'originallink': 'https://x', 'pubDate': pub}


class RankNewsTests(unittest.TestCase):
    def test_only_last_hour_latest_three(self):
        items = [art('<b>삼성전자</b> 특징주 &quot;급등&quot;', 'Wed, 09 Dec 2026 09:55:00 +0900'),
                 art('본문에만 언급된 기사', 'Wed, 09 Dec 2026 09:50:00 +0900'),
                 art('삼성 전자 두번째', 'Wed, 09 Dec 2026 09:30:00 +0900'),
                 art('삼성전자 세번째', 'Wed, 09 Dec 2026 09:00:00 +0900'),
                 art('삼성전자 오래됨', 'Wed, 09 Dec 2026 08:59:00 +0900'),
                 art('삼성전자 네번째', 'Wed, 09 Dec 2026 09:10:00 +0900')]
        with patch.object(rank, 'NAVER_CLIENT_ID', 'i'), patch.object(rank, 'NAVER_CLIENT_SECRET', 's'), \
                patch.object(rank.requests, 'get', return_value=resp(items)) as get:
            news = rank.fetch_recent_news('삼성전자', NOW)
        self.assertEqual([n['title'] for n in news], ['삼성전자 특징주 "급등"', '삼성 전자 두번째', '삼성전자 세번째'])
        self.assertEqual([n['minutes_ago'] for n in news], [5, 30, 60])
        self.assertEqual(get.call_args.kwargs['params']['query'], '"삼성전자"')
        self.assertEqual(get.call_args.kwargs['params']['sort'], 'date')

    def test_hub_first_then_legacy_fallback_is_remembered(self):
        item = [art('삼성전자 기사', 'Wed, 09 Dec 2026 09:55:00 +0900')]
        with patch.object(rank, 'NAVER_CLIENT_ID', 'i'), patch.object(rank, 'NAVER_CLIENT_SECRET', 's'), \
                patch.object(rank, '_news_endpoint_index', 0), \
                patch.object(rank.requests, 'get', return_value=resp(item)) as get:
            self.assertEqual(len(rank.fetch_recent_news('삼성전자', NOW)), 1)
            self.assertIn('naverapihub.apigw.ntruss.com', get.call_args.args[0])
            self.assertEqual(get.call_args.kwargs['headers'],
                             {'X-NCP-APIGW-API-KEY-ID': 'i', 'X-NCP-APIGW-API-KEY': 's'})
            get.side_effect = [resp([], 401), resp(item)]       # HUB 거부 → Legacy 성공
            self.assertEqual(len(rank.fetch_recent_news('삼성전자', NOW)), 1)
            self.assertIn('openapi.naver.com', get.call_args.args[0])
            get.side_effect = None
            rank.fetch_recent_news('삼성전자', NOW)                # 성공한 방식을 먼저 사용
            self.assertIn('openapi.naver.com', get.call_args.args[0])
            get.return_value = resp([], 401)
            self.assertIsNone(rank.fetch_recent_news('삼성전자', NOW))   # 둘 다 거부

    def test_no_keys_or_failure_returns_none(self):
        with patch.object(rank, 'NAVER_CLIENT_ID', None):
            self.assertIsNone(rank.fetch_recent_news('삼성전자', NOW))
        with patch.object(rank, 'NAVER_CLIENT_ID', 'i'), patch.object(rank, 'NAVER_CLIENT_SECRET', 's'), \
                patch.object(rank.requests, 'get', side_effect=Exception('timeout')):
            self.assertIsNone(rank.fetch_recent_news('삼성전자', NOW))

    def test_message_with_news_is_html_escaped(self):
        alerts = [{'stk_nm': 'S&T', 'bigd_rank': '3', 'past_curr_prc': '+12300', 'base_comp_chgr': '+3.10'},
                  {'stk_nm': '무뉴스', 'bigd_rank': '5', 'past_curr_prc': '+100', 'base_comp_chgr': '+2.00'}]
        news = {'S&T': [{'title': 'A<B> 급등', 'link': 'https://n.news/a?x=1&y=2', 'minutes_ago': 7}],
                '무뉴스': []}
        with patch.object(rank, 'fetch_recent_news', side_effect=lambda name, now: news[name]), \
                patch.object(rank, 'send_telegram_message') as send:
            rank.notify_surge_alerts(alerts, NOW)
        text = send.call_args.args[0]
        self.assertEqual(send.call_args.kwargs, {'parse_mode': 'HTML'})
        self.assertEqual(text.splitlines()[:4], [
            '🟢 3위 | S&amp;T | 12,300원 | +3.10%',
            '   📰 <a href="https://n.news/a?x=1&amp;y=2">A&lt;B&gt; 급등</a> (7분 전)',
            '🟢 5위 | 무뉴스 | 100원 | +2.00%',
            '   📰 1시간 내 뉴스 없음'])


if __name__ == '__main__':
    unittest.main()
