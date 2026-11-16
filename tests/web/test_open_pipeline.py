import json
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
import tests.web.test_selection as base
from backend.repository import Repository
from backend.services.online_quality import run
from backend.quality import recommendation

class OpenPipelineTests(unittest.TestCase):
    setUp=base.SelectionTests.setUp
    def run_pipeline(self,ratio,categories=None,model_limit=4,visual_result=None):
        repo=Repository(self.settings.db)
        params={'name':'open','mode':'online','categories':categories or ['戒指'],'request_limit':20,'model_limit':model_limit,
                'per_category':2,'repeats':1,'search_queries':1,'search_pages':1,'candidate_pool':20,'exploration_ratio':ratio}
        task=repo.create(params,'open-'+str(ratio));repo.claim();calls=[]
        class Session:
            def get(self,*args,**kwargs):
                calls.append(args[0]);return type('Response',(),{'status_code':200})()
            def close(self):pass
        def boot(session,*args):
            session.get('bootstrap');return 'csrf'
        def search(session,query,**kw):
            session.get(query)
            if '戒指' in query:
                items=[{'product_id':'1','title':'男士素圈开口戒指'}]
            elif '帽' in query:
                items=[{'product_id':'4','title':'男士短款针织帽'}]
            else:
                items=[{'product_id':'2','title':'男士磁吸穿搭装饰配件'},{'product_id':'3','title':'男士运动护腕'}]
            return {'items':[{**x,'image_url':'https://example.com/a'+x['product_id']+'.jpg'} for x in items]}
        def detail(session,pid,**kw):
            session.get('detail')
            return {'availability':{'state':'AVAILABLE'},'detail_observed_at':datetime.now(timezone.utc).isoformat()}
        class Visual:
            def assess_one(self,*args,**kw):
                return visual_result or {'status':'ok','visual_score':17,'style_match':7,'reason':'可见轮廓协调','accessory_scope':'yes','suggested_category':'装饰配件','model_invoked':True}
        with patch('backend.services.online_quality.yiwugo.new_session',return_value=Session()),patch('backend.services.online_quality.yiwugo.bootstrap',side_effect=boot),patch('backend.services.online_quality.yiwugo.search',side_effect=search),patch('backend.services.online_quality.yiwugo.detail',side_effect=detail),patch('backend.services.online_quality.load_visual',return_value=Visual()),patch('backend.services.online_quality.time.sleep'):
            run(self.settings,task,repo)
        return repo.results(task['id']),calls

    def test_exploration_keeps_unknown_scores_it_and_respects_budget(self):
        rows,calls=self.run_pipeline(30)
        self.assertLessEqual(len(calls),20)
        self.assertEqual({'yiwugo:1','yiwugo:2'},{r['product_key'] for r in rows})
        unknown=next(r for r in rows if r['product_key']=='yiwugo:2')
        self.assertEqual('未归类',unknown['category'])
        self.assertEqual('NEEDS_REVIEW',unknown['selection_status'])
        self.assertEqual('DISCOVERY',recommendation(unknown))

    def test_exploration_can_be_disabled(self):
        rows,calls=self.run_pipeline(0)
        self.assertEqual(['yiwugo:1'],[r['product_key'] for r in rows])

    def add_reference_samples(self):
        repo=Repository(self.settings.db)
        for major,category,key in [('指饰','戒指','ring-ref'),('帽类','针织帽','hat-ref')]:
            repo.save_reference({'major':major,'category':category,'product_key':key,'title':'样例'+category,
                                 'url':'https://example.com/'+key,'sentiment':'like','reason':'轮廓比例',
                                 'role':'calibration','active':True})
        return repo

    def test_only_transmitted_calibration_is_marked_used(self):
        repo=self.add_reference_samples()
        self.run_pipeline(0,['戒指','针织帽'],model_limit=2)
        self.assertEqual({'ring-ref'},repo.calibrated_keys())

    def test_image_failure_does_not_mark_calibration_used(self):
        repo=self.add_reference_samples()
        self.run_pipeline(0,model_limit=2,visual_result={'status':'missing','reason':'图片下载失败','model_invoked':False})
        self.assertEqual(set(),repo.calibrated_keys())
