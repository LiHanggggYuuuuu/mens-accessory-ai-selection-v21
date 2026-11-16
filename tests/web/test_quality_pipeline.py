import json
from unittest.mock import patch
import unittest
import tests.web.test_selection as base
from backend.services.online_quality import run
from backend.repository import Repository

class QualityPipelineTests(unittest.TestCase):
    setUp=base.SelectionTests.setUp
    def test_insufficient_category_request_share_is_not_success(self):
        (self.root/'data/category_pool.json').write_text(json.dumps({'confirmed':{'配饰':['戒指','毛线帽']}}),encoding='utf-8')
        repo=Repository(self.settings.db)
        p={'name':'small','mode':'online','categories':['戒指','毛线帽'],'request_limit':8,'model_limit':0,'repeats':1,'per_category':3}
        task=repo.create(p,'small-budget');repo.claim()
        class Session:
            def get(self,*args,**kwargs):return type('Response',(),{'status_code':200})()
            def close(self):pass
        def bootstrap(session,sub):
            session.get('test')
            return 'csrf'
        with patch('backend.services.online_quality.yiwugo.new_session',return_value=Session()),patch('backend.services.online_quality.yiwugo.bootstrap',side_effect=bootstrap),patch('backend.services.online_quality.yiwugo.search',side_effect=AssertionError('must not fetch without share')):
            self.assertEqual('FAILED',run(self.settings,task,repo))
        self.assertTrue(any('未执行搜索' in e['message'] for e in repo.events(task['id'])))
    def test_real_pipeline_scores_round_robin_without_network_or_paid_calls(self):
        (self.root/'data/category_pool.json').write_text(json.dumps({'confirmed':{'配饰':['戒指','毛线帽']}}),encoding='utf-8')
        repo=Repository(self.settings.db)
        p={'name':'test','mode':'online','categories':['戒指','毛线帽'],'request_limit':40,'model_limit':8,'repeats':3,
           'per_category':2,'search_queries':1,'search_pages':1,'candidate_pool':60}
        task=repo.create(p,'quality-test');repo.claim();order=[]
        class Session:
            cookies={}
            def get(self,*args,**kwargs):return type('Response',(),{'status_code':200})()
            def close(self):pass
        def search(session,query,**kwargs):
            session.get('test')
            cat='戒指' if '戒指' in query else '毛线帽'
            return {'items':[{'product_id':cat+str(i),'title':'男士工装'+cat+str(i),'image_url':'https://images.example.com/'+cat+str(i)} for i in range(2)]}
        def detail(session,pid,**kwargs):
            session.get('test')
            return {'availability':{'state':'AVAILABLE'},'detail_observed_at':'2026-01-01T00:00:00Z','price_low':10}
        class Visual:
            def assess_one(self,product,**kwargs):
                order.append('戒指' if '戒指' in product['product_name'] else '毛线帽')
                assert '尺寸参数完整度单独记录，不加审美分' in kwargs['question']
                return {'status':'ok','visual_score':17,'style_match':7,'reason':'轮廓协调'}
        with patch('backend.services.online_quality.yiwugo.new_session',return_value=Session()),patch('backend.services.online_quality.yiwugo.bootstrap',return_value='csrf'),patch('backend.services.online_quality.yiwugo.search',side_effect=search),patch('backend.services.online_quality.yiwugo.detail',side_effect=detail),patch('backend.services.online_quality.load_visual',return_value=Visual()),patch('backend.services.online_quality.time.sleep'):
            self.assertEqual('SUCCEEDED',run(self.settings,task,repo))
        self.assertEqual(['戒指','毛线帽'],order[:2])
        self.assertEqual(4,len(order))
        rows=repo.results(task['id'])
        self.assertTrue(all(r['rubric_version']=='quality-v2' for r in rows))
        self.assertTrue(all(r['assessment_stage']=='initial' for r in rows))
