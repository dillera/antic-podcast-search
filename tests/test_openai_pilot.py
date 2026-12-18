import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from scripts import openai_pilot as pilot

class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=pilot.ROOT/'tests');self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)
        self.make_wav(self.home/'unused.wav',30)
    def make_wav(self,path,duration):
        import wave
        with wave.open(str(path),'wb') as wav:
            wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\0\0'*round(duration*16000))

    def test_plan_readonly_deterministic_excludes_active(self):
        db=self.home/'archive.sqlite3'
        with closing(sqlite3.connect(db)) as c:
            c.executescript('CREATE TABLE episodes(id INTEGER,guid TEXT,title TEXT,duration TEXT,audio TEXT);CREATE TABLE batch_items(episode_id INTEGER,state TEXT);')
            c.executemany('INSERT INTO episodes VALUES(?,?,?,?,?)',[(i,str(i),'Fixture '+str(i),'01:00','https://example.invalid/audio') for i in range(1,61)])
            c.execute("INSERT INTO batch_items VALUES(1,'active')");c.commit()
        before=db.read_bytes();m=pilot.plan(db)
        self.assertEqual([e['id'] for e in m['episodes']],list(range(2,52)))
        self.assertEqual(m['total_seconds'],3000);self.assertEqual(float(m['estimated_usd']),.225)
        self.assertEqual(before,db.read_bytes())
        with pilot.readonly(db) as c:
            with self.assertRaises(sqlite3.OperationalError):c.execute('DELETE FROM episodes')
        self.assertEqual(m['episodes'],pilot.plan(db)['episodes'])
    def test_limits_and_bound_manifest(self):
        m={'model':'gpt-transcribe','rate_usd_per_minute':'0.0045','episodes':[{'id':1,'seconds':60,'audio':'https://example.invalid'}]*51,'total_seconds':3060,'chunk_seconds':30}
        with self.assertRaises(ValueError):pilot.validate(m)
        pilot.bind(self.home,'digest','fixture-model')
        with self.assertRaises(ValueError):pilot.bind(self.home,'changed','fixture-model')
        with self.assertRaises(ValueError):pilot.bind(self.home,'digest','different-model')
    def test_resume_no_duplicates_and_budget(self):
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',.0045)
        calls=[]
        def fake(*args):calls.append(1);return {'text':'Atari fixture'}
        for _ in range(2):r.process_chunk(2,0,30,self.home/'unused.wav',api=fake)
        self.assertEqual(len(calls),1)
        r.process_chunk(2,30,60,self.home/'unused.wav',api=fake)
        with self.assertRaises(ValueError):r.process_chunk(2,60,90,self.home/'unused.wav',api=fake)
        with pilot.database(self.home) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM transcript_fts').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM attempts').fetchone()[0],2)
    def test_uncertain_upload_not_silently_retried(self):
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1)
        def fail(*args):raise TimeoutError('sensitive body must not be saved')
        with self.assertRaises(RuntimeError):r.process_chunk(2,0,30,self.home/'unused.wav',api=fail)
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1)
        with self.assertRaises(ValueError):r.process_chunk(2,0,30,self.home/'unused.wav',api=lambda *a:self.fail('Should not call'))
        with pilot.database(self.home) as c:
            self.assertNotIn('sensitive',c.execute('SELECT error FROM chunks').fetchone()[0])
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1,True)
        r.process_chunk(2,0,30,self.home/'unused.wav',api=lambda *a:{'text':'Saved'})
        with pilot.database(self.home) as c:self.assertEqual(c.execute('SELECT count(*) FROM attempts').fetchone()[0],2)
    def test_request_contract_fixture_only(self):
        import io
        wav=self.home/'fixture.wav';wav.write_bytes(b'fixture-audio')
        with patch('scripts.openai_pilot.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value=io.BytesIO(b'{"text":"Fixture"}')
            self.assertEqual(pilot.transcribe_api(wav,'gpt-transcribe','fixture-key')['text'],'Fixture')
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url,pilot.ENDPOINT)
            self.assertIn(b'name="model"',request.data)
            self.assertIn(b'\r\ngpt-transcribe\r\n',request.data)
            self.assertIn(b'name="response_format"',request.data)
            self.assertNotIn(b'timestamp_granularities',request.data)
    def test_report_safe_approximate_positions(self):
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1)
        r.process_chunk(2,30,60,self.home/'unused.wav',api=lambda *a:{'text':'</script><script>bad</script>'})
        output=self.home/'results.html'
        pilot.report(self.home,{'episodes':[{'id':2,'title':'Fixture','audio':'https://example.invalid'}]},output)
        text=output.read_text();self.assertIn('approximate',text);self.assertNotIn('</script><script>bad',text)
    def test_dry_run_no_credentials_or_network(self):
        m={'model':'gpt-transcribe','rate_usd_per_minute':'0.0045','episodes':[{'id':2,'seconds':60,'audio':'https://example.invalid'}],'total_seconds':60,'estimated_usd':'.0045','chunk_seconds':30}
        manifest=self.home/'manifest.json';manifest.write_text(json.dumps(m))
        with patch.object(pilot,'MANIFEST',manifest),patch('sys.argv',['pilot']),patch.object(pilot.os,'environ') as env,patch.object(pilot.urllib.request,'urlopen') as network:
            pilot.main();self.assertFalse(any(call.args and call.args[0]=='OPENAI_API_KEY' for call in env.get.call_args_list));network.assert_not_called()

    def test_oversized_file_rejected_before_any_request(self):
        wav=self.home/'oversized.wav'
        with wav.open('wb') as f:f.truncate(pilot.MAX_UPLOAD_BYTES+1)
        with patch('scripts.openai_pilot.urllib.request.build_opener') as network:
            with self.assertRaisesRegex(ValueError,'25 MB'):pilot.transcribe_api(wav,pilot.MODEL,'fixture-key')
            network.assert_not_called()

    def test_exact_limit_allowed_and_empty_rejected(self):
        import io
        wav=self.home/'fixture.wav';wav.write_bytes(b'1234')
        with patch.object(pilot,'MAX_UPLOAD_BYTES',4),patch('scripts.openai_pilot.urllib.request.build_opener') as network:
            network.return_value.open.return_value=io.BytesIO(b'{"text":"Fixture"}')
            pilot.transcribe_api(wav,pilot.MODEL,'fixture-key')
            self.assertEqual(network.return_value.open.call_count,1)
        wav.write_bytes(b'')
        with patch('scripts.openai_pilot.urllib.request.build_opener') as network:
            with self.assertRaises(ValueError):pilot.transcribe_api(wav,pilot.MODEL,'fixture-key')
            network.assert_not_called()

    def test_manifest_model_and_rate_pinned(self):
        m={'model':pilot.MODEL,'rate_usd_per_minute':'0.0045','episodes':[{'id':2,'seconds':60,'audio':'https://example.invalid'}],'total_seconds':60,'chunk_seconds':30}
        pilot.validate(m)
        for key,value in [('model','other-model'),('rate_usd_per_minute','0.0001')]:
            with self.assertRaises(ValueError):pilot.validate({**m,key:value})

    def test_symlinks_and_hardlinks_rejected_without_touching_target(self):
        target=self.home/'live-sentinel';target.write_bytes(b'unchanged')
        other=self.home/'other';other.mkdir()
        (other/'pilot.sqlite3').symlink_to(target)
        with self.assertRaises(ValueError):pilot.bind(other,'digest',pilot.MODEL)
        self.assertEqual(target.read_bytes(),b'unchanged')
        (other/'pilot.sqlite3').unlink()
        import os
        os.link(target,other/'pilot.sqlite3')
        with self.assertRaises(ValueError):pilot.bind(other,'digest',pilot.MODEL)
        self.assertEqual(target.read_bytes(),b'unchanged')
        alias=self.home/'alias';alias.symlink_to(other,target_is_directory=True)
        with self.assertRaises(ValueError):pilot.safe_home(alias)

    def test_measured_wav_duration_reserves_actual_not_requested_length(self):
        from decimal import Decimal
        self.make_wav(self.home/'unused.wav',29.99)
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1)
        r.process_chunk(2,0,30,self.home/'unused.wav',api=lambda *a:{'text':'Fixture'})
        with pilot.database(self.home) as c:
            self.assertEqual(Decimal(c.execute('SELECT estimated_usd FROM attempts').fetchone()[0]),Decimal('29.99')/60*pilot.RATE)
            self.assertEqual(c.execute('SELECT end FROM chunks').fetchone()[0],29.99)
        self.make_wav(self.home/'unused.wav',31)
        with self.assertRaises(ValueError):r.process_chunk(2,30,61,self.home/'unused.wav',api=lambda *a:self.fail('Upload forbidden'))

    def test_inflight_attempt_is_reserved_before_second_worker(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        entered=threading.Event();release=threading.Event()
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',.00225)
        def first(*args):
            entered.set();release.wait(3);return {'text':'Fixture'}
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending=pool.submit(r.process_chunk,2,0,30,self.home/'unused.wav',first)
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(ValueError):r.process_chunk(3,0,30,self.home/'unused.wav',api=lambda *a:self.fail('Budget exceeded'))
            finally:release.set()
            self.assertTrue(pending.result())
        with pilot.database(self.home) as c:self.assertEqual(c.execute('SELECT count(*) FROM attempts').fetchone()[0],1)

    def test_preflight_rejects_saved_episodes_outside_manifest(self):
        m={'model':pilot.MODEL,'rate_usd_per_minute':'0.0045','episodes':[{'id':2,'seconds':60,'audio':'https://example.invalid'}],'total_seconds':60,'chunk_seconds':30}
        digest=pilot.validate(m);pilot.bind(self.home,digest,pilot.MODEL)
        with pilot.database(self.home) as c:c.execute("INSERT INTO chunks VALUES(999,0,30,'complete','Fixture',NULL)")
        with patch.object(pilot.shutil,'which',return_value='/fixture/tool'):
            with self.assertRaisesRegex(ValueError,'outside'):pilot.preflight(m,self.home,digest,pilot.MODEL)

    def test_episode_uses_private_copy_and_sanitized_subprocess_environment(self):
        from types import SimpleNamespace
        folder=self.home/'2';folder.mkdir();(folder/'source.audio').write_bytes(b'local fixture')
        r=pilot.Pilot(self.home,'fixture-model','fixture-key',1)
        def run(args,**kwargs):
            self.assertNotIn('OPENAI_API_KEY',kwargs['env'])
            self.assertEqual(kwargs['env']['TMPDIR'],str(folder))
            self.assertIn(str(folder/'source.audio'),args)
            if args[0]=='ffprobe':return SimpleNamespace(stdout='30')
            self.make_wav(folder/'chunk.wav',30)
            return SimpleNamespace(returncode=0)
        with patch.object(pilot.os,'environ',{'OPENAI_API_KEY':'fake-fixture-secret'}),patch.object(pilot.subprocess,'run',side_effect=run),patch.object(pilot.urllib.request,'urlopen') as network,patch.object(r,'process_chunk',return_value=True):
            r.episode({'id':2,'seconds':30,'audio':'https://example.invalid'})
            network.assert_not_called()

    def test_preflight_command_is_readonly_and_never_reads_key(self):
        m={'model':pilot.MODEL,'rate_usd_per_minute':'0.0045','episodes':[{'id':2,'seconds':60,'audio':'https://example.invalid'}],'total_seconds':60,'chunk_seconds':30}
        manifest=self.home/'manifest.json';manifest.write_text(json.dumps(m))
        future_home=self.home/'not-created'
        with patch.object(pilot,'MANIFEST',manifest),patch.object(pilot,'HOME',future_home),patch('sys.argv',['pilot','--preflight']),patch.object(pilot.shutil,'which',return_value='/fixture/tool'),patch.object(pilot.os,'environ') as env,patch.object(pilot.urllib.request,'build_opener') as network:
            pilot.main()
            self.assertFalse(any(c.args and c.args[0]=='OPENAI_API_KEY' for c in env.get.call_args_list))
            network.assert_not_called()
        self.assertFalse(future_home.exists())

    def http_error_fixture(self,status=401,detail=None,body=None):
        import io
        from urllib.error import HTTPError
        if body is None:
            body=json.dumps({'error':detail or {'type':'authentication_error','code':'invalid_api_key','message':'SECRET_KEY_MARKER AUDIO_MARKER RAW_BODY_MARKER'}}).encode()
        return HTTPError('https://example.invalid/SECRET_URL_MARKER',status,'SECRET_REASON_MARKER',{'Authorization':'Bearer SECRET_KEY_MARKER','X-Request-ID':'SECRET_HEADER_MARKER'},io.BytesIO(body))

    def test_http_diagnostic_allowlist_redacts_entire_failure_path(self):
        error=self.http_error_fixture()
        r=pilot.Pilot(self.home,pilot.MODEL,'SECRET_KEY_MARKER',25)
        with patch.object(pilot.urllib.request,'build_opener') as opener:
            opener.return_value.open.side_effect=error
            with self.assertRaises(pilot.PilotFailure) as caught:
                r.process_chunk(2,0,30,self.home/'unused.wav',api=pilot.transcribe_api)
            self.assertEqual(opener.return_value.open.call_count,1)
        message=str(caught.exception)
        self.assertIn('HTTP 401',message);self.assertIn('code=invalid_api_key',message)
        self.assertTrue(error.closed);self.assertTrue(r.stop.is_set())
        with pilot.database(self.home) as c:
            row=c.execute('SELECT status,error FROM chunks').fetchone()
            self.assertEqual(row['status'],'uncertain');self.assertIn('HTTP 401',row['error'])
            self.assertEqual(c.execute('SELECT count(*) FROM attempts').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT estimated_usd FROM attempts').fetchone()[0],'0.00225')
            self.assertEqual(c.execute('SELECT count(*) FROM transcript_fts').fetchone()[0],0)
        for marker in ('SECRET_KEY_MARKER','AUDIO_MARKER','RAW_BODY_MARKER','SECRET_URL_MARKER','SECRET_REASON_MARKER','SECRET_HEADER_MARKER'):
            self.assertNotIn(marker,message)
            self.assertNotIn(marker.encode(),(self.home/'pilot.sqlite3').read_bytes())
        self.assertEqual(list(self.home.glob('*.json*')),[])

    def test_unknown_identifiers_are_not_echoed_even_if_identifier_shaped(self):
        for detail in ({'type':'SECRET_TOKEN','code':'SECRET_TOKEN','message':'secret'},
                       {'type':['authentication_error'],'code':{'value':'invalid_api_key'}},
                       {'type':'invalid_request_error\nSECRET','code':'model_not_found SECRET'}):
            diagnostic=pilot.http_failure(self.http_error_fixture(403,detail))
            self.assertIn('HTTP 403',str(diagnostic))
            self.assertIn('unavailable_or_unrecognized',str(diagnostic))
            self.assertNotIn('SECRET',str(diagnostic))

    def test_malformed_empty_or_oversized_body_keeps_only_status(self):
        for body in (b'',b'<html>SECRET</html>',b'[]',b'{"error":"SECRET"}',b'x'*(pilot.MAX_ERROR_BYTES+2)):
            error=self.http_error_fixture(429,body=body)
            diagnostic=pilot.http_failure(error)
            self.assertIn('HTTP 429',str(diagnostic));self.assertNotIn('SECRET',str(diagnostic))
            self.assertTrue(error.closed)

    def test_error_body_read_is_bounded(self):
        from unittest.mock import Mock
        error=Mock();error.code=500;error.read.return_value=b'x'*(pilot.MAX_ERROR_BYTES+1)
        pilot.http_failure(error)
        error.read.assert_called_once_with(pilot.MAX_ERROR_BYTES+1);error.close.assert_called_once()

    def test_non_http_errors_never_echo_exception_text(self):
        from urllib.error import URLError
        for error in (TimeoutError('SECRET'),URLError('SECRET'),RuntimeError('SECRET'),ValueError('SECRET')):
            r=pilot.Pilot(self.home,pilot.MODEL,'fixture-key',25,True)
            def fail(*args):raise error
            with self.assertRaises(pilot.PilotFailure) as caught:r.process_chunk(2,0,30,self.home/'unused.wav',api=fail)
            self.assertNotIn('SECRET',str(caught.exception))
        with pilot.database(self.home) as c:self.assertNotIn('SECRET',c.execute('SELECT error FROM chunks').fetchone()[0])

    def test_old_reservations_survive_and_retry_is_explicit(self):
        with pilot.database(self.home) as c:
            c.execute("INSERT INTO chunks VALUES(2,0,30,'uncertain',NULL,'HTTPError; upload outcome may be uncertain')")
            c.execute("INSERT INTO attempts VALUES(1,2,0,'0.00225','uncertain')")
        r=pilot.Pilot(self.home,pilot.MODEL,'fixture-key',25)
        with patch.object(pilot.urllib.request,'build_opener') as network:
            with self.assertRaises(ValueError):r.process_chunk(2,0,30,self.home/'unused.wav',api=pilot.transcribe_api)
            network.assert_not_called()
        with pilot.database(self.home) as c:
            self.assertEqual(c.execute('SELECT error FROM chunks').fetchone()[0],'HTTPError; upload outcome may be uncertain')
            original=tuple(c.execute('SELECT * FROM attempts').fetchone())
        r=pilot.Pilot(self.home,pilot.MODEL,'fixture-key',25,True)
        with patch.object(pilot.urllib.request,'build_opener') as opener:
            opener.return_value.open.side_effect=self.http_error_fixture(429,{'type':'rate_limit_error','code':'rate_limit_exceeded'})
            with self.assertRaises(pilot.PilotFailure):r.process_chunk(2,0,30,self.home/'unused.wav',api=pilot.transcribe_api)
            self.assertEqual(opener.return_value.open.call_count,1)
            self.assertFalse(r.process_chunk(2,30,60,self.home/'unused.wav',api=pilot.transcribe_api))
        with pilot.database(self.home) as c:
            rows=c.execute('SELECT * FROM attempts ORDER BY id').fetchall()
            self.assertEqual(tuple(rows[0]),original);self.assertEqual(len(rows),2)
            from decimal import Decimal
            self.assertEqual(sum(Decimal(r['estimated_usd']) for r in rows),Decimal('.00450'))

    def test_25_dollar_cumulative_guard_blocks_retry_before_request(self):
        with pilot.database(self.home) as c:c.execute("INSERT INTO attempts VALUES(1,2,0,'24.999','uncertain')")
        r=pilot.Pilot(self.home,pilot.MODEL,'fixture-key',25,True)
        with patch.object(pilot.urllib.request,'build_opener') as network:
            with self.assertRaisesRegex(ValueError,'budget'):r.process_chunk(2,0,30,self.home/'unused.wav',api=pilot.transcribe_api)
            network.assert_not_called()
        with pilot.database(self.home) as c:self.assertEqual(c.execute('SELECT count(*) FROM attempts').fetchone()[0],1)

if __name__=='__main__':unittest.main()
