import unittest
from backend.open_taxonomy import CATEGORIES, classify, legacy_names

class OpenTaxonomyTests(unittest.TestCase):
    def test_starting_catalog_and_aliases(self):
        self.assertEqual(11,len(CATEGORIES))
        subs=[s for items in CATEGORIES.values() for s in items]
        self.assertEqual(37,len(subs));self.assertEqual(37,len(set(subs)))
        self.assertNotIn('运动护腕',subs);self.assertNotIn('口罩链',subs)
        self.assertIn('毛线帽',legacy_names('针织帽'))

    def test_attributes_do_not_compete_with_product_types(self):
        for title,category in [('男士古巴链项链','项链'),('男士开口素圈戒指','戒指'),('男士眼镜框镜框','眼镜架'),('短款冷帽毛线针织帽','针织帽'),('佩斯利bandana方巾头巾','方巾')]:
            result=classify(title)
            self.assertEqual(category,result['category'],title)
            self.assertEqual('KNOWN',result['classification_state'])
        self.assertIn('开口',classify('男士开口素圈戒指')['attributes']['结构'])

    def test_unknown_accessory_survives_but_scope_exclusions_do_not(self):
        self.assertEqual('UNRESOLVED',classify('男士磁吸穿搭装饰配件')['classification_state'])
        for title in ['男士运动护腕','口罩链男士','方巾洗脸毛巾','宠物项链','男士香水']:
            self.assertEqual('EXCLUDED',classify(title)['classification_state'],title)

    def test_pendant_and_multi_use_cloth(self):
        self.assertEqual('项链',classify('十字架吊坠项链')['category'])
        self.assertEqual('吊坠',classify('男士十字架吊坠不含链')['category'])
        self.assertEqual('方巾',classify('佩斯利方巾可作头巾腰挂')['category'])
        self.assertEqual('成型头巾',classify('骑行海盗帽成型头巾')['category'])

    def test_garment_context_does_not_erase_accessory(self):
        self.assertEqual('袖扣',classify('男士法式衬衫袖扣')['category'])
        self.assertEqual('腰链',classify('男士牛仔裤腰链')['category'])
        self.assertEqual('UNRESOLVED',classify('男士鞋带装饰扣')['classification_state'])
        self.assertEqual('EXCLUDED',classify('男士牛仔裤')['classification_state'])
        self.assertNotEqual('EXCLUDED',classify('铆钉皮革装饰护腕')['classification_state'])
        from backend.services.selection_service import review_product
        from datetime import datetime,timezone
        ts=datetime.now(timezone.utc).isoformat()
        raw={'product_key':'yiwugo:1','title':'男士法式衬衫袖扣','image_url':'https://example.com/a.jpg','visual_status':'ok','visual_score':15,'observed_at':ts}
        result=review_product(raw,[{'field':'availability','value':{'state':'AVAILABLE'},'captured_at':ts}],'袖扣')
        self.assertEqual('SELECTED',result['selection_status'])

    def test_mask_chain_aliases_are_always_excluded(self):
        from backend.services.selection_service import review_product
        for title in ['男士口罩挂链','男士眼镜链口罩挂链两用','口罩挂绳','口罩链']:
            with self.subTest(title=title):
                self.assertEqual('EXCLUDED',classify(title)['classification_state'])
                self.assertEqual('REJECTED',review_product({'title':title,'visual_status':'ok','visual_score':18},[],'眼镜链')['selection_status'])
