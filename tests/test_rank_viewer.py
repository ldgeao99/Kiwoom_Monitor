import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

path = Path(__file__).resolve().parents[1] / 'apps/rank_monitor/viewer_server.py'
spec = importlib.util.spec_from_file_location('viewer_server', path)
viewer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(viewer)


class ViewerFileTests(unittest.TestCase):
    def test_us_files_are_listed_and_served_but_others_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('rank_snapshots_2026-12-02.jsonl', 'rank_snapshots_2026-12-03.jsonl',
                         'us_rank_snapshots_2026-12-03.jsonl', 'us_rank_snapshots_2026-12-02.jsonl',
                         'evil.jsonl', 'xus_rank_snapshots_2026-12-03.jsonl'):
                Path(tmp, name).write_text('{}\n', encoding='utf-8')
            viewer.DATA_DIR = tmp
            server = viewer.ThreadingHTTPServer(('127.0.0.1', 0), viewer.ViewerHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            base = f'http://127.0.0.1:{server.server_address[1]}'
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 로컬 서버는 프록시 우회
            names = [f['name'] for f in json.load(opener.open(base + '/api/files'))]
            self.assertEqual(names, ['rank_snapshots_2026-12-03.jsonl', 'us_rank_snapshots_2026-12-03.jsonl',
                                     'rank_snapshots_2026-12-02.jsonl', 'us_rank_snapshots_2026-12-02.jsonl'])
            self.assertEqual(opener.open(base + '/daily_snapshot/us_rank_snapshots_2026-12-03.jsonl').status, 200)
            with self.assertRaises(urllib.error.HTTPError) as blocked:
                opener.open(base + '/daily_snapshot/xus_rank_snapshots_2026-12-03.jsonl')
            self.assertEqual(blocked.exception.code, 403)


if __name__ == '__main__':
    unittest.main()
