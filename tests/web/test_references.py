import unittest
import tests.web.test_api as base
from backend.repository import Repository

class ReferenceTests(unittest.TestCase):
    setUp=base.ApiTests.setUp
    def sample(self,**changes):
        return {'major':'帽类','category':'针织帽','title':'短款针织帽','url':'https://www.yiwugo.com/product/detail/123.html','sentiment':'like','reason':'喜欢短帽型和低调标识','role':'calibration',**changes}

    def test_create_edit_disable_and_calibration_scope(self):
        response=self.client.post('/api/references',json=self.sample())
        self.assertEqual(201,response.status_code,response.text)
        item=response.json()
        self.assertEqual('未读取页面',item['content_status'])
        r=Repository(self.settings.db)
        self.assertEqual('yiwugo:123',r.reference_examples('针织帽')[0]['product_key'])
        self.assertEqual([],r.reference_examples('戒指'))
        edited=self.client.put('/api/references/'+item['id'],json=self.sample(reason='修订原因',role='validation'))
        self.assertEqual(200,edited.status_code)
        self.assertEqual([],r.reference_examples('针织帽'))
        disabled=self.client.put('/api/references/'+item['id'],json=self.sample(active=False))
        self.assertFalse(disabled.json()['active'])
        self.assertEqual([],r.reference_examples('针织帽'))

    def test_invalid_urls_scope_and_duplicates(self):
        for url in ['javascript:alert(1)','file:///private','https://name:password@example.com/x']:
            self.assertEqual(422,self.client.post('/api/references',json=self.sample(url=url)).status_code)
        self.assertEqual(422,self.client.post('/api/references',json=self.sample(category='戒指')).status_code)
        self.assertEqual(201,self.client.post('/api/references',json=self.sample()).status_code)
        self.assertEqual(409,self.client.post('/api/references',json=self.sample()).status_code)

    def test_used_reference_identity_is_preserved_after_edit(self):
        item=self.client.post('/api/references',json=self.sample()).json()
        r=Repository(self.settings.db)
        r.record_calibration('test',{'针织帽':r.reference_examples('针织帽')})
        self.client.put('/api/references/'+item['id'],json=self.sample(role='validation'))
        self.assertIn('yiwugo:123',r.calibrated_keys())

    def test_tracking_parameters_do_not_create_new_identity(self):
        from backend.references import reference_key
        self.assertEqual(reference_key('https://item.jd.com/100.html'),reference_key('https://item.jd.com/100.html?utm_source=share'))
        self.assertEqual(reference_key('https://example.com/product?id=123'),reference_key('https://example.com/product?utm_source=share&id=123'))
        self.assertEqual(reference_key('https://example.com/product?id=123&sku=4'),reference_key('https://example.com:443/product?sku=4&id=123'))
        self.assertNotEqual(reference_key('https://example.com/product?id=123'),reference_key('https://example.com/product?id=124'))
