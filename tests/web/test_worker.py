import tempfile
import unittest
from pathlib import Path
from backend.worker import InstanceLock, run_once, supervise
from backend.settings import Settings
from backend.repository import Repository
import subprocess
import sys
import time


class WorkerTests(unittest.TestCase):
    def test_lock_excludes_second_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'worker.lock'
            with InstanceLock(path):
                with self.assertRaises(RuntimeError):
                    with InstanceLock(path):
                        pass
            with InstanceLock(path):
                pass

    def test_timeout_terminates_child(self):
        p = subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'])
        self.assertFalse(supervise(p,0.1,lambda:None))
        self.assertIsNotNone(p.poll())

    def test_child_failure_is_durable_not_running_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(Path(tmp),Path(tmp)/'web')
            repo = Repository(settings.db)
            task = repo.create({'name':'invalid','mode':'history','categories':['missing'],'history_tags':['absent'],'timeout_minutes':1},'worker-test')
            self.assertTrue(run_once(settings,repo))
            self.assertEqual('FAILED',repo.get(task['id'])['status'])
            self.assertIsNone(repo.claim())
