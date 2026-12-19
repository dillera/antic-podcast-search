import io
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import app
import image_cache

# Minimal valid >64-byte PNG payload (magic header + padding)
FAKE_PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 120

SAMPLE_FEED = b'''<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
<itunes:image href="https://publisher.example/antic-show.png"/>
<item>
  <guid>ep-fujinet-1</guid>
  <title>ANTIC Episode 132 - AI Non Grata, Part 2</title>
  <description>Lots of Atari news including links to https://fujinet.online/ and FujiNet Go Desktop for Mac and Windows.</description>
  <enclosure url="https://publisher.example/132.mp3"/>
  <itunes:duration>01:55:00</itunes:duration>
</item>
<item>
  <guid>ep-fujinet-2</guid>
  <title>ANTIC Episode 93 - All FujiNet, All The Time</title>
  <description>A deep dive on the FujiNet SIO network adapter for Atari 8-bit computers.</description>
  <enclosure url="https://publisher.example/93.mp3"/>
  <itunes:image href="https://publisher.example/ep93.png"/>
  <itunes:duration>01:10:00</itunes:duration>
</item>
<item>
  <guid>ep-interview-1</guid>
  <title>ANTIC Interview 470 - Wendy Gorski, Newsbytes News Network</title>
  <description>Interview about Newsbytes and Atari 800 coverage. Also mentions FujiNet briefly at the end.</description>
  <enclosure url="https://publisher.example/470.mp3"/>
  <itunes:duration>45:00</itunes:duration>
</item>
</channel></rss>'''


class GraphAndImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=app.ROOT / 'data')
        self.path = Path(self.tmp.name)
        self.patch = patch.multiple(app, DATA=self.path, DB=self.path / 'test.sqlite3')
        self.patch.start()
        app._FEED_INDEX_CACHE.update(path=None, mtime=None, data=None)
        app._REF_JSON_CACHE.update(path=None, mtime=None, data=None)
        image_cache._WIKI_COOLDOWN_UNTIL = 0.0
        (self.path / 'feed.xml').write_bytes(SAMPLE_FEED)
        app.ingest(SAMPLE_FEED)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _dispatch(self, method, path, body=None, headers=None):
        raw_body = json.dumps(body).encode() if body is not None else b''
        hdrs = Message()
        hdrs['Host'] = '127.0.0.1:8765'
        if body is not None:
            hdrs['Content-Length'] = str(len(raw_body))
            hdrs['Origin'] = 'http://127.0.0.1:8765'
            hdrs['X-ANTIC-Local'] = '1'
        for k, v in (headers or {}).items():
            hdrs[k] = v
        h = app.Handler.__new__(app.Handler)
        h.path = path
        h.headers = hdrs
        h.rfile = io.BytesIO(raw_body)
        h.wfile = io.BytesIO()
        h._status = None
        h._resp_headers = {}
        h.send_response = lambda code, msg=None: setattr(h, '_status', code)
        h.send_header = lambda k, v: h._resp_headers.__setitem__(k, v)
        h.end_headers = lambda: None
        getattr(h, 'do_' + method)()
        return h._status, h._resp_headers, h.wfile.getvalue()

    def test_extract_blurb_centers_around_late_match(self):
        long_text = (
            'Introductory notes about Atari magazines, disk drives, BBS systems, and user groups from the 1980s. '
            'Then much later in the show notes we talk about FujiNet Go Desktop connecting to TNFS servers.'
        )
        blurb = app.extract_blurb(long_text, ['FujiNet'], max_len=80)
        self.assertIn('FujiNet', blurb)
        self.assertTrue(blurb.startswith('…'))
        self.assertLessEqual(len(blurb), 95)

    def test_classify_episode_identifies_people_hardware_and_games(self):
        self.assertEqual(
            app.classify_episode('ANTIC Interview 470 - Wendy Gorski, Newsbytes News Network')[:2],
            ('person', 'Wendy Gorski'),
        )
        self.assertEqual(
            app.classify_episode('ANTIC Episode 93 - All FujiNet, All The Time')[:2],
            ('hardware', 'FujiNet'),
        )
        self.assertEqual(
            app.classify_episode('ANTIC Episode 44 - Star Raiders Memories')[:2],
            ('game', 'Star Raiders'),
        )

    def test_graph_search_groups_multi_mentions_and_builds_edges(self):
        with app.connect() as c:
            for seg_id, start, text in [
                (1, 270.0, 'I connected my Atari 800XL to FujiNet over WiFi.'),
                (2, 1420.0, 'New release of FujiNet Go Desktop for Mac and Linux.'),
                (3, 2890.0, 'Multiplayer MULE over FujiNet works great!'),
            ]:
                c.execute(
                    'INSERT INTO segments(id, episode_id, model, chunk, start, end, text) VALUES(?, 1, "m", 0, ?, ?, ?)',
                    (seg_id, start, start + 30.0, text),
                )
                c.execute('INSERT INTO segment_fts(rowid, text) VALUES(?, ?)', (seg_id, text))
            c.execute('INSERT INTO transcripts VALUES(1, "m", 1)')

        g = app.graph_search('FujiNet')
        self.assertEqual(g['hub']['label'], 'FujiNet')
        self.assertEqual(g['hub']['entity_type'], 'hardware')
        self.assertEqual(g['stats']['episodes'], 3)
        self.assertEqual(g['stats']['spoken_mentions'], 3)

        ep_nodes = [n for n in g['nodes'] if n['type'] == 'episode']
        mention_nodes = [n for n in g['nodes'] if n['type'] == 'mention']
        self.assertEqual(len(ep_nodes), 3)
        # Episode 1 has 3 spoken mentions -> 3 clickable satellite mention nodes
        self.assertEqual(len(mention_nodes), 3)
        self.assertEqual([m['start'] for m in mention_nodes], [270.0, 1420.0, 2890.0])
        for m in mention_nodes:
            self.assertIn('FujiNet', m['blurb'])
            self.assertEqual(m['parent_id'], 'ep-1')

        # Edges connect hub -> episodes and ep-1 -> each satellite mention
        edge_pairs = {(e['source'], e['target']) for e in g['edges']}
        self.assertIn(('hub', 'ep-1'), edge_pairs)
        self.assertIn(('hub', 'ep-2'), edge_pairs)
        self.assertIn(('hub', 'ep-3'), edge_pairs)
        self.assertIn(('ep-1', 'hit-1'), edge_pairs)
        self.assertIn(('ep-1', 'hit-2'), edge_pairs)
        self.assertIn(('ep-1', 'hit-3'), edge_pairs)

        # Empty query returns Explore constellation with topic bubbles
        explore = app.graph_search('')
        self.assertEqual(explore['hub']['label'], 'ANTIC Archive')
        topic_labels = [n['label'] for n in explore['nodes'] if n['type'] == 'topic']
        self.assertIn('FujiNet', topic_labels)

    def test_image_cache_safety_and_disk_caching(self):
        # Unsafe URLs blocked
        for bad in [
            'file:///etc/passwd',
            'http://127.0.0.1:8765/secret',
            'http://localhost/foo.png',
            'https://192.168.1.5/img.jpg',
            'https://169.254.169.254/latest/meta-data/',
            'javascript:alert(1)',
        ]:
            self.assertFalse(image_cache.is_safe_public_url(bad), bad)
        self.assertTrue(image_cache.is_safe_public_url('https://publisher.example/ep93.png'))

        # Magic-byte sniffing rejects HTML/SVG/garbage
        self.assertEqual(image_cache.sniff_image_format(b'<html>not an image</html>' * 10), (None, None))
        self.assertEqual(image_cache.sniff_image_format(b'<svg><script>alert(1)</script></svg>' * 4), (None, None))
        self.assertEqual(image_cache.sniff_image_format(FAKE_PNG), ('image/png', '.png'))

        # Episode 2 has explicit RSS artwork -> resolve downloads once and caches on disk
        calls = []

        def fake_open(url, accept='*/*', max_bytes=0, timeout=10):
            calls.append(url)
            if url == 'https://publisher.example/ep93.png':
                return FAKE_PNG, 'image/png', url
            if url == 'https://fujinet.online/':
                html_doc = b'<html><head><title>FujiNet</title><meta property="og:image" content="/images/fujinet-hero.png"></head></html>'
                return html_doc, 'text/html', url
            if url == 'https://fujinet.online/images/fujinet-hero.png':
                return FAKE_PNG, 'image/png', url
            raise ValueError('unexpected url: ' + url)

        with patch.object(image_cache, '_open_url', side_effect=fake_open):
            res1 = app.resolve_node_image(episode_id=2)
            self.assertEqual(res1['status'], 'ready')
            self.assertFalse(res1['cached'])
            self.assertTrue(res1['image_url'].startswith('/api/image/'))
            self.assertEqual(len(calls), 1)

            # Second call hits disk + SQLite cache with ZERO network calls!
            res2 = app.resolve_node_image(episode_id=2)
            self.assertEqual(res2['status'], 'ready')
            self.assertTrue(res2['cached'])
            self.assertEqual(len(calls), 1)

            # Serving cached image over HTTP works and sets Cache-Control
            code, hdrs, raw = self._dispatch('GET', res1['image_url'])
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get('Content-Type'), 'image/png')
            self.assertIn('max-age', hdrs.get('Cache-Control', ''))
            self.assertEqual(raw, FAKE_PNG)

            # Resolving topic "FujiNet" mines https://fujinet.online/ from show notes and caches og:image!
            topic_res = app.resolve_node_image(kind='hardware', query='FujiNet')
            self.assertEqual(topic_res['status'], 'ready')
            self.assertIn('fujinet.online', topic_res['attribution'])
            self.assertTrue((self.path / 'images' / f'{topic_res["cache_key"]}.png').is_file())

            # Next graph_search('FujiNet') immediately returns cached image URL with resolve=False!
            g = app.graph_search('FujiNet')
            self.assertEqual(g['hub']['image']['status'], 'ready')
            self.assertFalse(g['hub']['image']['resolve'])
            self.assertEqual(g['hub']['image']['image_url'], topic_res['image_url'])

    def test_http_graph_endpoint_and_revamped_index_html(self):
        code, _, raw = self._dispatch('GET', '/api/graph?q=FujiNet&mode=all')
        self.assertEqual(code, 200)
        payload = json.loads(raw)
        self.assertEqual(payload['hub']['label'], 'FujiNet')
        self.assertGreaterEqual(len(payload['nodes']), 3)

        code, _, raw = self._dispatch('GET', '/')
        self.assertEqual(code, 200)
        page = raw.decode('utf-8')
        self.assertIn('id="graph-svg"', page)
        self.assertIn('id="node-inspector"', page)
        self.assertIn('id="artwork-data"', page)
        self.assertIn('id="reference-data"', page)
        self.assertIn('id="queue-drawer"', page)

        # HEAD health check returns 200 with empty body
        code, _, raw = self._dispatch('HEAD', '/')
        self.assertEqual(code, 200)
        self.assertEqual(raw, b'')

        # Public read-only mode blocks mutating POSTs while keeping graph/status alive
        with patch.object(app, 'READ_ONLY', True):
            code, _, raw = self._dispatch('GET', '/api/status')
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(raw)['read_only'])

            code, _, raw = self._dispatch('POST', '/api/batch/reset', {})
            self.assertEqual(code, 403)
            self.assertIn('read-only', json.loads(raw)['error'].lower())

    def test_unique_clip_urls_og_preview_and_cookie_favorites_hydration(self):
        with app.connect() as c:
            for seg_id, start, text in [
                (101, 240.0, 'First context line before the clip.'),
                (102, 270.0, 'FujiNet turns any Atari 800XL into a WiFi workstation!'),
                (103, 300.0, 'Next context line right after the clip.'),
            ]:
                c.execute(
                    'INSERT INTO segments(id, episode_id, model, chunk, start, end, text) VALUES(?, 1, "m", 0, ?, ?, ?)',
                    (seg_id, start, start + 30.0, text),
                )
                c.execute('INSERT INTO segment_fts(rowid, text) VALUES(?, ?)', (seg_id, text))
            c.execute('INSERT INTO transcripts VALUES(1, "m", 1)')

        # Graph search exposes stable seg_id on spoken nodes
        g = app.graph_search('FujiNet')
        ep1 = next(n for n in g['nodes'] if n['id'] == 'ep-1')
        self.assertEqual(ep1['seg_id'], 102)

        # Unique clip JSON API returns exact clip + surrounding context
        code, _, raw = self._dispatch('GET', '/api/clip/102')
        self.assertEqual(code, 200)
        clip = json.loads(raw)
        self.assertEqual(clip['seg_id'], 102)
        self.assertAlmostEqual(clip['start'], 270.0)
        self.assertIn('WiFi workstation', clip['text'])
        self.assertEqual([x['seg_id'] for x in clip['context_before']], [101])
        self.assertEqual([x['seg_id'] for x in clip['context_after']], [103])

        # Missing clip returns 404
        code, _, _ = self._dispatch('GET', '/api/clip/999999')
        self.assertEqual(code, 404)

        # Direct shareable URL /clip/102 serves HTML with dynamic OpenGraph metadata
        code, _, raw = self._dispatch('GET', '/clip/102')
        self.assertEqual(code, 200)
        html_doc = raw.decode('utf-8')
        self.assertIn('property="og:title"', html_doc)
        self.assertIn('4:30', html_doc)
        self.assertIn('WiFi workstation', html_doc)
        self.assertIn('id="favs-drawer"', html_doc)
        self.assertIn('id="shared-clip-banner"', html_doc)

        code, _, raw = self._dispatch('HEAD', '/clip/102')
        self.assertEqual(code, 200)
        self.assertEqual(raw, b'')

        # Read-only cookie favorites hydration works even in READ_ONLY mode and writes nothing
        with patch.object(app, 'READ_ONLY', True):
            code, _, raw = self._dispatch('GET', '/api/favorites/hydrate?clips=102,99999&episodes=2,bad')
            self.assertEqual(code, 200)
            hyd = json.loads(raw)
            self.assertIn('102', hyd['clips'])
            self.assertNotIn('99999', hyd['clips'])
            self.assertEqual(hyd['clips']['102']['fav_key'], 'c102')
            self.assertIn('2', hyd['episodes'])
            self.assertEqual(hyd['episodes']['2']['fav_key'], 'e2')


if __name__ == '__main__':
    unittest.main()
