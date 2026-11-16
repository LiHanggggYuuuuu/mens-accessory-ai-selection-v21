import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from backend.settings import Settings
from backend.repository import Repository
from backend.catalog import catalog, validate_task
from backend.services.selection_service import review_product, run_selection, evidence_for
from backend.services.online import BudgetSession, BudgetExceeded, assess_remote, visual_failure


class SelectionTests(unittest.TestCase):
    def test_visual_error_is_readable_without_leaking_response(self):
        code,message=visual_failure({'status':'missing','reason':'HTTP 401 secret-token'})
        self.assertEqual('MODEL_AUTH_FAILED',code)
        self.assertNotIn('secret-token',message)
        self.assertEqual('MODEL_INVALID_RESPONSE',visual_failure({'reason':'视觉返回无法解析: private output'})[0])
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = Settings(self.root, self.root / 'web')
        self.work = self.root / 'data/full_coverage/work/cov1'
        self.work.mkdir(parents=True)
        (self.root / 'data/category_pool.json').write_text(json.dumps({'confirmed': {'手饰': ['戒指']}}), encoding='utf-8')
        self.product = {'product_key': 'yiwugo:1', 'title': '男士戒指', 'image_url': 'https://example.com/a.jpg',
                        'product_url': 'https://www.yiwugo.com/product/detail/1.html',
                        'visual_status': 'ok', 'visual_score': 15, 'price_low':10, 'price_high':12, 'observed_at': '2020-01-01T00:00:00Z'}

    def test_expired_evidence_never_promoted(self):
        evidence = [{'field':'availability', 'value':{'state':'AVAILABLE'}, 'captured_at':'2020-01-01T00:00:00Z'}]
        result = review_product(self.product, evidence, '戒指')
        self.assertEqual('STALE', result['availability_status'])
        self.assertEqual('NEEDS_REVIEW', result['selection_status'])
        self.assertFalse(result['purchase_ready'])

    def test_fresh_and_missing_evidence(self):
        evidence = [{'field':'availability', 'value':{'state':'AVAILABLE'}, 'captured_at':datetime.now(timezone.utc).isoformat()}]
        self.assertEqual('SELECTED', review_product(self.product, evidence, '戒指')['selection_status'])
        self.assertEqual('UNKNOWN', review_product(self.product, [], '戒指')['availability_status'])

    def test_history_includes_unselected_and_never_writes_input(self):
        path = self.work / '戒指.json'
        path.write_text(json.dumps({'products':[self.product], 'selected':[]}),encoding='utf-8')
        before = path.read_bytes()
        repo = Repository(self.settings.db)
        params = {'name':'复核', 'mode':'history', 'categories':['戒指'], 'history_tags':['cov1']}
        task = repo.create(params, 'unique')
        repo.claim()
        with patch('socket.socket.connect', side_effect=AssertionError('history must be offline')):
            status = run_selection(self.settings, task, repo)
        self.assertEqual('SUCCEEDED', status)
        self.assertEqual(1, len(repo.results(task['id'])))
        self.assertEqual(before,path.read_bytes())
        self.assertEqual('UNKNOWN',repo.results(task['id'])[0]['availability_status'])

    def test_catalog_and_traversal_validation(self):
        self.assertIn('戒指',[c['id'] for c in catalog(self.settings)['categories']])
        with self.assertRaises(ValueError):
            validate_task(self.settings, {'mode':'history','categories':['戒指'],'history_tags':['../../secret']})

    def test_request_cap_stops_actual_transport(self):
        class Session:
            calls = 0
            cookies = {}
            def get(self, *args, **kwargs):
                self.calls += 1
                return 'ok'
        raw = Session()
        limited = BudgetSession(raw, 1)
        self.assertEqual('ok',limited.get('https://www.yiwugo.com/a'))
        with self.assertRaises(BudgetExceeded):
            limited.get('https://www.yiwugo.com/b')
        self.assertEqual(1, raw.calls)

    def test_source_redirect_is_not_followed_outside_budget(self):
        class Session:
            def get(self, url, **kwargs):
                self.follow = kwargs.get('allow_redirects',True)
                return type('Response',(),{'status_code':302})()
        raw=Session()
        with self.assertRaises(BudgetExceeded):
            BudgetSession(raw,1).get('https://www.yiwugo.com/a')
        self.assertFalse(raw.follow)

    def test_local_image_is_never_given_to_visual_tool(self):
        class Visual:
            def assess_one(self,*args,**kwargs):
                raise AssertionError('must not read local input')
        self.assertEqual('missing',assess_remote(Visual(),{'title':'戒指','image_url':'C:/private/file.png'},self.root)['status'])

    def test_human_visual_review_loaded_from_real_evidence_table(self):
        from v2.store import Store
        path=self.root/'data/full_coverage/db/coverage_cov1.db'
        path.parent.mkdir(parents=True)
        store=Store(str(path))
        ts=datetime.now(timezone.utc).isoformat()
        store.insert_evidence('x',[{'evidence_id':'human','product_key':'yiwugo:1','field':'visual_review','captured_at':ts,'kind':'USER_PROVIDED','source_id':'owner','value':{'score':3,'operator':'店主','reason':'拒绝','image_version':'v1'}}])
        loaded=evidence_for(self.settings,'cov1')['yiwugo:1']
        loaded.append({'field':'availability','value':{'state':'AVAILABLE'},'captured_at':ts})
        self.assertEqual('REJECTED',review_product(self.product,loaded,'戒指')['selection_status'])

    def test_deferred_history_is_not_successful_empty_result(self):
        (self.work/'戒指.json').write_text(json.dumps({'status':'DEFERRED','reason':'预算不足','products':[]}),encoding='utf-8')
        repo=Repository(self.settings.db)
        task=repo.create({'name':'复核','mode':'history','categories':['戒指'],'history_tags':['cov1']},'deferred')
        repo.claim()
        self.assertEqual('FAILED',run_selection(self.settings,task,repo))
