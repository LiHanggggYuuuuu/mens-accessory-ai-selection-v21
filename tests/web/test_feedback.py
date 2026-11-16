import json
import unittest
import tests.web.test_api as base

class FeedbackTests(unittest.TestCase):
    setUp=base.ApiTests.setUp
    def test_feedback_and_blind_evaluation_stay_separate(self):
        t=self.client.post('/api/tasks',json=self.payload).json()
        from backend.repository import Repository
        r=Repository(self.settings.db)
        r.save_results(t['id'],[{'product_key':'yiwugo:1','title':'帽','category':'戒指','selection_status':'NEEDS_REVIEW','visual_score':15}])
        url=f'/api/tasks/{t["id"]}/feedback'
        body={'product_key':'yiwugo:1','sentiment':'like','reason':'轮廓喜欢','role':'validation'}
        self.assertEqual(200,self.client.post(url,json=body).status_code)
        self.assertEqual([],r.examples('戒指'))
        report=self.client.get(f'/api/tasks/{t["id"]}/evaluation').json()
        self.assertEqual(1,report['categories'][0]['liked'])
        self.assertEqual(0,report['categories'][0]['unreviewed'])
        self.client.post(url,json={**body,'role':'calibration'})
        self.assertEqual(1,len(r.examples('戒指')))
        self.assertEqual(1,self.client.get(f'/api/tasks/{t["id"]}/evaluation').json()['categories'][0]['unreviewed'])
        r.record_calibration(t['id'],{'戒指':r.examples('戒指')})
        self.client.post(url,json=body)
        report=self.client.get(f'/api/tasks/{t["id"]}/evaluation').json()
        self.assertEqual(0,report['categories'][0]['reviewed'])
