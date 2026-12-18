import unittest
from unittest.mock import patch
from scripts.build_references import candidates, article_url, attributed_image, resolve

class ReferenceTests(unittest.TestCase):
    def test_exact_links_no_name_guessing(self):
        feed=b'''<rss><channel><item><guid>a</guid><description>&lt;a href="http://en.wikipedia.org/wiki/Atari_800#History"&gt;untrusted label&lt;/a&gt;&lt;a href="https://en.wikipedia.org/wiki/Atari_800"&gt;same&lt;/a&gt;</description></item><item><guid>b</guid><title>Atari 800</title></item></channel></rss>'''
        self.assertEqual(candidates(feed),{'a':['https://en.wikipedia.org/wiki/Atari_800']})
    def test_reject_non_articles_and_impostors(self):
        for url in ['https://en.wikipedia.org.evil.test/wiki/Atari','https://user@en.wikipedia.org/wiki/Atari','https://en.wikipedia.org/wiki/File:Example','javascript:alert(1)','https://en.wikipedia.org/w/index.php?title=Atari']:
            self.assertIsNone(article_url(url))
    def metadata(self):
        return {'imageinfo':[{'thumburl':'https://upload.wikimedia.org/a.jpg','descriptionurl':'https://commons.wikimedia.org/wiki/File:A.jpg','extmetadata':{'Artist':{'value':'<a href="bad">Photographer</a>'},'LicenseShortName':{'value':'CC BY-SA 4.0'},'LicenseUrl':{'value':'https://creativecommons.org/licenses/by-sa/4.0/'}}}]}
    def test_complete_attribution_is_plain_text(self):
        result=attributed_image({'title':'Atari'},self.metadata())
        self.assertEqual(result['artist'],'Photographer');self.assertIn('commons.wikimedia.org',result['source'])
    def test_missing_or_ambiguous_attribution_rejected(self):
        for field in ('Artist','LicenseShortName','LicenseUrl'):
            data=self.metadata();del data['imageinfo'][0]['extmetadata'][field]
            with self.assertRaises(ValueError):attributed_image({'title':'Atari'},data)
        data=self.metadata();data['imageinfo'][0]['extmetadata']['LicenseUrl']['value']='https://example.com/license'
        with self.assertRaises(ValueError):attributed_image({'title':'Atari'},data)
        with self.assertRaises(ValueError):attributed_image({'title':'Atari','pageprops':{'disambiguation':''}},self.metadata())
    def test_no_image_no_guessing(self):
        with patch('scripts.build_references.api',return_value={'query':{'pages':[{'title':'Atari'}]}}) as api:
            with self.assertRaises(ValueError):resolve('https://en.wikipedia.org/wiki/Atari')
            self.assertEqual(api.call_count,1)
    def test_resolve_uses_exact_article_then_exact_file(self):
        with patch('scripts.build_references.api',side_effect=[{'query':{'pages':[{'title':'Atari','pageimage':'A.jpg'}]}},{'query':{'pages':[self.metadata()]}}]) as api:
            result=resolve('https://en.wikipedia.org/wiki/Atari')
            self.assertEqual(api.call_args_list[0].kwargs['titles'],'Atari')
            self.assertEqual(api.call_args_list[1].kwargs['titles'],'File:A.jpg')
            self.assertEqual(result['title'],'Atari')

class RateLimitTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from scripts.build_references import ROOT
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'tests')
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.cache_path=self.folder/'references.json'
        self.cooldown_path=self.folder/'cooldown.json'

    def test_retry_after_seconds_date_and_fallback(self):
        from scripts.build_references import retry_deadline
        self.assertEqual(retry_deadline('120',1000),1120)
        self.assertEqual(retry_deadline('Thu, 01 Jan 1970 00:20:00 GMT',1000),1200)
        self.assertEqual(retry_deadline('Thu, 01 Jan 1970 00:10:00 GMT',1000),1000)
        for value in (None,'','invalid','-5'):
            self.assertEqual(retry_deadline(value,1000),4600)

    def test_api_propagates_429_and_header_without_retry(self):
        from urllib.error import HTTPError
        from scripts.build_references import api, RateLimited
        error=HTTPError('https://example.invalid',429,'Too Many Requests',{'Retry-After':'120'},None)
        with patch('scripts.build_references.urllib.request.build_opener') as opener:
            opener.return_value.open.side_effect=error
            with self.assertRaises(RateLimited) as caught: api('en.wikipedia.org',titles='Fixture')
            self.assertEqual(caught.exception.retry_after,'120')
            self.assertEqual(opener.return_value.open.call_count,1)

    def test_stop_at_first_429_preserve_success_and_future_entries(self):
        import json
        from scripts.build_references import populate, RateLimited
        cache={'a':{'status':'ready','artist':'Saved artist'},'c':{'status':'unavailable','reason':'old error'}}
        links={'episode':['a','b','c','d']}
        with patch('scripts.build_references.resolve',side_effect=RateLimited('120')) as resolve, patch('scripts.build_references.time.time',return_value=1000), patch('scripts.build_references.time.sleep') as sleep:
            count, stopped=populate(links,cache,self.cache_path,self.cooldown_path,True)
            self.assertEqual(count,1);self.assertIn('stopped immediately',stopped)
            resolve.assert_called_once_with('b');sleep.assert_not_called()
        saved=json.loads(self.cache_path.read_text())
        self.assertEqual(saved['a'],{'status':'ready','artist':'Saved artist'})
        self.assertEqual(saved['c']['reason'],'old error');self.assertNotIn('d',saved)
        self.assertEqual(json.loads(self.cooldown_path.read_text())['retry_at'],1120)
        # A new invocation cannot bypass the persisted gate, even with retry-errors.
        with patch('scripts.build_references.resolve') as resolve, patch('scripts.build_references.time.time',return_value=1100):
            count, stopped=populate(links,saved,self.cache_path,self.cooldown_path,True)
            self.assertEqual(count,0);resolve.assert_not_called()
        with patch('scripts.build_references.resolve',return_value={'artist':'New artist'}) as resolve, patch('scripts.build_references.time.time',return_value=1120), patch('scripts.build_references.time.sleep'):
            count, stopped=populate(links,saved,self.cache_path,self.cooldown_path,True,limit=1)
            self.assertEqual(count,1);self.assertIsNone(stopped);resolve.assert_called_once_with('b')
            self.assertEqual(saved['a'],cache['a'])

    def test_commons_rate_limit_stops_before_next_article(self):
        from scripts.build_references import populate, RateLimited
        responses=[{'query':{'pages':[{'title':'A','pageimage':'A.jpg'}]}},RateLimited(None)]
        with patch('scripts.build_references.api',side_effect=responses) as api, patch('scripts.build_references.time.time',return_value=1000):
            count, stopped=populate({'e':['https://en.wikipedia.org/wiki/A','https://en.wikipedia.org/wiki/B']},{},self.cache_path,self.cooldown_path)
            self.assertEqual(count,1);self.assertIsNotNone(stopped)
            self.assertEqual(api.call_count,2)
            self.assertEqual(api.call_args_list[1].args[0],'commons.wikimedia.org')

    def test_success_before_limit_is_durable(self):
        import json
        from scripts.build_references import populate, RateLimited
        with patch('scripts.build_references.resolve',side_effect=[{'artist':'New success'},RateLimited('60')]), patch('scripts.build_references.time.sleep'):
            count, stopped=populate({'e':['a','b','c']},{},self.cache_path,self.cooldown_path)
        self.assertEqual(count,2)
        self.assertEqual(json.loads(self.cache_path.read_text())['a'],{'status':'ready','artist':'New success'})
