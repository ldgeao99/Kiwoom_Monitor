import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for folder in ('.git', 'bin', 'apps/dashboard', 'apps/rank_monitor'):
            (self.root / folder).mkdir(parents=True)
        for name in ('deploy.sh', 'auto_deploy.sh'):
            shutil.copy(ROOT / name, self.root / name)
        self.env = dict(os.environ, PATH=str(self.root / 'bin') + ':' + os.environ['PATH'],
                        TEST_DEPLOY_ROOT=str(self.root))
        self.stub('git', '''#!/bin/bash
case "$1" in
 fetch) exit 0 ;;
 pull) [ "$TEST_PULL_FAIL" = 1 ] && exit 1; touch "$TEST_DEPLOY_ROOT/updated" ;;
 rev-parse) if [ "$2" = origin/main ] || [ -f "$TEST_DEPLOY_ROOT/updated" ]; then echo new; else echo old; fi ;;
esac
''')
        self.stub('pkill', '#!/bin/bash\necho "$*" >> "$TEST_DEPLOY_ROOT/stops"\n')
        self.stub('sleep', '#!/bin/bash\nexec /bin/sleep 0.1\n')
        self.stub('python3', '''#!/bin/bash
if [ -e /proc/$$/fd/9 ]; then echo 'inherited deploy lock'; exit 99; fi
echo "$$" >> "$TEST_DEPLOY_ROOT/pids"
echo "$PWD|$*" >> "$TEST_DEPLOY_ROOT/starts"
if [ "$TEST_RANK_FAIL" = 1 ] && [ "$2" = rank_monitor_main.py ]; then exit 1; fi
exec -a "python3 $*" /bin/sleep 60
''')
        self.addCleanup(self.stop_stubs)

    def stub(self, name, text):
        path = self.root / 'bin' / name
        path.write_text(text)
        path.chmod(0o755)

    def stop_stubs(self):
        pids = self.root / 'pids'
        if pids.exists():
            for pid in pids.read_text().splitlines():
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def run_deploy(self, script):
        return subprocess.run(['bash', str(self.root / script)], cwd='/tmp', env=self.env,
                              capture_output=True, text=True, timeout=10)

    def wait_starts(self, count, timeout=3):
        # 백그라운드로 띄운 프로세스는 스크립트 종료 직후 아주 잠깐 늦게 시작될 수 있다.
        path, end = self.root / 'starts', time.time() + timeout
        while time.time() < end:
            if path.exists() and len(path.read_text().splitlines()) >= count:
                time.sleep(0.2)
                break
            time.sleep(0.05)
        return path.read_text().splitlines() if path.exists() else []

    def assert_both_restarted(self, script):
        result = self.run_deploy(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = [f'{self.root}/apps/dashboard|-u dashboard_server.py',
                    f'{self.root}/apps/rank_monitor|-u rank_monitor_main.py']
        if script == 'auto_deploy.sh':   # 꺼져 있던 스냅샷 뷰어도 함께 띄운다(재시작 아님)
            expected.append(f'{self.root}/apps/rank_monitor|-u viewer_server.py')
        self.assertCountEqual(self.wait_starts(len(expected)), expected)
        stops = (self.root / 'stops').read_text()
        self.assertIn('dashboard_server.py', stops)
        self.assertTrue(any(re.search(line.removeprefix('-f '), 'rank_monitor_main.py')
                            for line in stops.splitlines()))
        # Background children must not retain the cron deployment lock.
        unlocked = subprocess.run(['flock', '-n', str(self.root / '.git/auto-deploy.lock'), 'true'])
        self.assertEqual(unlocked.returncode, 0)

    def test_manual_restarts_both_from_any_directory(self):
        self.assert_both_restarted('deploy.sh')

    def test_auto_restarts_both_once_when_remote_changes(self):
        self.assert_both_restarted('auto_deploy.sh')

    def test_auto_no_change_does_not_stop_or_start(self):
        (self.root / 'updated').touch()
        self.run_deploy('auto_deploy.sh')                # 재부팅 직후처럼 모두 꺼진 상태 → 세 개 시작
        self.assertEqual(len(self.wait_starts(3)), 3)
        (self.root / 'starts').unlink()
        result = self.run_deploy('auto_deploy.sh')       # 모두 돌고 있으면 아무것도 하지 않음
        self.assertEqual(result.returncode, 0)
        self.assertFalse((self.root / 'stops').exists())
        self.assertFalse((self.root / 'starts').exists())

    def test_auto_starts_missing_processes_without_stopping(self):
        (self.root / 'updated').touch()
        result = self.run_deploy('auto_deploy.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / 'stops').exists())
        self.assertCountEqual(self.wait_starts(3), [f'{self.root}/apps/dashboard|-u dashboard_server.py',
                                       f'{self.root}/apps/rank_monitor|-u rank_monitor_main.py',
                                       f'{self.root}/apps/rank_monitor|-u viewer_server.py'])
        unlocked = subprocess.run(['flock', '-n', str(self.root / '.git/auto-deploy.lock'), 'true'])
        self.assertEqual(unlocked.returncode, 0)

    def test_failed_pull_leaves_existing_processes_alone(self):
        self.env['TEST_PULL_FAIL'] = '1'
        for script in ('deploy.sh', 'auto_deploy.sh'):
            result = self.run_deploy(script)
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'stops').exists())
        self.assertFalse((self.root / 'starts').exists())

    def test_failed_rank_start_is_reported(self):
        self.env['TEST_RANK_FAIL'] = '1'
        for script in ('deploy.sh', 'auto_deploy.sh'):
            (self.root / 'updated').unlink(missing_ok=True)
            result = self.run_deploy(script)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('순위 모니터 시작 실패', result.stdout)


if __name__ == '__main__':
    unittest.main()
