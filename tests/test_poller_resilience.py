import unittest
from unittest.mock import patch

from test_amount_surge import server


class PollerResilienceTests(unittest.TestCase):
    def test_token_failure_is_ordinary_exception(self):
        with patch.object(server, 'get_access_token', return_value=None):
            with self.assertRaises(RuntimeError):
                server.poll_once(None, server.MARKETS[0])

    def test_poller_thread_restarts_after_exit(self):
        calls = []

        def run_loop(*args):
            calls.append(1)
            if len(calls) == 1:
                raise SystemExit('boom')
            raise KeyboardInterrupt  # 테스트 종료용

        sleeps = []

        def sleep(sec):
            sleeps.append(sec)
            if len(sleeps) >= 2:
                raise StopIteration

        with patch.object(server, 'run_loop', side_effect=run_loop), \
                patch.object(server.time, 'sleep', side_effect=sleep):
            with self.assertRaises(StopIteration):
                server.poller_thread()
        self.assertEqual(len(calls), 2)          # SystemExit 뒤에도 다시 실행됨


if __name__ == '__main__':
    unittest.main()
