import json
import re
import unittest
from scripts.build_artwork import catalog, embed, safe_url

class ArtworkTests(unittest.TestCase):
    def test_only_explicit_episode_art_and_exact_guid(self):
        feed=b'''<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><itunes:image href="https://publisher.example/show.png"/><item><guid>unique-one</guid><title>Jane Doe</title><itunes:image href="https://publisher.example/photo.png"/><link>https://publisher.example/one</link></item><item><guid>unique-two</guid><title>Jane Doe</title><description>Picture of a person</description></item></channel></rss>'''
        data=catalog(feed)
        self.assertEqual(data['total'],2)
        self.assertEqual(list(data['episodes']),['unique-one'])
        self.assertEqual(data['episodes']['unique-one']['kind'],'Episode artwork')
        self.assertNotIn('Jane',json.dumps(data))
    def test_unsafe_urls_are_rejected(self):
        for value in ['javascript:alert(1)','data:image/png,foo','file:///secret','http://host/image','https://user:pass@host/image','//host/image',None]:
            self.assertIsNone(safe_url(value))
        self.assertEqual(safe_url('https://publisher.example/a.png'),'https://publisher.example/a.png')
    def test_feed_cannot_inject_markup(self):
        data={'episodes':{'</script><script>alert(1)</script>':{'credit':'<img onerror=alert(1)>'}}}
        page=embed('<script src="/app.js"></script>',data)
        raw=re.search(r'id="artwork-data">(.*?)</script>',page).group(1)
        self.assertNotIn('<',raw)
        self.assertEqual(json.loads(raw),data)
        self.assertEqual(embed(page,data),page)
    def test_missing_images_stay_missing(self):
        self.assertEqual(catalog(b'<rss><channel><item><guid>a</guid></item></channel></rss>')['episodes'],{})

if __name__=='__main__': unittest.main()
