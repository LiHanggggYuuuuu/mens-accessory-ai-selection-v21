import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from backend.repository import Repository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'web.db'
        self.repo = Repository(self.path)

    def test_duplicate_submission_and_conflicting_payload(self):
        a = self.repo.create({'name': 'first'}, 'same-key')
        self.assertEqual(a['id'], self.repo.create({'name': 'first'}, 'same-key')['id'])
        with self.assertRaises(ValueError):
            self.repo.create({'name': 'second'}, 'same-key')

    def test_atomic_claim_and_terminal_not_reclaimed(self):
        task = self.repo.create({'name': 'first'}, 'same-key')
        with ThreadPoolExecutor(4) as pool:
            claims = list(pool.map(lambda _: self.repo.claim(), range(4)))
        self.assertEqual(1, sum(v is not None for v in claims))
        self.repo.finish(task['id'], 'SUCCEEDED')
        self.assertIsNone(self.repo.claim())

    def test_results_survive_reopen_and_recovery(self):
        task = self.repo.create({'name': 'first'}, 'same-key')
        self.repo.claim()
        self.repo.save_results(task['id'], [{'product_key': 'yiwugo:1', 'title': 'ring'}])
        Repository(self.path).recover()
        self.assertEqual('INTERRUPTED', self.repo.get(task['id'])['status'])
        self.assertEqual('ring', self.repo.results(task['id'])[0]['title'])
        self.repo.finish(task['id'], 'SUCCEEDED')
        self.repo.recover()
        self.assertEqual('SUCCEEDED', self.repo.get(task['id'])['status'])

    def test_retry_has_new_identity_and_keeps_original(self):
        first = self.repo.create({'name': 'first'}, 'one')
        self.repo.claim()
        self.repo.finish(first['id'], 'FAILED', 'source unavailable')
        second = self.repo.create(first['params'], 'two', parent_id=first['id'])
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(first['id'], second['parent_id'])
        self.assertEqual('FAILED', self.repo.get(first['id'])['status'])
