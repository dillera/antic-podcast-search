"""Offline planning by default; explicitly approved, isolated OpenAI transcription pilot."""
import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import math
import os
import sqlite3
import shutil
import wave
import subprocess
import threading
import urllib.request
import urllib.error
import uuid
from decimal import Decimal
from pathlib import Path
from datetime import datetime, timezone

ROOT=Path(__file__).resolve().parents[1]
MANIFEST=ROOT/'pilot/manifest.json'
HOME=ROOT/'data/openai-pilot'
RATE=Decimal('0.0045')
CHUNK=30
MAX_EPISODES=50
MODEL='gpt-transcribe'
MAX_UPLOAD_BYTES=25_000_000  # Conservative decimal interpretation of the documented 25 MB limit.
ENDPOINT='https://api.openai.com/v1/audio/transcriptions'

@contextlib.contextmanager
def readonly(path):
    c=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
    c.row_factory=sqlite3.Row
    try:
        c.execute('PRAGMA query_only=ON');c.execute('BEGIN');yield c
    finally:c.close()

def seconds(value):
    parts=str(value).strip().split(':')
    if not 1<=len(parts)<=3 or any(not p.isdigit() for p in parts): raise ValueError('Invalid feed duration')
    if len(parts)>1 and any(int(p)>=60 for p in parts[1:]): raise ValueError('Invalid clock duration')
    result=0
    for part in parts:result=result*60+int(part)
    if result<=0:raise ValueError('Nonpositive duration')
    return result

def plan(db):
    with readonly(db) as c:
        active={r[0] for r in c.execute("SELECT episode_id FROM batch_items WHERE state='active'")}
        rows=c.execute("SELECT id,guid,title,duration,audio FROM episodes WHERE audio<>'' ORDER BY id").fetchall()
        selected=[]
        for r in rows:
            if r['id'] in active:continue
            try:duration=seconds(r['duration'])
            except ValueError:continue
            selected.append({**dict(r),'seconds':duration,'estimated_usd':str(Decimal(duration)/60*RATE)})
            if len(selected)==MAX_EPISODES:break
    if len(selected)!=MAX_EPISODES:raise ValueError('Fewer than 50 eligible episodes')
    total=sum(e['seconds'] for e in selected)
    return {'version':1,'selection':'Ascending SQLite episode id; audio and valid positive feed duration; exclude active batch episodes at snapshot','created_utc':datetime.now(timezone.utc).isoformat(),'excluded_active_ids':sorted(active),'model':MODEL,'rate_usd_per_minute':str(RATE),'chunk_seconds':CHUNK,'total_seconds':total,'estimated_usd':str(Decimal(total)/60*RATE),'episodes':selected}

def validate(m):
    if m.get('model')!=MODEL:raise ValueError('Manifest must specify gpt-transcribe')
    if m.get('rate_usd_per_minute')!=str(RATE):raise ValueError('Manifest rate differs from reviewed estimate')
    episodes=m['episodes']
    if not 1<=len(episodes)<=MAX_EPISODES:raise ValueError('Pilot is limited to 50 episodes')
    if len({e['id'] for e in episodes})!=len(episodes):raise ValueError('Duplicate episode IDs')
    if m['chunk_seconds']!=CHUNK:raise ValueError('Only bounded 30-second chunks are supported')
    for e in episodes:
        if type(e['id']) is not int or e['id']<=0 or type(e['seconds']) is not int or e['seconds']<=0:raise ValueError('Invalid episode')
        if not e['audio'].startswith(('https://','http://')):raise ValueError('Invalid public audio URL')
    if m['total_seconds']!=sum(e['seconds'] for e in episodes):raise ValueError('Manifest duration total mismatch')
    return hashlib.sha256(json.dumps(m,sort_keys=True).encode()).hexdigest()

def safe_path(path):
    """Reject link-based aliases before reading/writing pilot files; no live paths allowed."""
    path=Path(path).absolute()
    try: relative=path.relative_to(ROOT)
    except ValueError: raise ValueError('Pilot path is outside this project')
    current=ROOT
    for part in relative.parts:
        current=current/part
        if current.is_symlink():raise ValueError('Pilot paths must not contain symlinks')
        if current.exists() and current.is_file() and current.stat().st_nlink!=1:
            raise ValueError('Pilot files must not be hard-linked')
    return path


def safe_home(home):
    home=safe_path(home)
    if home == ROOT or home == ROOT/'data':raise ValueError('Dedicated pilot directory required')
    # Runtime always uses the fixed HOME; tests use isolated project fixture directories.
    for name in ('pilot.sqlite3','pilot.sqlite3-journal','pilot.sqlite3-wal','pilot.sqlite3-shm','run.lock'):
        safe_path(home/name)
    return home


def preflight(manifest,home,digest,model):
    """Local checks only, before credentials, downloads or writable DB access."""
    validate(manifest)
    if model!=MODEL:raise ValueError('Model differs from reviewed pilot')
    safe_home(home)
    for tool in ('ffmpeg','ffprobe'):
        if not shutil.which(tool):raise ValueError(f'Installed {tool} is required')
    if home.exists():
        for existing in home.rglob('*'):safe_path(existing)
    for e in manifest['episodes']:
        for name in ('source.audio','source.partial','chunk.wav'):
            safe_path(home/str(e['id'])/name)
    if (home/'pilot.sqlite3').exists():
        with readonly(home/'pilot.sqlite3') as c:
            config=dict(c.execute('SELECT key,value FROM config'))
            if config.get('manifest')!=digest or config.get('model')!=model:raise ValueError('Existing pilot manifest/model mismatch')
            selected={e['id'] for e in manifest['episodes']}
            recorded={r[0] for r in c.execute('SELECT episode FROM chunks UNION SELECT episode FROM attempts')}
            if not recorded.issubset(selected):raise ValueError('Saved pilot contains episodes outside the reviewed selection')


def wav_seconds(path):
    safe_path(path)
    if not 0<path.stat().st_size<=MAX_UPLOAD_BYTES:raise ValueError('WAV must be nonempty and at most 25 MB')
    with wave.open(str(path),'rb') as audio:
        if audio.getnchannels()!=1 or audio.getframerate()!=16000 or audio.getsampwidth()!=2:raise ValueError('Expected mono 16 kHz PCM16 WAV')
        frames=audio.getnframes()
        if frames<=0 or frames>CHUNK*16000:raise ValueError('WAV exceeds the 30-second chunk bound')
        if len(audio.readframes(frames))!=frames*2:raise ValueError('Truncated WAV')
        return Decimal(frames)/Decimal(16000)


@contextlib.contextmanager
def database(home):
    safe_home(home)
    c=sqlite3.connect(home/'pilot.sqlite3',timeout=30)
    c.row_factory=sqlite3.Row
    try:
        c.executescript('''CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS chunks(episode INTEGER,start INTEGER,end REAL,status TEXT,text TEXT,error TEXT,PRIMARY KEY(episode,start));
        CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY,episode INTEGER,start INTEGER,estimated_usd TEXT,status TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS transcript_fts USING fts5(text,episode UNINDEXED,start UNINDEXED);''')
        yield c;c.commit()
    except BaseException:c.rollback();raise
    finally:c.close()

def bind(home,digest,model):
    with database(home) as c:
        for key,value in [('manifest',digest),('model',model)]:
            old=c.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()
            if old and old[0]!=value:raise ValueError('Pilot manifest/model differs from saved run; refusing overwrite')
            c.execute('INSERT OR IGNORE INTO config VALUES(?,?)',(key,value))

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Unexpected redirect; request stopped')

# Fixed identifiers only: never echo arbitrary server strings, messages or headers.
SAFE_ERROR_TYPES=frozenset({'invalid_request_error','authentication_error','permission_error',
    'rate_limit_error','server_error','api_error'})
SAFE_ERROR_CODES=frozenset({'invalid_api_key','insufficient_permissions','permission_denied',
    'model_not_found','insufficient_quota','rate_limit_exceeded','invalid_request_error',
    'unsupported_value','invalid_value','invalid_parameter','missing_required_parameter',
    'file_too_large','audio_too_long','invalid_audio','invalid_file_format','server_error',
    'internal_error','service_unavailable','billing_hard_limit_reached'})
MAX_ERROR_BYTES=65536

class PilotFailure(RuntimeError):
    """Only locally generated categories, numeric status and exact allowlisted identifiers."""
    def __init__(self,category='unexpected_failure',status=None,error_type=None,code=None):
        self.category=category if category in ('http_error','timeout','connection_error',
            'invalid_response','local_io_error','local_validation_error','unexpected_failure') else 'unexpected_failure'
        self.status=status if type(status) is int and 100<=status<=599 else None
        self.error_type=error_type if isinstance(error_type,str) and error_type in SAFE_ERROR_TYPES else 'unavailable_or_unrecognized'
        self.code=code if isinstance(code,str) and code in SAFE_ERROR_CODES else 'unavailable_or_unrecognized'
        parts=[self.category]
        if self.category=='http_error':
            parts += ['HTTP '+(str(self.status) if self.status else 'unknown'),
                      'error_type='+self.error_type,'code='+self.code]
        super().__init__('; '.join(parts))


def http_failure(error):
    """Consume at most 64 KiB in memory; discard raw body and close the response."""
    error_type=code=None
    try:
        raw=error.read(MAX_ERROR_BYTES+1)
        if len(raw)<=MAX_ERROR_BYTES:
            payload=json.loads(raw)
            detail=payload.get('error') if isinstance(payload,dict) else None
            if isinstance(detail,dict):
                error_type=detail.get('type');code=detail.get('code')
    except Exception:
        pass  # Malformed/oversized/absent diagnostics must not mask the HTTP status.
    finally:
        error.close()
    return PilotFailure('http_error',error.code,error_type,code)


def safe_failure(error):
    if isinstance(error,PilotFailure):return error
    if isinstance(error,urllib.error.HTTPError):return http_failure(error)
    if isinstance(error,TimeoutError):return PilotFailure('timeout')
    if isinstance(error,urllib.error.URLError):return PilotFailure('connection_error')
    if isinstance(error,json.JSONDecodeError):return PilotFailure('invalid_response')
    if isinstance(error,OSError):return PilotFailure('local_io_error')
    if isinstance(error,ValueError):return PilotFailure('local_validation_error')
    return PilotFailure()


def transcribe_api(wav,model,key):
    if model!=MODEL:raise ValueError('Pilot only supports the reviewed gpt-transcribe model')
    if wav.stat().st_size>MAX_UPLOAD_BYTES:raise ValueError('Audio file exceeds the 25 MB upload limit')
    with wav.open('rb') as source:audio=source.read(MAX_UPLOAD_BYTES+1)
    if not audio or len(audio)>MAX_UPLOAD_BYTES:raise ValueError('Audio file must be nonempty and at most 25 MB')
    boundary=uuid.uuid4().hex
    body=b''
    for name,value in [('model',model),('response_format','json')]:
        body+=f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    body+=f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="chunk.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()+audio+f'\r\n--{boundary}--\r\n'.encode()
    request=urllib.request.Request(ENDPOINT,data=body,headers={'Authorization':'Bearer '+key,'Content-Type':'multipart/form-data; boundary='+boundary},method='POST')
    # No redirect, streaming, timestamps, or automatic retry assumptions.
    try:
        with urllib.request.build_opener(NoRedirect).open(request,timeout=180) as response: result=json.load(response)
    except Exception as error:
        raise safe_failure(error) from None
    if not isinstance(result,dict) or not isinstance(result.get('text'),str):raise PilotFailure('invalid_response')
    return result

class Pilot:
    def __init__(self,home,model,key,budget,retry_uncertain=False):
        self.home=safe_home(home);self.model=model;self.key=key;self.budget=Decimal(str(budget));self.retry=retry_uncertain
        self.stop=threading.Event();self.gate=threading.Lock()
    def process_chunk(self,eid,start,end,wav,api=transcribe_api):
        duration=wav_seconds(wav)
        if type(eid) is not int or eid<=0 or type(start) is not int or start<0 or start%CHUNK or not math.isfinite(end) or abs(float(duration)-(end-start))>.05:
            raise ValueError('Invalid or mismatched chunk bounds')
        end=start+float(duration)
        with self.gate:
            if self.stop.is_set():return False
            with database(self.home) as c:
                old=c.execute('SELECT status FROM chunks WHERE episode=? AND start=?',(eid,start)).fetchone()
                if old and old[0]=='complete':return True
                if old and not self.retry:raise ValueError('Uncertain previous upload; review costs and use --retry-uncertain explicitly')
                spent=sum((Decimal(r[0]) for r in c.execute('SELECT estimated_usd FROM attempts')),Decimal(0))
                cost=duration/60*RATE
                if spent+cost>self.budget:raise ValueError('Estimated cumulative attempt budget reached')
                c.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,'uncertain',NULL,NULL)",(eid,start,end))
                attempt=c.execute("INSERT INTO attempts(episode,start,estimated_usd,status) VALUES(?,?,?,'uncertain')",(eid,start,str(cost))).lastrowid
        # Persist uncertainty before transmission. A crash can never silently retry an upload.
        try:
            result=api(wav,self.model,self.key)
            temp=safe_path(self.home/f'{eid}-{start}.json.tmp');target=safe_path(self.home/f'{eid}-{start}.json')
            temp.write_text(json.dumps(result,ensure_ascii=False));temp.replace(target)
            with database(self.home) as c:
                c.execute("UPDATE chunks SET status='complete',text=?,error=NULL WHERE episode=? AND start=?",(result['text'],eid,start))
                c.execute('DELETE FROM transcript_fts WHERE episode=? AND start=?',(eid,start))
                c.execute('INSERT INTO transcript_fts VALUES(?,?,?)',(result['text'],eid,start))
                c.execute("UPDATE attempts SET status='complete' WHERE id=?",(attempt,))
            return True
        except Exception as error:
            self.stop.set()
            failure=safe_failure(error)
            # Only the curated diagnostic is persisted; status and reservations stay uncertain.
            with database(self.home) as c:c.execute('UPDATE chunks SET error=? WHERE episode=? AND start=?',(str(failure)+'; upload outcome may be uncertain',eid,start))
            raise failure from None
    def episode(self,e):
        try:
            if self.stop.is_set():return
            folder=safe_path(self.home/str(e['id']));folder.mkdir(exist_ok=True)
            audio=safe_path(folder/'source.audio')
            if not audio.exists():
                partial=safe_path(folder/'source.partial')
                with urllib.request.urlopen(e['audio'],timeout=60) as source,partial.open('wb') as target:
                    while block:=source.read(1024*1024):
                        if self.stop.is_set():return
                        target.write(block)
                partial.replace(audio)
            child_env={k:v for k,v in os.environ.items() if k!='OPENAI_API_KEY'}
            child_env['TMPDIR']=str(folder)
            probe=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','default=noprint_wrappers=1:nokey=1',str(audio)],capture_output=True,text=True,check=True,env=child_env)
            duration=float(probe.stdout)
            if not math.isfinite(duration) or duration<=0 or abs(duration-e['seconds'])>2:raise ValueError('Audio duration differs from reviewed feed duration; review manifest')
            for start in range(0,math.ceil(duration),CHUNK):
                if self.stop.is_set():return
                with database(self.home) as c:done=c.execute("SELECT 1 FROM chunks WHERE episode=? AND start=? AND status='complete'",(e['id'],start)).fetchone()
                if done:continue
                wav=safe_path(folder/'chunk.wav');end=min(start+CHUNK,duration)
                subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-ss',str(start),'-i',str(audio),'-t',str(end-start),'-ar','16000','-ac','1','-c:a','pcm_s16le',str(wav)],capture_output=True,check=True,env=child_env)
                if not self.process_chunk(e['id'],start,end,wav):return
                wav.unlink(missing_ok=True)
                print(f"Episode {e['id']}: saved {start}–{end:g}s (approximate chunk position)",flush=True)
        except Exception:
            self.stop.set();raise

def report(home, manifest, output):
    # Read-only export; separate from the live app and its database.
    safe_home(home);safe_path(output)
    episodes={e['id']:e for e in manifest['episodes']}
    with readonly(home/'pilot.sqlite3') as c:
        rows=[dict(r) for r in c.execute("SELECT episode,start,end,text,status,error FROM chunks ORDER BY episode,start")]
    data=[{**r,'title':episodes[r['episode']]['title'],'audio':episodes[r['episode']]['audio']} for r in rows]
    payload=json.dumps(data).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    page="""<!doctype html><meta charset="utf-8"><title>ANTIC OpenAI pilot · local results</title>
<style>body{background:#101918;color:#eef3dd;font:16px system-ui;max-width:900px;margin:40px auto;padding:20px}input{width:95%;padding:15px}article{border-top:1px solid #536150;padding:20px 0}button{background:#daef83;padding:12px;border:0}audio{width:100%;position:sticky;top:0}small{color:#b4c2af}</style>
<h1>OpenAI pilot · local results</h1><p>Search saved chunks. Playback positions are approximate 30-second chunk starts, not word or segment timestamps. Audio loads from the publisher only when you click Listen.</p><audio controls preload="none"></audio><input placeholder="Search pilot transcript text" aria-label="Search pilot transcript text"><main></main>
<script type="application/json" id="data">PAYLOAD</script><script>
const rows=JSON.parse(document.querySelector('#data').textContent),main=document.querySelector('main'),audio=document.querySelector('audio');
function render(){main.replaceChildren();const query=document.querySelector('input').value.toLowerCase();for(const r of rows.filter(r=>(r.title+' '+(r.text||'')).toLowerCase().includes(query))){const a=document.createElement('article'),h=document.createElement('h2'),p=document.createElement('p'),s=document.createElement('small');h.textContent=r.title;p.textContent=r.text||r.error||'Uncertain upload';s.textContent=`${r.status} · approximate chunk ${r.start}–${r.end}s`;a.append(h,s,p);if(r.status==='complete'){const b=document.createElement('button');b.textContent=`Listen near ${Math.floor(r.start/60)}:${String(r.start%60).padStart(2,'0')}`;b.onclick=()=>{audio.onloadedmetadata=()=>{audio.currentTime=r.start;audio.play().catch(()=>{});};audio.src=r.audio;audio.load();};a.append(b);}main.append(a);}}document.querySelector('input').oninput=render;render();
</script>"""
    output.write_text(page.replace('PAYLOAD',payload))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--preflight',action='store_true');p.add_argument('--report',action='store_true');p.add_argument('--plan',action='store_true');p.add_argument('--execute',action='store_true');p.add_argument('--approve-upload-and-charges',action='store_true');p.add_argument('--confirm-api-contract',action='store_true')
    p.add_argument('--model',choices=(MODEL,));p.add_argument('--max-cost',type=Decimal);p.add_argument('--workers',type=int,choices=(1,2),default=1);p.add_argument('--retry-uncertain',action='store_true')
    a=p.parse_args()
    if sum((a.plan,a.execute,a.report,a.preflight))>1:p.error('Choose only one of --plan, --execute, --report, --preflight')
    if a.plan:
        if a.execute:p.error('Planning and execution must be separate')
        if MANIFEST.exists():p.error('Manifest already exists; refusing to overwrite reviewed selection')
        safe_path(MANIFEST)
        m=plan(ROOT/'data/archive.sqlite3');MANIFEST.parent.mkdir(exist_ok=True);MANIFEST.write_text(json.dumps(m,indent=2));print(json.dumps({k:v for k,v in m.items() if k!='episodes'},indent=2));return
    safe_path(MANIFEST)
    m=json.loads(MANIFEST.read_text());digest=validate(m)
    if a.report:
        report(HOME,m,ROOT/'pilot/results.html');print('Exported pilot/results.html; no network calls.');return
    if a.preflight:
        preflight(m,HOME,digest,MODEL)
        print('Local preflight passed: manifest, tools, isolated paths and any saved pilot state checked. No credentials or network used. Media is not downloaded/probed until execution.');return
    if not a.execute:
        print(f"DRY RUN: {len(m['episodes'])} episodes; {m['total_seconds']} feed seconds; ${m['estimated_usd']} estimate. No credentials read or network calls.");return
    if not a.approve_upload_and_charges or not a.confirm_api_contract or not a.model or a.max_cost is None or not a.max_cost.is_finite() or a.max_cost<=0:
        p.error('Execution requires upload/charge approval, verified API contract, exact model ID, and a positive finite --max-cost')
    if any(ch in a.model for ch in '\r\n'):p.error('Invalid model ID')
    preflight(m,HOME,digest,a.model)
    # Only explicitly enabled execution accesses credentials. Never reads dotenv or key files.
    key=os.environ.get('OPENAI_API_KEY')
    if not key:p.error('OPENAI_API_KEY must be supplied by the operator; no credentials are created')
    HOME.mkdir(exist_ok=True)
    import fcntl
    with safe_path(HOME/'run.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:p.error('Another pilot process holds the lock')
        bind(HOME,digest,a.model)
        runner=Pilot(HOME,a.model,key,a.max_cost,a.retry_uncertain)
        with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
            futures=[pool.submit(runner.episode,e) for e in m['episodes']]
            for future in concurrent.futures.as_completed(futures):
                try:future.result()
                except Exception as error:
                    runner.stop.set();print(f'Pilot stopped: {safe_failure(error)}. Saved state preserved; inspect uncertain chunks before any explicit retry.');return 2
    return 0

if __name__=='__main__':raise SystemExit(main())
