import json
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from backend.app import create_app
from backend.settings import Settings
from backend.repository import Repository


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        work = self.root/'data/full_coverage/work/cov1'
        work.mkdir(parents=True)
        (work/'戒指.json').write_text('{"products":[]}',encoding='utf-8')
        (self.root/'data/category_pool.json').write_text(json.dumps({'confirmed':{'手饰':['戒指']}}),encoding='utf-8')
        self.settings = Settings(self.root,self.root/'web')
        self.client = TestClient(create_app(self.settings),base_url='http://127.0.0.1:8787')
        self.addCleanup(self.client.close)
        self.payload = {'name':'复核','categories':['戒指'],'history_tags':['cov1'],'request_key':'request-123'}

    def test_create_poll_duplicate_invalid(self):
        a = self.client.post('/api/tasks',json=self.payload)
        self.assertEqual(202,a.status_code)
        b = self.client.post('/api/tasks',json=self.payload)
        self.assertEqual(a.json()['id'],b.json()['id'])
        self.assertEqual('QUEUED',self.client.get('/api/tasks/'+a.json()['id']).json()['status'])
        self.assertEqual(422,self.client.post('/api/tasks',json={**self.payload,'categories':['../bad']}).status_code)
        self.assertEqual(404,self.client.get('/api/tasks/missing').status_code)

    def test_cross_origin_write_rejected(self):
        self.assertEqual(403,self.client.post('/api/tasks',json=self.payload,headers={'Origin':'https://evil.test'}).status_code)
        self.assertEqual(415,self.client.post('/api/tasks',content='x',headers={'Content-Type':'text/plain'}).status_code)

    def test_results_filters_export_and_bad_url(self):
        task = self.client.post('/api/tasks',json=self.payload).json()
        repo = Repository(self.settings.db)
        repo.save_results(task['id'],[{'product_key':'yiwugo:1','title':'=HYPERLINK("evil")','category':'戒指',
                                      'selection_status':'NEEDS_REVIEW','product_url':'javascript:alert(1)','purchase_ready':False}])
        result = self.client.get(f'/api/tasks/{task["id"]}/results').json()
        self.assertEqual(1,result['total'])
        self.assertIsNone(result['items'][0]['product_url'])
        self.assertEqual(0,self.client.get(f'/api/tasks/{task["id"]}/results?status=SELECTED').json()['total'])
        export = self.client.get(f'/api/tasks/{task["id"]}/export?format=csv')
        self.assertIn("'=HYPERLINK",export.text)
        self.assertEqual(404,self.client.get(f'/api/tasks/{task["id"]}/images/secret.txt').status_code)

    def test_retry_running_forbidden_and_failed_linked(self):
        task = self.client.post('/api/tasks',json=self.payload).json()
        body = {'request_key':'retry-123'}
        self.assertEqual(409,self.client.post(f'/api/tasks/{task["id"]}/retry',json=body).status_code)
        repo = Repository(self.settings.db)
        repo.finish(task['id'],'FAILED','offline')
        retry = self.client.post(f'/api/tasks/{task["id"]}/retry',json=body)
        self.assertEqual(202,retry.status_code)
        self.assertEqual(task['id'],retry.json()['parent_id'])
