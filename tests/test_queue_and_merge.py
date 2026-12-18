import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from scripts import merge_pilot


FEED = b'''<rss><channel>
<item><guid>g1</guid><title>ANTIC Interview 1</title><description>Atari 800 hardware</description><enclosure url="https://example.invalid/1.mp3"/><itunes:duration xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">01:00</itunes:duration></item>
<item><guid>g2</guid><title>ANTIC Interview 2</title><description>POKEY sound chip</description><enclosure url="https://example.invalid/2.mp3"/><itunes:duration xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">01:00</itunes:duration></item>
<item><guid>g3</guid><title>ANTIC Interview 3</title><description>Star Raiders</description><enclosure url="https://example.invalid/3.mp3"/><itunes:duration xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">01:00</itunes:duration></item>
</channel></rss>'''


class WhisperCppAndQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=app.ROOT / 'data')
        self.path = Path(self.tmp.name)
        self.patch = patch.multiple(app, DATA=self.path, DB=self.path / 'test.sqlite3')
        self.patch.start()
        app.STATUS.update(running=False, message='Ready', error=None, progress=None)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_whisper_cpp_bin_parsing_and_tail_timestamp_clamping(self):
        app.ingest(FEED)
        models_dir = self.path / 'models'
        models_dir.mkdir()
        bin_model = models_dir / 'ggml-turbo.bin'
        pt_model = models_dir / 'base.en.pt'
        bin_model.write_bytes(b'ggml model')
        pt_model.write_bytes(b'pt model')

        discovered = app.models()
        self.assertIn(str(bin_model), discovered)
        self.assertLess(discovered.index(str(bin_model)), discovered.index(str(pt_model)))
        self.assertEqual(app.model_backend(str(bin_model)), 'whisper-cli')
        self.assertEqual(app.model_backend(str(pt_model)), 'whisper')

        (self.path / 'audio').mkdir()
        (self.path / 'audio' / '1.audio').write_bytes(b'fake audio')

        def fake_run(args, **kwargs):
            if args[0] == 'ffprobe':
                # Reproduces Episode 1's 100.892s tail chunk where Whisper emits end=102.44s
                return type('R', (), {'stdout': '100.892'})()
            if args[0] == 'whisper-cli':
                out = Path(args[args.index('-of') + 1] + '.json')
                out.write_text(json.dumps({
                    'transcription': [
                        {'offsets': {'from': 0, 'to': 2400}, 'text': ' [BLANK_AUDIO] '},
                        {'offsets': {'from': 2500, 'to': 6500}, 'text': ' Atari 800XL keyboard '},
                        {'offsets': {'from': 98500, 'to': 102440}, 'text': ' Thanks for listening. '},
                    ]
                }))
            return type('R', (), {'returncode': 0})()

        with patch.object(app.shutil, 'which', return_value='/opt/homebrew/bin/whisper-cli'), \
             patch.object(app.subprocess, 'run', side_effect=fake_run):
            app.transcribe(1, str(bin_model))

        hits = app.search('keyboard')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['kind'], 'transcript')
        self.assertAlmostEqual(hits[0]['start'], 2.5, places=2)
        self.assertFalse(hits[0]['approx'])

        tail_hits = app.search('listening')
        self.assertEqual(len(tail_hits), 1)
        self.assertLessEqual(tail_hits[0]['end'], 100.892 + 1e-6)

        detail = app.episode_detail(1)
        self.assertEqual(len(detail['segments']), 2)
        self.assertTrue(detail['local_audio'])

    def test_merge_pilot_idempotent_and_replaced_cleanly_by_whisper(self):
        app.ingest(FEED)
        pilot_db = self.path / 'pilot.sqlite3'
        pcon = sqlite3.connect(pilot_db)
        pcon.executescript('''
            CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE chunks(episode INTEGER, start INTEGER, end REAL, status TEXT, text TEXT, error TEXT, PRIMARY KEY(episode, start));
            INSERT INTO config VALUES('model', 'gpt-transcribe');
            INSERT INTO chunks VALUES(1, 0, 30.0, 'complete', 'Welcome to ANTIC pilot intro', NULL);
            INSERT INTO chunks VALUES(1, 30, 60.0, 'complete', 'Talking about De Re Atari', NULL);
            INSERT INTO chunks VALUES(2, 0, 30.0, 'complete', 'First half of episode two', NULL);
            INSERT INTO chunks VALUES(2, 30, 60.0, 'uncertain', NULL, 'http_error');
        ''')
        pcon.commit()
        pcon.close()

        res1 = merge_pilot.merge_pilot(pilot_db)
        self.assertEqual(res1['episodes_merged'], 2)
        self.assertEqual(res1['episodes_complete'], 1)
        self.assertEqual(res1['episodes_partial'], 1)
        self.assertEqual(res1['chunks_merged'], 3)

        # Idempotent re-merge produces no duplicates
        res2 = merge_pilot.merge_pilot(pilot_db)
        self.assertEqual(res2['chunks_merged'], 3)

        hits = app.search('ANTIC pilot')
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]['approx'])
        self.assertEqual(hits[0]['indexed'], 'complete')

        indexed_browse = app.search('', mode='indexed')
        self.assertEqual([r['id'] for r in indexed_browse], [1, 2])

        # Now replace episode 1 with a 300s local whisper-cli model; pilot 30s chunks must not duplicate!
        models_dir = self.path / 'models'
        models_dir.mkdir()
        bin_model = models_dir / 'ggml-turbo.bin'
        bin_model.write_bytes(b'ggml model')
        (self.path / 'audio').mkdir()
        (self.path / 'audio' / '1.audio').write_bytes(b'audio')

        def fake_run(args, **kwargs):
            if args[0] == 'ffprobe':
                return type('R', (), {'stdout': '60.0'})()
            if args[0] == 'whisper-cli':
                out = Path(args[args.index('-of') + 1] + '.json')
                out.write_text(json.dumps({
                    'transcription': [
                        {'offsets': {'from': 1000, 'to': 5000}, 'text': 'Local GPU transcript line'},
                    ]
                }))
            return type('R', (), {'returncode': 0})()

        with patch.object(app.shutil, 'which', return_value='/installed'), \
             patch.object(app.subprocess, 'run', side_effect=fake_run):
            app.transcribe(1, str(bin_model))

        self.assertEqual(app.search('ANTIC pilot'), [])
        self.assertEqual(app.search('De Re Atari'), [])
        local_hits = app.search('Local GPU')
        self.assertEqual(len(local_hits), 1)
        self.assertFalse(local_hits[0]['approx'])

    def test_custom_queue_priority_remove_retry_and_reset(self):
        app.ingest(FEED)
        models_dir = self.path / 'models'
        models_dir.mkdir()
        bin_model = models_dir / 'ggml-turbo.bin'
        bin_model.write_bytes(b'ggml model')

        # Queue episodes 2 and 3, then bump 3 to the front
        app.queue_add([2, 3], model=str(bin_model))
        st = app.queue_prioritize(3)
        self.assertEqual([i['id'] for i in st['items']], [3, 2])

        # Run batch and confirm order is 3 then 2
        order = []
        with patch.object(app.shutil, 'which', return_value='/installed'), \
             patch.object(app, 'transcribe', side_effect=lambda eid, m, **kw: order.append(eid)):
            app.run_batch(resume=True)
        self.assertEqual(order, [3, 2])
        self.assertEqual(app.batch_status()['state'], 'complete')

        # Reset clears queue cleanly
        app.reset_batch()
        self.assertIsNone(app.batch_status())

        # Mark episode 1 complete under openai:gpt-transcribe and verify skip_any_complete skips it
        with app.connect() as c:
            c.execute("INSERT INTO transcripts VALUES(1, 'openai:gpt-transcribe', 1)")
        ran = []
        with patch.object(app.shutil, 'which', return_value='/installed'), \
             patch.object(app, 'transcribe', side_effect=lambda eid, m, **kw: ran.append(eid)):
            app.run_batch(str(bin_model), skip_any_complete=True)
        self.assertEqual(ran, [2, 3])

    def test_http_endpoints_and_range_audio_streaming(self):
        from email.message import Message

        app.ingest(FEED)
        (self.path / 'audio').mkdir()
        (self.path / 'audio' / '1.audio').write_bytes(b'0123456789abcdef')
        models_dir = self.path / 'models'
        models_dir.mkdir()
        bin_model = models_dir / 'ggml-turbo.bin'
        bin_model.write_bytes(b'ggml')

        def dispatch(method, path, body=None, headers=None):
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

        # Index page preserves embedded JSON catalogs and queue drawer
        code, _, raw = dispatch('GET', '/')
        self.assertEqual(code, 200)
        html_page = raw.decode()
        self.assertIn('id="artwork-data"', html_page)
        self.assertIn('id="reference-data"', html_page)
        self.assertIn('id="queue-drawer"', html_page)

        # Range audio request returns 206 Partial Content
        code, hdrs, raw = dispatch('GET', '/api/audio/1', headers={'Range': 'bytes=2-6'})
        self.assertEqual(code, 206)
        self.assertEqual(hdrs.get('Accept-Ranges'), 'bytes')
        self.assertEqual(hdrs.get('Content-Range'), 'bytes 2-6/16')
        self.assertEqual(raw, b'23456')

        # Queue add / prioritize / remove / reset via POST
        code, _, raw = dispatch('POST', '/api/queue/add', {'ids': [1, 2], 'model': str(bin_model)})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)['added'], 2)

        code, _, raw = dispatch('POST', '/api/queue/prioritize', {'id': 2})
        self.assertEqual(code, 200)
        self.assertEqual([i['id'] for i in json.loads(raw)['batch']['items']], [2, 1])

        code, _, raw = dispatch('POST', '/api/queue/remove', {'id': 1})
        self.assertEqual(code, 200)
        self.assertEqual([i['id'] for i in json.loads(raw)['batch']['items']], [2])

        code, _, _ = dispatch('POST', '/api/batch/reset', {})
        self.assertEqual(code, 200)

        code, _, raw = dispatch('GET', '/api/episode?id=1')
        self.assertEqual(code, 200)
        detail = json.loads(raw)
        self.assertEqual(detail['episode']['id'], 1)
        self.assertTrue(detail['local_audio'])


if __name__ == '__main__':
    unittest.main()
