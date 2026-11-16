import unittest
from backend.quality import queries_for, diversify, budget_order, quality_score, recommendation

class QualityTests(unittest.TestCase):
    def test_category_queries_include_style_and_baseline(self):
        q=queries_for('毛线帽',4)
        self.assertEqual(4,len(q))
        self.assertTrue(any('短款' in x for x in q))
        self.assertTrue(any('毛线帽' in x for x in q))

    def test_dedup_prefers_diverse_styles(self):
        rows=[{'product_id':'1','title':'男士复古毛线帽 黑色','image_url':'https://x/a'},
              {'product_id':'1','title':'重复'},
              {'product_id':'2','title':'工装短款冷帽','image_url':'https://x/b'}]
        self.assertEqual(2,len(diversify(rows,10)))
        short=[{'product_id':str(i),'title':'新款'+str(i),'image_url':f'https://x/{i}'} for i in range(3)]
        self.assertEqual(3,len(diversify(short,10)))

    def test_initial_budget_order_rotates_categories(self):
        rows=budget_order({'帽':['h1','h2'],'戒':['r1','r2']})
        self.assertEqual([('帽','h1'),('戒','r1'),('帽','h2'),('戒','r2')],rows)

    def test_size_information_never_adds_aesthetic_points(self):
        a={'style_match':6,'design_score':5,'texture_score':4,'has_size_param':False}
        b={**a,'has_size_param':True}
        self.assertEqual(quality_score(a),quality_score(b))
        with self.assertRaises(ValueError): quality_score({'design_score':8,'texture_score':8})

    def test_recommendation_requires_complete_evidence_and_style(self):
        self.assertEqual('REVIEW',recommendation({'selection_status':'SELECTED','visual_status':'ok','style_match':3,'rubric_version':'quality-v2'}))
        self.assertEqual('PRIORITY',recommendation({'selection_status':'SELECTED','visual_status':'ok','style_match':7,'rubric_version':'quality-v2'}))
