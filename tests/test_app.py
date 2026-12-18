import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import app

FEED=b'''<rss><channel><item><guid>one</guid><title>Interview with Jane Doe</title><description>Atari music &amp; games</description><enclosure url="https://example.invalid/one.mp3"/><category>Interviews</category></item><item><guid>two</guid><title>Hardware</title><description>Disk drives</description></item></channel></rss>'''

class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=app.ROOT/'data')
        self.path=Path(self.tmp.name)
        self.patch=patch.multiple(app,DATA=self.path,DB=self.path/'test.sqlite3')
        self.patch.start()
    def tearDown(self): self.patch.stop(); self.tmp.cleanup()
    def test_idempotent_and_updated_metadata(self):
        app.ingest(FEED); app.ingest(FEED)
        with app.connect() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM episodes').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM episode_terms').fetchone()[0],2)
        app.ingest(FEED.replace(b'music',b'graphics'))
        self.assertEqual(app.search('music'),[])
        self.assertEqual(len(app.search('graphics')),1)
    def test_metadata_has_no_timestamp(self):
        app.ingest(FEED)
        r=app.search('Jane')[0]
        self.assertIsNone(r['start']); self.assertEqual(r['kind'],'metadata')
        self.assertEqual(app.search('" OR *'),[])
    def test_missing_model_never_downloads(self):
        with patch.object(app,'models',return_value=[]), patch.object(app,'fetch') as fetch:
            with self.assertRaises(ValueError): app.transcribe(1,'base')
            fetch.assert_not_called()
    def test_audio_change_rolls_back(self):
        app.ingest(FEED)
        with self.assertRaises(ValueError): app.ingest(FEED.replace(b'one.mp3',b'new.mp3'))
        self.assertTrue(app.search('Jane')[0]['audio'].endswith('one.mp3'))
    def test_resume_real_offsets_and_completion(self):
        app.ingest(FEED)
        model=self.path/'model.pt'; model.write_bytes(b'test model fixture')
        (self.path/'audio').mkdir(); (self.path/'audio'/'1.audio').write_bytes(b'fixture')
        calls=[]
        def run(args,**kwargs):
            if args[0]=='ffprobe': return type('Result',(),{'stdout':'620'})()
            if args[0]=='whisper':
                calls.append(args)
                if len(calls)==2: return type('Result',(),{'returncode':1})()
                (self.path/'work'/'chunk.json').write_text(json.dumps({'segments':[{'start':2.5,'end':5.5,'text':'Atari voice'}]}))
            return type('Result',(),{'returncode':0})()
        with patch.object(app,'models',return_value=[str(model)]),patch.object(app.shutil,'which',return_value='/installed'),patch.object(app.subprocess,'run',side_effect=run):
            with self.assertRaises(RuntimeError): app.transcribe(1,str(model))
            self.assertEqual(app.search('voice')[0]['start'],2.5)
            app.transcribe(1,str(model))
            starts=sorted(r['start'] for r in app.search('voice'))
            self.assertEqual(starts,[2.5,302.5,602.5])
            app.transcribe(1,str(model)); self.assertEqual(len(calls),4)


class BatchTests(ArchiveTests):
    def setup_batch(self):
        app.ingest(FEED)
        self.model=self.path/'batch.pt'; self.model.write_bytes(b'cached')
        self.mp=patch.object(app,'models',return_value=[str(self.model)]);self.mp.start();self.addCleanup(self.mp.stop)
        self.wp=patch.object(app.shutil,'which',return_value='/installed');self.wp.start();self.addCleanup(self.wp.stop)
    def test_batch_pause_restart_resume_and_skip(self):
        self.setup_batch()
        seen=[]
        def interrupted(eid,model,**kw):
            seen.append(eid); app.pause_batch(); kw['checkpoint']()
        with patch.object(app,'transcribe',side_effect=interrupted): app.run_batch(str(self.model))
        self.assertEqual(app.batch_status()['state'],'paused')
        app.recover_batch()
        with patch.object(app,'transcribe') as transcribe:
            app.run_batch(resume=True)
            self.assertEqual(transcribe.call_count,1)
        self.assertEqual(app.batch_status()['counts'],{'complete':1,'skipped':1})
        self.assertEqual(app.batch_status()['state'],'complete')
    def test_batch_failure_is_durable_and_retry_explicit(self):
        self.setup_batch()
        with patch.object(app,'transcribe',side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError): app.run_batch(str(self.model))
        app.recover_batch()
        self.assertEqual(app.batch_status()['error'],'disk full')
        with patch.object(app,'transcribe') as transcribe:
            app.run_batch(resume=True);self.assertEqual(transcribe.call_count,1)
    def test_complete_episode_is_not_called(self):
        self.setup_batch()
        with app.connect() as c: c.execute('INSERT INTO transcripts VALUES(?,?,1)',(1,app.model_fingerprint(str(self.model))))
        with patch.object(app,'transcribe') as transcribe:
            app.run_batch(str(self.model));transcribe.assert_not_called()
    def test_crashed_queue_recovers_without_work(self):
        self.setup_batch()
        with app.connect() as c:
            c.execute("INSERT INTO batch VALUES(1,?,?,'running',NULL)",(str(self.model),app.model_fingerprint(str(self.model))))
            c.execute("INSERT INTO batch_items VALUES(1,'active',NULL)")
        with patch.object(app,'transcribe') as transcribe:
            app.recover_batch();transcribe.assert_not_called()
        self.assertEqual(app.batch_status()['state'],'paused')
        self.assertEqual(app.batch_status()['counts'],{'pending':1})
    def test_changed_model_blocks_resume(self):
        self.test_crashed_queue_recovers_without_work()
        self.model.write_bytes(b'changed')
        with patch.object(app,'transcribe') as transcribe:
            with self.assertRaises(ValueError): app.run_batch(resume=True)
            transcribe.assert_not_called()

    def test_worker_lock_prevents_overlap(self):
        app.LOCK.acquire()
        try:
            with patch.object(app,'run_batch') as run:
                self.assertFalse(app.job(run));run.assert_not_called()
        finally: app.LOCK.release()

if __name__=='__main__': unittest.main()
