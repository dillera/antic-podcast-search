#!/usr/bin/env python3
"""ANTIC local archive. Standard library only; supports Apple Silicon whisper.cpp GPU and legacy Whisper."""
import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import image_cache

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
DB = DATA / 'archive.sqlite3'
FEED = 'https://rss.libsyn.com/shows/45000/destinations/146000.xml'
LOCK = threading.Lock()
READ_ONLY = False
STATUS = {
    'running': False,
    'message': 'Ready',
    'error': None,
    'progress': None,
}
CHUNK = 300
BLANK_RE = re.compile(r'^\s*(\[BLANK_AUDIO\]|\(blank audio\)|\[silence\]|\[music\])\s*$', re.I)


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect():
    DATA.mkdir(exist_ok=True)
    c = sqlite3.connect(DB, timeout=30, factory=Connection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS episodes(id INTEGER PRIMARY KEY, guid TEXT UNIQUE NOT NULL, title TEXT, description TEXT, link TEXT, audio TEXT, duration TEXT, published TEXT);
    CREATE TABLE IF NOT EXISTS terms(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, UNIQUE(name,kind));
    CREATE TABLE IF NOT EXISTS episode_terms(episode_id INTEGER REFERENCES episodes(id), term_id INTEGER REFERENCES terms(id), PRIMARY KEY(episode_id,term_id));
    CREATE TABLE IF NOT EXISTS chunks(episode_id INTEGER REFERENCES episodes(id), model TEXT, start INTEGER, PRIMARY KEY(episode_id,model,start));
    CREATE TABLE IF NOT EXISTS segments(id INTEGER PRIMARY KEY, episode_id INTEGER REFERENCES episodes(id), model TEXT, chunk INTEGER, start REAL, end REAL, text TEXT);
    CREATE TABLE IF NOT EXISTS transcripts(episode_id INTEGER REFERENCES episodes(id), model TEXT, complete INTEGER DEFAULT 0, PRIMARY KEY(episode_id,model));
    CREATE TABLE IF NOT EXISTS batch(id INTEGER PRIMARY KEY CHECK(id=1), model TEXT, fingerprint TEXT, state TEXT, error TEXT);
    CREATE TABLE IF NOT EXISTS batch_items(episode_id INTEGER PRIMARY KEY REFERENCES episodes(id), state TEXT NOT NULL, error TEXT);
    CREATE TABLE IF NOT EXISTS queue_order(episode_id INTEGER PRIMARY KEY REFERENCES episodes(id), position INTEGER NOT NULL);
    CREATE VIRTUAL TABLE IF NOT EXISTS metadata_fts USING fts5(title,description,terms);
    CREATE VIRTUAL TABLE IF NOT EXISTS segment_fts USING fts5(text);
    ''')
    image_cache.init_schema(c)
    return c


def plain(s):
    return re.sub(r'\s+', ' ', html.unescape(re.sub('<[^>]+>', ' ', s or ''))).strip()


def fetch(url, path=None):
    if urllib.parse.urlparse(url).scheme not in ('http', 'https'):
        raise ValueError('Only public HTTP(S) feed/audio URLs are supported')
    req = urllib.request.Request(url, headers={'User-Agent': 'ANTIC-local-archive/1.0'})
    with urllib.request.urlopen(req, timeout=60) as r:
        if path:
            with open(path, 'wb') as out:
                shutil.copyfileobj(r, out)
        else:
            return r.read()


def ingest(payload):
    tree = ET.fromstring(payload)
    items = tree.findall('./channel/item')
    with connect() as c:
        for item in items:
            def field(name):
                return item.findtext(name, '').strip()

            enc = item.find('enclosure')
            audio = enc.get('url', '') if enc is not None else ''
            title = plain(field('title'))
            description = plain(field('description'))
            guid = field('guid') or audio or field('link')
            if not guid:
                guid = hashlib.sha256((title + description).encode()).hexdigest()
            old = c.execute('SELECT id,audio FROM episodes WHERE guid=?', (guid,)).fetchone()
            if old and old['audio'] != audio:
                raise ValueError('An existing episode changed audio URL; review it before reimporting to preserve timestamp integrity.')
            c.execute(
                '''INSERT INTO episodes(guid,title,description,link,audio,duration,published)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(guid) DO UPDATE SET
                     title=excluded.title,
                     description=excluded.description,
                     link=excluded.link,
                     duration=excluded.duration,
                     published=excluded.published''',
                (
                    guid,
                    title,
                    description,
                    field('link'),
                    audio,
                    field('{http://www.itunes.com/dtds/podcast-1.0.dtd}duration'),
                    field('pubDate'),
                ),
            )
            eid = c.execute('SELECT id FROM episodes WHERE guid=?', (guid,)).fetchone()[0]
            terms = [(plain(x.text), 'category') for x in item.findall('category') if x.text]
            # Preserve source labels without guessing identities from prose.
            match = re.search(r'\binterview\s+with\s+([^:;|]+)', title, re.I)
            if match:
                terms.append((match.group(1).strip(), 'guest label'))
            c.execute('DELETE FROM episode_terms WHERE episode_id=?', (eid,))
            for name, kind in terms:
                c.execute('INSERT OR IGNORE INTO terms(name,kind) VALUES(?,?)', (name, kind))
                c.execute(
                    'INSERT OR IGNORE INTO episode_terms SELECT ?,id FROM terms WHERE name=? AND kind=?',
                    (eid, name, kind),
                )
            c.execute('DELETE FROM metadata_fts WHERE rowid=?', (eid,))
            c.execute(
                'INSERT INTO metadata_fts(rowid,title,description,terms) VALUES(?,?,?,?)',
                (eid, title, description, ' '.join(x[0] for x in terms)),
            )
    return len(items)


def import_feed():
    STATUS['message'] = 'Downloading official feed…'
    payload = fetch(FEED)
    count = ingest(payload)
    (DATA / 'feed.xml').write_bytes(payload)
    STATUS['message'] = f'Imported {count} feed items. Metadata is ready to search.'


def model_backend(model):
    return 'whisper-cli' if str(model).lower().endswith('.bin') else 'whisper'


def models():
    cache = Path(os.environ.get('XDG_CACHE_HOME', str(Path.home() / '.cache'))) / 'whisper'
    found = []
    for folder in (DATA / 'models', cache):
        if folder.is_dir():
            for pattern in ('*.bin', '*.pt'):
                for p in folder.glob(pattern):
                    if p.is_file():
                        found.append(str(p))
    # Prefer fast whisper.cpp Metal GPU (.bin) models before legacy CPU (.pt) models.
    return sorted(set(found), key=lambda p: (0 if p.lower().endswith('.bin') else 1, Path(p).name.lower(), p))


def model_details():
    has_cpp = bool(shutil.which('whisper-cli'))
    has_py = bool(shutil.which('whisper'))
    details = []
    for path in models():
        backend = model_backend(path)
        is_gpu = backend == 'whisper-cli'
        details.append({
            'path': path,
            'name': Path(path).name,
            'backend': backend,
            'label': f"{Path(path).name} · {'Metal GPU (whisper.cpp)' if is_gpu else 'CPU (openai-whisper)'}",
            'available': has_cpp if is_gpu else has_py,
        })
    return details


class Paused(Exception):
    pass


def model_fingerprint(model):
    if model not in models():
        raise ValueError('Select an existing cached model; no downloads are allowed.')
    digest = hashlib.sha256()
    with open(model, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _parse_whisper_cpp_segments(payload):
    segments = []
    for item in payload.get('transcription', []):
        text = (item.get('text') or '').strip()
        if not text or BLANK_RE.match(text):
            continue
        offsets = item.get('offsets') or {}
        if 'from' in offsets and 'to' in offsets:
            a = float(offsets['from']) / 1000.0
            b = float(offsets['to']) / 1000.0
        else:
            continue
        segments.append({'start': a, 'end': b, 'text': text})
    return segments


def _run_tool(cmd, **kwargs):
    """Run an external binary via posix_spawn (avoids macOS multi-threaded fork() SIGSEGV)."""
    exe = shutil.which(cmd[0])
    if exe:
        kwargs.setdefault('executable', exe)
    kwargs.setdefault('close_fds', False)
    return subprocess.run(cmd, **kwargs)


def _run_transcriber(wav, model, work, env):
    backend = model_backend(model)
    result = work / 'chunk.json'
    result.unlink(missing_ok=True)
    log = work / 'whisper.log'
    if backend == 'whisper-cli':
        cmd = [
            'whisper-cli',
            '-m',
            model,
            '-f',
            str(wav),
            '-l',
            'en',
            '-oj',
            '-of',
            str(work / 'chunk'),
        ]
    else:
        cmd = [
            'whisper',
            str(wav),
            '--model',
            model,
            '--output_dir',
            str(work),
            '--output_format',
            'json',
            '--language',
            'en',
            '--task',
            'transcribe',
            '--fp16',
            'False',
            '--verbose',
            'False',
        ]
    with log.open('w') as output:
        proc = _run_tool(cmd, stdout=output, stderr=output, env=env)
    if proc.returncode:
        raise RuntimeError(f'{backend} failed; see data/work/whisper.log. Completed chunks are preserved.')
    payload = json.loads(result.read_text())
    if backend == 'whisper-cli':
        return _parse_whisper_cpp_segments(payload)
    return payload.get('segments', [])


def transcribe(eid, model, fingerprint=None, checkpoint=lambda: None):
    if model not in models():
        raise ValueError('No selected cached model available. No model will be downloaded.')
    backend = model_backend(model)
    if not shutil.which(backend) or not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise ValueError(f'Installed {backend}, ffmpeg and ffprobe are required')
    fingerprint = fingerprint or model_fingerprint(model)
    checkpoint()
    with connect() as c:
        ep = c.execute('SELECT * FROM episodes WHERE id=?', (eid,)).fetchone()
        if not ep or not ep['audio']:
            raise ValueError('Episode has no audio enclosure')
        done = {r[0] for r in c.execute('SELECT start FROM chunks WHERE episode_id=? AND model=?', (eid, fingerprint))}
        if c.execute('SELECT 1 FROM transcripts WHERE episode_id=? AND model=? AND complete=1', (eid, fingerprint)).fetchone():
            STATUS['message'] = 'This episode is already fully indexed with this model.'
            return
    folder = DATA / 'audio'
    folder.mkdir(exist_ok=True)
    audio = folder / f'{eid}.audio'
    if not audio.exists():
        STATUS['message'] = f'Downloading audio: {ep["title"]}'
        STATUS['progress'] = {'episode_id': eid, 'title': ep['title'], 'phase': 'downloading'}
        partial = audio.with_suffix('.partial')
        fetch(ep['audio'], partial)
        partial.replace(audio)
    checkpoint()
    probe = _run_tool(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(audio)],
        capture_output=True,
        text=True,
        check=True,
    )
    duration = float(probe.stdout)
    work = DATA / 'work'
    work.mkdir(exist_ok=True)
    chunk_starts = [s for s in range(0, int(duration) + 1, CHUNK) if s < duration]
    total_chunks = len(chunk_starts)
    completed_count = sum(1 for s in chunk_starts if s in done)
    last_rtf = None
    for start in chunk_starts:
        checkpoint()
        if start in done:
            continue
        chunk_len = min(float(CHUNK), max(0.0, duration - start))
        STATUS['progress'] = {
            'episode_id': eid,
            'title': ep['title'],
            'phase': 'transcribing',
            'backend': backend,
            'chunk_start': start,
            'duration': duration,
            'chunks_done': completed_count,
            'chunks_total': total_chunks,
            'realtime_factor': last_rtf,
        }
        speed_note = f' · {last_rtf:.1f}x realtime' if last_rtf else ''
        STATUS['message'] = (
            f'Transcribing {ep["title"]} · {start // 60}/{int(duration) // 60} min '
            f'(chunk {completed_count + 1}/{total_chunks}{speed_note})'
        )
        wav = work / 'chunk.wav'
        _run_tool(
            ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-ss', str(start), '-i', str(audio), '-t', str(CHUNK), '-ar', '16000', '-ac', '1', str(wav)],
            capture_output=True,
            check=True,
        )
        env = dict(
            os.environ,
            XDG_CACHE_HOME=str(DATA / 'cache'),
            MPLCONFIGDIR=str(DATA / 'cache' / 'matplotlib'),
            NUMBA_CACHE_DIR=str(DATA / 'cache' / 'numba'),
            TMPDIR=str(work),
        )
        t0 = time.monotonic()
        segments = _run_transcriber(wav, model, work, env)
        elapsed = max(0.01, time.monotonic() - t0)
        last_rtf = chunk_len / elapsed
        with connect() as c:
            # Replace this chunk (and any overlapping chunks from another model/chunk size) atomically.
            ids = [
                r[0]
                for r in c.execute(
                    'SELECT id FROM segments WHERE episode_id=? AND (chunk=? OR (model<>? AND start>=? AND start<?))',
                    (eid, start, fingerprint, float(start), float(start + CHUNK)),
                )
            ]
            c.executemany('DELETE FROM segment_fts WHERE rowid=?', [(i,) for i in ids])
            c.executemany('DELETE FROM segments WHERE id=?', [(i,) for i in ids])
            for s in segments:
                text = (s.get('text') or '').strip()
                if not text or BLANK_RE.match(text):
                    continue
                a, b = float(s['start']), float(s['end'])
                # Allow modest Mel-window tail overshoot (e.g. 1-3s at EOF) and clamp into the chunk.
                if a < -1.0 or b < a - 0.1 or a > chunk_len + 5.0 or b > CHUNK + 30.0:
                    raise ValueError('Invalid Whisper segment timestamps')
                a = max(0.0, min(a, chunk_len))
                b = max(a, min(b, chunk_len))
                cur = c.execute(
                    'INSERT INTO segments(episode_id,model,chunk,start,end,text) VALUES(?,?,?,?,?,?)',
                    (eid, fingerprint, start, start + a, min(start + b, duration), text),
                )
                c.execute('INSERT INTO segment_fts(rowid,text) VALUES(?,?)', (cur.lastrowid, text))
            c.execute(
                'DELETE FROM chunks WHERE episode_id=? AND (start=? OR (model<>? AND start>=? AND start<?))',
                (eid, start, fingerprint, start, start + CHUNK),
            )
            c.execute('INSERT INTO chunks VALUES(?,?,?)', (eid, fingerprint, start))
            c.execute('UPDATE transcripts SET complete=0 WHERE episode_id=?', (eid,))
            c.execute('INSERT OR REPLACE INTO transcripts VALUES(?,?,0)', (eid, fingerprint))
        completed_count += 1
        wav.unlink(missing_ok=True)
        (work / 'chunk.json').unlink(missing_ok=True)
    with connect() as c:
        c.execute('INSERT OR REPLACE INTO transcripts VALUES(?,?,1)', (eid, fingerprint))
    STATUS['progress'] = {
        'episode_id': eid,
        'title': ep['title'],
        'phase': 'complete',
        'backend': backend,
        'chunk_start': int(duration),
        'duration': duration,
        'chunks_done': total_chunks,
        'chunks_total': total_chunks,
        'realtime_factor': last_rtf,
    }
    STATUS['message'] = f'Transcription complete: {ep["title"]}'


def batch_status():
    with connect() as c:
        row = c.execute('SELECT * FROM batch WHERE id=1').fetchone()
        if not row:
            return None
        counts = {r['state']: r['n'] for r in c.execute('SELECT state,count(*) n FROM batch_items GROUP BY state')}
        current = c.execute(
            "SELECT e.id,e.title FROM batch_items b JOIN episodes e ON e.id=b.episode_id "
            "WHERE b.state IN ('active','error') ORDER BY CASE b.state WHEN 'active' THEN 0 ELSE 1 END, e.id LIMIT 1"
        ).fetchone()
        queue_rows = c.execute(
            """SELECT e.id, e.title, e.duration, b.state, b.error,
                      COALESCE(q.position, 1000000000) AS position,
                      (SELECT count(*) FROM chunks ch WHERE ch.episode_id=e.id AND ch.model=?) AS chunks_done
               FROM batch_items b
               JOIN episodes e ON e.id=b.episode_id
               LEFT JOIN queue_order q ON q.episode_id=b.episode_id
               WHERE b.state IN ('active','error','pending')
               ORDER BY CASE b.state WHEN 'active' THEN 0 WHEN 'error' THEN 1 ELSE 2 END,
                        COALESCE(q.position, 1000000000), e.id
               LIMIT 40""",
            (row['fingerprint'],),
        ).fetchall()
        return {
            **dict(row),
            'model_name': Path(row['model']).name if row['model'] else '',
            'backend': model_backend(row['model']) if row['model'] else '',
            'counts': counts,
            'total': sum(counts.values()),
            'current': dict(current) if current else None,
            'items': [dict(r) for r in queue_rows],
        }


def recover_batch():
    # Called once on server startup; never launches work automatically.
    with connect() as c:
        c.execute("UPDATE batch SET state='paused' WHERE state IN ('running','pausing')")
        c.execute("UPDATE batch_items SET state='pending' WHERE state='active'")


def pause_batch():
    with connect() as c:
        c.execute("UPDATE batch SET state='pausing' WHERE state='running'")


def reset_batch():
    if STATUS['running']:
        raise ValueError('Pause or wait for the active task to finish before clearing the queue.')
    with connect() as c:
        c.execute('DELETE FROM queue_order')
        c.execute('DELETE FROM batch_items')
        c.execute('DELETE FROM batch')
    STATUS.update(error=None, progress=None, message='Transcription queue cleared.')


def queue_add(episode_ids, model=None, front=False):
    if not episode_ids:
        raise ValueError('Select at least one episode to queue.')
    with connect() as c:
        existing = c.execute('SELECT * FROM batch WHERE id=1').fetchone()
        if existing and existing['state'] != 'complete':
            chosen_model = existing['model']
            fingerprint = existing['fingerprint']
            if model and model != chosen_model:
                if existing['state'] in ('running', 'pausing'):
                    raise ValueError('Cannot change queue model while running; pause and reset the queue first.')
        else:
            if not model:
                avail = models()
                if not avail:
                    raise ValueError('Select an existing cached model; no downloads are allowed.')
                model = avail[0]
            fingerprint = model_fingerprint(model)
            chosen_model = model
            c.execute('DELETE FROM queue_order')
            c.execute('DELETE FROM batch_items')
            c.execute("INSERT OR REPLACE INTO batch VALUES(1,?,?,'paused',NULL)", (chosen_model, fingerprint))

        minmax = c.execute('SELECT MIN(position), MAX(position) FROM queue_order').fetchone()
        min_pos = minmax[0] if minmax[0] is not None else 0
        max_pos = minmax[1] if minmax[1] is not None else 0

        added = 0
        for raw_id in episode_ids:
            eid = int(raw_id)
            ep = c.execute('SELECT id, audio FROM episodes WHERE id=?', (eid,)).fetchone()
            if not ep:
                continue
            item = c.execute('SELECT state FROM batch_items WHERE episode_id=?', (eid,)).fetchone()
            if item and item['state'] == 'active':
                continue
            state = 'pending' if ep['audio'] else 'skipped'
            c.execute('INSERT OR REPLACE INTO batch_items VALUES(?,?,NULL)', (eid, state))
            if state == 'pending':
                if front:
                    min_pos -= 1
                    pos = min_pos
                else:
                    max_pos += 1
                    pos = max_pos
                c.execute('INSERT OR REPLACE INTO queue_order VALUES(?,?)', (eid, pos))
                added += 1
        # If the batch was marked complete, move it back to paused so user can resume/start it.
        c.execute("UPDATE batch SET state='paused', error=NULL WHERE id=1 AND state='complete'")
    return {'added': added, 'batch': batch_status()}


def queue_prioritize(eid):
    eid = int(eid)
    with connect() as c:
        row = c.execute('SELECT state FROM batch_items WHERE episode_id=?', (eid,)).fetchone()
        if not row:
            raise ValueError('Episode is not in the transcription queue.')
        if row['state'] == 'active':
            return batch_status()
        if row['state'] in ('error', 'complete'):
            c.execute("UPDATE batch_items SET state='pending', error=NULL WHERE episode_id=?", (eid,))
        min_pos = c.execute('SELECT MIN(position) FROM queue_order').fetchone()[0]
        new_pos = (min_pos - 1) if min_pos is not None else 0
        c.execute('INSERT OR REPLACE INTO queue_order VALUES(?,?)', (eid, new_pos))
    return batch_status()


def queue_remove(eid):
    eid = int(eid)
    with connect() as c:
        row = c.execute('SELECT state FROM batch_items WHERE episode_id=?', (eid,)).fetchone()
        if not row:
            return batch_status()
        if row['state'] == 'active':
            raise ValueError('Cannot remove the currently active episode; pause the queue first.')
        c.execute('DELETE FROM batch_items WHERE episode_id=?', (eid,))
        c.execute('DELETE FROM queue_order WHERE episode_id=?', (eid,))
        remaining = c.execute("SELECT count(*) FROM batch_items WHERE state IN ('pending','active','error')").fetchone()[0]
        if remaining == 0:
            c.execute("UPDATE batch SET state='complete', error=NULL WHERE id=1 AND state<>'running'")
    return batch_status()


def queue_retry(eid=None):
    with connect() as c:
        if eid is not None:
            c.execute("UPDATE batch_items SET state='pending', error=NULL WHERE episode_id=? AND state='error'", (int(eid),))
        else:
            c.execute("UPDATE batch_items SET state='pending', error=NULL WHERE state='error'")
        if not c.execute("SELECT 1 FROM batch_items WHERE state='error'").fetchone():
            c.execute("UPDATE batch SET state='paused', error=NULL WHERE id=1 AND state='error'")
    return batch_status()


def batch_checkpoint():
    with connect() as c:
        row = c.execute('SELECT state FROM batch WHERE id=1').fetchone()
    if not row or row[0] != 'running':
        raise Paused()


def run_batch(model=None, resume=False, skip_any_complete=False):
    try:
        if resume:
            saved = batch_status()
            if not saved or saved['state'] not in ('paused', 'error'):
                raise ValueError('No paused batch to resume')
            model = saved['model']
            fingerprint = model_fingerprint(model)
            if fingerprint != saved['fingerprint']:
                raise ValueError('The saved model changed. Restore it before resuming.')
            backend = model_backend(model)
            if not all(shutil.which(x) for x in (backend, 'ffmpeg', 'ffprobe')):
                raise ValueError(f'Installed {backend}, ffmpeg and ffprobe are required')
            with connect() as c:
                c.execute("UPDATE batch_items SET state='pending',error=NULL WHERE state IN ('active','error')")
                c.execute(
                    "UPDATE batch_items SET state='pending' WHERE state='complete' "
                    "AND NOT EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=batch_items.episode_id AND t.model=? AND t.complete=1)",
                    (fingerprint,),
                )
                c.execute("UPDATE batch SET state='running',error=NULL WHERE id=1")
        else:
            saved = batch_status()
            if saved and saved['state'] != 'complete':
                raise ValueError('Resume or reset the existing batch before starting another')
            fingerprint = model_fingerprint(model)
            backend = model_backend(model)
            if not all(shutil.which(x) for x in (backend, 'ffmpeg', 'ffprobe')):
                raise ValueError(f'Installed {backend}, ffmpeg and ffprobe are required')
            with connect() as c:
                c.execute('DELETE FROM queue_order')
                c.execute('DELETE FROM batch_items')
                c.execute("INSERT OR REPLACE INTO batch VALUES(1,?,?,'running',NULL)", (model, fingerprint))
                if skip_any_complete:
                    c.execute(
                        """INSERT INTO batch_items
                           SELECT e.id,
                                  CASE
                                    WHEN e.audio='' THEN 'skipped'
                                    WHEN EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=e.id AND t.complete=1) THEN 'complete'
                                    ELSE 'pending'
                                  END,
                                  NULL
                           FROM episodes e"""
                    )
                else:
                    c.execute(
                        """INSERT INTO batch_items
                           SELECT e.id,
                                  CASE
                                    WHEN e.audio='' THEN 'skipped'
                                    WHEN EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=e.id AND t.model=? AND t.complete=1) THEN 'complete'
                                    ELSE 'pending'
                                  END,
                                  NULL
                           FROM episodes e""",
                        (fingerprint,),
                    )
        while True:
            batch_checkpoint()
            with connect() as c:
                item = c.execute(
                    """SELECT b.episode_id
                       FROM batch_items b
                       LEFT JOIN queue_order q ON q.episode_id=b.episode_id
                       WHERE b.state='pending'
                       ORDER BY COALESCE(q.position, 1000000000), b.episode_id
                       LIMIT 1"""
                ).fetchone()
                if not item:
                    c.execute("UPDATE batch SET state='complete',error=NULL WHERE id=1")
                    STATUS['progress'] = None
                    STATUS['message'] = 'Batch complete. All queued episodes are indexed.'
                    return
                eid = item[0]
                c.execute("UPDATE batch_items SET state='active' WHERE episode_id=?", (eid,))
            transcribe(eid, model, fingerprint=fingerprint, checkpoint=batch_checkpoint)
            with connect() as c:
                c.execute("UPDATE batch_items SET state='complete',error=NULL WHERE episode_id=?", (eid,))
                c.execute('DELETE FROM queue_order WHERE episode_id=?', (eid,))
    except Paused:
        with connect() as c:
            c.execute("UPDATE batch SET state='paused' WHERE id=1")
            c.execute("UPDATE batch_items SET state='pending' WHERE state='active'")
        STATUS['progress'] = None
        STATUS['message'] = 'Batch paused. Resume explicitly when ready.'
    except Exception as e:
        with connect() as c:
            c.execute("UPDATE batch SET state='error',error=? WHERE id=1", (str(e),))
            c.execute("UPDATE batch_items SET state='error',error=? WHERE state='active'", (str(e),))
        raise


def _episode_index_map(c):
    status_map = {}
    for r in c.execute(
        """SELECT episode_id,
                  MAX(complete) AS is_complete,
                  GROUP_CONCAT(model) AS models
           FROM transcripts GROUP BY episode_id"""
    ):
        status_map[r['episode_id']] = ('complete' if r['is_complete'] else 'partial', r['models'] or '')
    return status_map


def _queue_state_map(c):
    return {r['episode_id']: r['state'] for r in c.execute('SELECT episode_id, state FROM batch_items')}


def _enrich_rows(rows, idx_map, q_map):
    audio_dir = DATA / 'audio'
    out = []
    for r in rows:
        d = dict(r)
        eid = d['id']
        idx_state, idx_models = idx_map.get(eid, ('none', ''))
        d['indexed'] = idx_state
        d['indexed_models'] = idx_models
        d['queue_state'] = q_map.get(eid)
        src_model = d.get('source_model') or ''
        d['approx'] = src_model.startswith('openai:')
        d['local_audio'] = (audio_dir / f'{eid}.audio').is_file()
        out.append(d)
    return out


def search(q, mode='all'):
    with connect() as c:
        idx_map = _episode_index_map(c)
        q_map = _queue_state_map(c)
        if not q.strip():
            if mode == 'indexed':
                rows = c.execute(
                    """SELECT e.*, NULL AS start, e.description AS text, 'metadata' AS kind, '' AS source_model
                       FROM episodes e
                       WHERE EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=e.id)
                       ORDER BY e.id LIMIT 100"""
                ).fetchall()
            else:
                rows = c.execute(
                    'SELECT *, NULL AS start, description AS text, "metadata" AS kind, "" AS source_model FROM episodes ORDER BY id LIMIT 100'
                ).fetchall()
            return _enrich_rows(rows, idx_map, q_map)

        tokens = re.findall(r'\w+', q)
        if not tokens:
            return []
        query = ' AND '.join('"' + t + '"' for t in tokens)
        rows = []
        if mode in ('all', 'transcript', 'indexed'):
            rows += c.execute(
                '''SELECT e.*, s.start, s.end, s.text, 'transcript' AS kind, s.model AS source_model
                   FROM segment_fts f
                   JOIN segments s ON s.id=f.rowid
                   JOIN episodes e ON e.id=s.episode_id
                   WHERE segment_fts MATCH ?
                   ORDER BY rank LIMIT 100''',
                (query,),
            ).fetchall()
        if mode in ('all', 'metadata'):
            rows += c.execute(
                '''SELECT e.*, NULL AS start, NULL AS end, e.description AS text, 'metadata' AS kind, '' AS source_model
                   FROM metadata_fts f
                   JOIN episodes e ON e.id=f.rowid
                   WHERE metadata_fts MATCH ?
                   ORDER BY rank LIMIT 100''',
                (query,),
            ).fetchall()
        return _enrich_rows(rows, idx_map, q_map)


_FEED_INDEX_CACHE = {'path': None, 'mtime': None, 'data': None}
_REF_JSON_CACHE = {'path': None, 'mtime': None, 'data': None}

FEATURED_TOPICS = [
    ('FujiNet', 'hardware'),
    ('Atari 800', 'hardware'),
    ('800XL', 'hardware'),
    ('POKEY', 'hardware'),
    ('Star Raiders', 'game'),
    ('APX', 'game'),
    ('De Re Atari', 'topic'),
    ('BASIC', 'game'),
    ('SpartaDOS', 'game'),
    ('M.U.L.E.', 'game'),
    ('BBS', 'topic'),
    ('SIO', 'hardware'),
]

HARDWARE_RE = re.compile(
    r'\b(fujinet|800xl|130xe|600xl|1200xl|atari\s*800|atari\s*400|atari\s*5200|xegs|1050|810|xf551|1090xl|sio|pokey|gtia|ctia|antic\s+chip|amy\s+chip|chip|hardware|disk\s+drive|floppy|modem|printer|keyboard|cartridge|fpga|dongle|midi|robotics|avr|esp32|u1mb|ultimate1mb|side\s*[23])\b',
    re.I,
)
GAME_RE = re.compile(
    r'\b(star\s+raiders|m\.?u\.?l\.?e\.?|pitfall|frogger|jumpman|montezuma|tempest|galaga|jawbreaker|gyruss|demon\s+attack|atlantis|basic|fastbasic|turbo-?basic|spartados|sdx|apx|dos|speedscript|visicalc|logo|action!|game|games|software|demo|demoscene|emulator|emulation|bbs|programmer|programming)\b',
    re.I,
)


class _HrefExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            for k, v in attrs:
                if k == 'href' and v:
                    self.links.append(v.strip())


def _feed_visual_index():
    feed_path = DATA / 'feed.xml'
    if not feed_path.is_file():
        return {'show_icon': '', 'artwork': {}, 'wiki': {}, 'links': {}}
    mtime = feed_path.stat().st_mtime
    if _FEED_INDEX_CACHE['path'] == str(feed_path) and _FEED_INDEX_CACHE['mtime'] == mtime and _FEED_INDEX_CACHE['data']:
        return _FEED_INDEX_CACHE['data']
    itunes_img = '{http://www.itunes.com/dtds/podcast-1.0.dtd}image'
    content_enc = '{http://purl.org/rss/1.0/modules/content/}encoded'
    result = {'show_icon': '', 'artwork': {}, 'wiki': {}, 'links': {}}
    try:
        tree = ET.fromstring(feed_path.read_bytes())
        channel = tree.find('channel')
        if channel is not None:
            ch_img = channel.find(itunes_img)
            if ch_img is not None and ch_img.get('href') and image_cache.is_safe_public_url(ch_img.get('href')):
                result['show_icon'] = ch_img.get('href').strip()
            for item in channel.findall('item'):
                guid = (item.findtext('guid') or '').strip()
                if not guid:
                    continue
                img = item.find(itunes_img)
                if img is not None:
                    href = (img.get('href') or '').strip()
                    if image_cache.is_safe_public_url(href):
                        result['artwork'][guid] = href
                raw_desc = (item.findtext('description') or '') + ' ' + (item.findtext(content_enc) or '')
                parser = _HrefExtractor()
                try:
                    parser.feed(raw_desc)
                except Exception:
                    pass
                bare = re.findall(r'https?://[^\s"\'<>()]+', raw_desc)
                all_urls = []
                seen = set()
                for u in parser.links + bare:
                    u = u.rstrip('.,;:)')
                    if u in seen or not image_cache.is_safe_public_url(u):
                        continue
                    seen.add(u)
                    all_urls.append(u)
                    parsed = urllib.parse.urlsplit(u)
                    if parsed.hostname and parsed.hostname.endswith('.wikipedia.org') and parsed.path.startswith('/wiki/'):
                        title = urllib.parse.unquote(parsed.path[6:]).strip()
                        if title and ':' not in title:
                            result['wiki'].setdefault(guid, []).append(u)
                if all_urls:
                    result['links'][guid] = all_urls
    except Exception:
        pass
    _FEED_INDEX_CACHE.update(path=str(feed_path), mtime=mtime, data=result)
    return result


def _reference_json_cache():
    ref_path = DATA / 'reference-images.json'
    if not ref_path.is_file():
        return {}
    mtime = ref_path.stat().st_mtime
    if _REF_JSON_CACHE['path'] == str(ref_path) and _REF_JSON_CACHE['mtime'] == mtime and _REF_JSON_CACHE['data'] is not None:
        return _REF_JSON_CACHE['data']
    try:
        data = json.loads(ref_path.read_text())
    except Exception:
        data = {}
    _REF_JSON_CACHE.update(path=str(ref_path), mtime=mtime, data=data)
    return data


def extract_blurb(text, tokens, max_len=115):
    """Return a clean short snippet centered directly around the first matched query token."""
    clean = re.sub(r'\s+', ' ', (text or '')).strip()
    if not clean:
        return ''
    if not tokens:
        return clean[:max_len].rstrip() + ('…' if len(clean) > max_len else '')

    idx = -1
    match_len = 0
    phrase = ' '.join(tokens)
    if len(tokens) > 1:
        m = re.search(re.escape(phrase), clean, re.I)
        if m:
            idx, match_len = m.start(), m.end() - m.start()
    if idx == -1:
        ordered = sorted(set(tokens), key=len, reverse=True)
        pat = re.compile(r'\b(?:' + '|'.join(re.escape(t) for t in ordered) + r')\w*', re.I)
        m = pat.search(clean)
        if m:
            idx, match_len = m.start(), m.end() - m.start()
    if idx == -1:
        return clean[:max_len].rstrip() + ('…' if len(clean) > max_len else '')

    half = max(18, (max_len - match_len) // 2)
    start = max(0, idx - half)
    end = min(len(clean), idx + match_len + half)
    if start > 0:
        sp = clean.find(' ', start, idx)
        if sp != -1 and sp < idx:
            start = sp + 1
    if end < len(clean):
        sp = clean.rfind(' ', idx + match_len, end)
        if sp != -1 and sp > idx + match_len:
            end = sp
    prefix = '…' if start > 0 else ''
    suffix = '…' if end < len(clean) else ''
    return f'{prefix}{clean[start:end].strip()}{suffix}'


def classify_episode(title, description=''):
    """Extract (entity_type, subject_name, short_title) from an episode title."""
    t = (title or '').strip()
    # Interview pattern: "ANTIC Interview 470 - Wendy Gorski, Newsbytes News Network"
    m = re.match(
        r'^ANTIC\s+Interview\s+(\d+)\s*[-–:]\s*(?:The\s+Atari\s+8-?bit\s+Podcast\s*[-–:]\s*)?(?:Atari\s+at\s+the\s+Science\s+Fair\s*[-–:]\s*)?(.+)$',
        t,
        re.I,
    )
    if m:
        num, rest = m.group(1), m.group(2).strip()
        name_part = re.split(r'[,:–—]| - |\bof\b|\bdiscusses\b', rest, maxsplit=1)[0].strip()
        # Clean leading "Special Guest" or similar
        name_part = re.sub(r'^(?:special\s+guest|interview\s+with)\s+', '', name_part, flags=re.I).strip()
        short = f'Int #{num} · {name_part}' if name_part else f'Interview #{num}'
        return 'person', name_part, short

    # Special Episode or Guest in regular episode title
    m_ep = re.match(r'^ANTIC\s+(?:The\s+Atari\s+8-?bit\s+Podcast\s+)?Episode\s+(\d+)\s*[-–:]?\s*(.*)$', t, re.I)
    short_title = t[:42] + ('…' if len(t) > 42 else '')
    ep_body = t
    if m_ep:
        num, ep_body = m_ep.group(1), m_ep.group(2).strip()
        short_title = f'Ep {num} · {ep_body[:30]}' + ('…' if len(ep_body) > 30 else '') if ep_body else f'Ep {num}'

    guest_m = re.search(r'\b(?:special\s+guest|with|by)\s+([A-Z][a-z]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-z]+)', ep_body)
    if guest_m:
        return 'person', guest_m.group(1).strip(), short_title

    hw_m = HARDWARE_RE.search(ep_body)
    if hw_m:
        return 'hardware', hw_m.group(0).strip(), short_title
    gm_m = GAME_RE.search(ep_body)
    if gm_m:
        return 'game', gm_m.group(0).strip(), short_title
    return 'episode', '', short_title


def classify_query(q):
    s = (q or '').strip()
    if HARDWARE_RE.search(s):
        return 'hardware'
    if GAME_RE.search(s):
        return 'game'
    words = s.split()
    if 2 <= len(words) <= 3 and all(re.match(r'^[A-Za-z][a-zA-Z.\'-]*$', w) for w in words):
        return 'person'
    return 'topic'


def _episode_image_descriptor(conn, feed_idx, ep_id, guid, entity_type, subject_name):
    artwork_url = feed_idx['artwork'].get(guid, '')
    wiki_urls = feed_idx['wiki'].get(guid, [])
    wiki_url = wiki_urls[0] if wiki_urls else ''
    if artwork_url:
        key = image_cache.make_cache_key('artwork', artwork_url)
        cached = image_cache.get_cached_entry(conn, DATA, key)
        if cached and cached['status'] == 'ready':
            return {**cached, 'resolve': False}
        return {'status': 'pending', 'cache_key': key, 'resolve': True, 'kind': 'artwork', 'episode_id': ep_id}
    if wiki_url:
        key = image_cache.make_cache_key('wiki', wiki_url)
        cached = image_cache.get_cached_entry(conn, DATA, key)
        if cached:
            return {**cached, 'resolve': False}
        return {'status': 'pending', 'cache_key': key, 'resolve': True, 'kind': 'wiki', 'episode_id': ep_id}
    if entity_type in ('person', 'hardware', 'game') and subject_name and len(subject_name) >= 3:
        key = image_cache.make_cache_key(entity_type, subject_name)
        cached = image_cache.get_cached_entry(conn, DATA, key)
        if cached:
            return {**cached, 'resolve': False}
        return {'status': 'pending', 'cache_key': key, 'resolve': True, 'kind': entity_type, 'episode_id': ep_id, 'q': subject_name}
    return {'status': 'icon', 'cache_key': '', 'resolve': False}


def _topic_image_descriptor(conn, kind, query, direct_url=''):
    canonical = direct_url or query
    ckind = 'artwork' if direct_url else kind
    key = image_cache.make_cache_key(ckind, canonical)
    cached = image_cache.get_cached_entry(conn, DATA, key)
    if cached:
        return {**cached, 'resolve': False}
    return {'status': 'pending', 'cache_key': key, 'resolve': True, 'kind': ckind, 'q': query}


def resolve_node_image(kind='topic', query='', episode_id=None, allow_network=True):
    """Safely resolve & cache an image for a graph node using only trusted local metadata/public APIs."""
    feed_idx = _feed_visual_index()
    ref_cache = _reference_json_cache()
    kind = (kind or 'topic').strip().lower()
    query = (query or '').strip()[:140]

    direct_url = ''
    wiki_url = ''
    show_note_urls = []

    if episode_id is not None:
        with connect() as c:
            ep = c.execute('SELECT id, guid, title, description FROM episodes WHERE id=?', (int(episode_id),)).fetchone()
        if not ep:
            return {'status': 'miss', 'cache_key': '', 'cached': False}
        guid = ep['guid']
        artwork_url = feed_idx['artwork'].get(guid, '')
        wiki_urls = feed_idx['wiki'].get(guid, [])
        entity_type, subject_name, _ = classify_episode(ep['title'], ep['description'])
        if artwork_url:
            kind = 'artwork'
            direct_url = artwork_url
            query = ep['title']
        elif wiki_urls:
            kind = 'wiki'
            wiki_url = wiki_urls[0]
            query = subject_name or ep['title']
        elif entity_type in ('person', 'hardware', 'game') and subject_name:
            kind = entity_type
            query = subject_name
            show_note_urls = list(feed_idx['links'].get(guid, []))
        else:
            return {'status': 'miss', 'cache_key': '', 'cached': False}
    elif kind == 'show':
        if feed_idx['show_icon']:
            kind = 'artwork'
            direct_url = feed_idx['show_icon']
            query = 'ANTIC The Atari 8-bit Podcast'
        else:
            return {'status': 'miss', 'cache_key': '', 'cached': False}
    else:
        # Collect show-note URLs from matching episodes so objects like FujiNet find fujinet.online automatically!
        tokens = re.findall(r'\w+', query)
        if tokens:
            fts_q = ' AND '.join('"' + t + '"' for t in tokens)
            try:
                with connect() as c:
                    guids = [
                        r[0]
                        for r in c.execute(
                            '''SELECT e.guid FROM metadata_fts f
                               JOIN episodes e ON e.id=f.rowid
                               WHERE metadata_fts MATCH ?
                               ORDER BY rank LIMIT 20''',
                            (fts_q,),
                        )
                    ]
                for g in guids:
                    show_note_urls.extend(feed_idx['links'].get(g, []))
            except Exception:
                pass

    return image_cache.resolve_and_cache(
        connect,
        DATA,
        kind=kind,
        query=query,
        direct_url=direct_url,
        wiki_url=wiki_url,
        show_note_urls=show_note_urls,
        reference_cache=ref_cache,
        allow_network=allow_network,
    )


def graph_search(q, mode='all'):
    """Return a structured node-and-edge graph for visual search or archive exploration."""
    feed_idx = _feed_visual_index()
    q_clean = (q or '').strip()

    with connect() as c:
        idx_map = _episode_index_map(c)
        q_map = _queue_state_map(c)
        audio_dir = DATA / 'audio'
        img_stats = image_cache.cache_stats(connect, DATA)

        if not q_clean:
            # Explore constellation: ANTIC hub -> top Atari topics + spotlight episodes
            hub = {
                'id': 'hub',
                'type': 'hub',
                'label': 'ANTIC Archive',
                'subtitle': 'Click any topic bubble to map mentions, or click an episode to play',
                'entity_type': 'show',
                'image': _topic_image_descriptor(c, 'show', 'ANTIC Archive', direct_url=feed_idx['show_icon']),
            }
            if feed_idx['show_icon'] and hub['image'].get('resolve'):
                hub['image']['kind'] = 'show'

            nodes = []
            edges = []
            for topic_name, topic_kind in FEATURED_TOPICS:
                tokens = re.findall(r'\w+', topic_name)
                fts_q = ' AND '.join('"' + t + '"' for t in tokens)
                meta_cnt = c.execute('SELECT count(*) FROM metadata_fts WHERE metadata_fts MATCH ?', (fts_q,)).fetchone()[0]
                seg_cnt = c.execute('SELECT count(*) FROM segment_fts WHERE segment_fts MATCH ?', (fts_q,)).fetchone()[0]
                total = meta_cnt + seg_cnt
                if total == 0:
                    continue
                nid = 'topic-' + re.sub(r'[^a-z0-9]+', '-', topic_name.lower()).strip('-')
                nodes.append({
                    'id': nid,
                    'type': 'topic',
                    'label': topic_name,
                    'query': topic_name,
                    'entity_type': topic_kind,
                    'mention_count': total,
                    'spoken_count': seg_cnt,
                    'blurb': f'{total} mentions ({seg_cnt} spoken clips)' if seg_cnt else f'{total} episode mentions',
                    'image': _topic_image_descriptor(c, topic_kind, topic_name),
                })
                edges.append({
                    'source': 'hub',
                    'target': nid,
                    'kind': 'topic',
                    'weight': min(10, max(1, total // 5)),
                })

            # Add spotlight episodes (indexed first, then recent interviews/episodes)
            if mode == 'indexed':
                spot_rows = c.execute(
                    '''SELECT e.* FROM episodes e
                       WHERE EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=e.id)
                       ORDER BY e.id LIMIT 18'''
                ).fetchall()
            else:
                spot_rows = c.execute(
                    '''SELECT e.* FROM episodes e
                       ORDER BY CASE WHEN EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id=e.id) THEN 0 ELSE 1 END,
                                e.id
                       LIMIT 14'''
                ).fetchall()
            for r in spot_rows:
                ep = dict(r)
                eid = ep['id']
                etype, subj, short = classify_episode(ep['title'], ep['description'])
                idx_state, _ = idx_map.get(eid, ('none', ''))
                nid = f'ep-{eid}'
                nodes.append({
                    'id': nid,
                    'type': 'episode',
                    'episode_id': eid,
                    'guid': ep['guid'],
                    'title': ep['title'],
                    'label': short,
                    'subject_name': subj,
                    'entity_type': etype,
                    'published': ep['published'],
                    'duration': ep['duration'],
                    'audio': ep['audio'],
                    'local_audio': (audio_dir / f'{eid}.audio').is_file(),
                    'link': ep['link'],
                    'indexed': idx_state,
                    'queue_state': q_map.get(eid),
                    'start': None,
                    'approx': False,
                    'kind': 'metadata',
                    'spoken_count': 0,
                    'mention_count': 1,
                    'blurb': extract_blurb(ep['description'], [], max_len=95),
                    'full_text': ep['description'][:600],
                    'mentions': [],
                    'image': _episode_image_descriptor(c, feed_idx, eid, ep['guid'], etype, subj),
                })
                edges.append({
                    'source': 'hub',
                    'target': nid,
                    'kind': 'spotlight',
                    'weight': 2 if idx_state != 'none' else 1,
                })

            return {
                'query': '',
                'mode': mode,
                'hub': hub,
                'nodes': nodes,
                'edges': edges,
                'pivots': [t for t, _ in FEATURED_TOPICS[:10]],
                'stats': {
                    'episodes': len([n for n in nodes if n['type'] == 'episode']),
                    'topics': len([n for n in nodes if n['type'] == 'topic']),
                    'spoken_mentions': 0,
                    'total_mentions': 0,
                    'cached_images': img_stats['ready'],
                },
            }

        tokens = re.findall(r'\w+', q_clean)
        if not tokens:
            return {
                'query': q_clean,
                'mode': mode,
                'hub': {'id': 'hub', 'type': 'hub', 'label': q_clean, 'entity_type': 'topic', 'image': {'status': 'icon'}},
                'nodes': [],
                'edges': [],
                'pivots': [],
                'stats': {'episodes': 0, 'spoken_mentions': 0, 'total_mentions': 0, 'cached_images': img_stats['ready']},
            }

        fts_query = ' AND '.join('"' + t + '"' for t in tokens)
        seg_rows = []
        meta_rows = []
        if mode in ('all', 'transcript', 'indexed'):
            seg_rows = c.execute(
                '''SELECT e.*, s.id AS seg_id, s.start, s.end, s.text, s.model AS source_model
                   FROM segment_fts f
                   JOIN segments s ON s.id=f.rowid
                   JOIN episodes e ON e.id=s.episode_id
                   WHERE segment_fts MATCH ?
                   ORDER BY e.id, s.start LIMIT 150''',
                (fts_query,),
            ).fetchall()
        if mode in ('all', 'metadata'):
            meta_rows = c.execute(
                '''SELECT e.*
                   FROM metadata_fts f
                   JOIN episodes e ON e.id=f.rowid
                   WHERE metadata_fts MATCH ?
                   ORDER BY rank LIMIT 100''',
                (fts_query,),
            ).fetchall()

        ep_map = {}
        ep_order = []

        def ensure_ep(row):
            eid = row['id']
            if eid not in ep_map:
                ep = dict(row)
                etype, subj, short = classify_episode(ep['title'], ep['description'])
                idx_state, _ = idx_map.get(eid, ('none', ''))
                ep_map[eid] = {
                    'episode_id': eid,
                    'guid': ep['guid'],
                    'title': ep['title'],
                    'label': short,
                    'subject_name': subj,
                    'entity_type': etype,
                    'published': ep['published'],
                    'duration': ep['duration'],
                    'audio': ep['audio'],
                    'local_audio': (audio_dir / f'{eid}.audio').is_file(),
                    'link': ep['link'],
                    'indexed': idx_state,
                    'queue_state': q_map.get(eid),
                    'description': ep['description'] or '',
                    'has_metadata_hit': False,
                    'mentions': [],
                    'image': _episode_image_descriptor(c, feed_idx, eid, ep['guid'], etype, subj),
                }
                ep_order.append(eid)
            return ep_map[eid]

        for r in seg_rows:
            entry = ensure_ep(r)
            src_model = r['source_model'] or ''
            entry['mentions'].append({
                'seg_id': r['seg_id'],
                'start': float(r['start']),
                'end': float(r['end']) if r['end'] is not None else None,
                'approx': src_model.startswith('openai:'),
                'text': r['text'],
                'blurb': extract_blurb(r['text'], tokens, max_len=88),
            })

        for r in meta_rows:
            entry = ensure_ep(r)
            entry['has_metadata_hit'] = True

        # Order episodes: spoken transcript hits first (by spoken hit count desc), then metadata matches in FTS rank order
        ep_order.sort(key=lambda eid: (0 if ep_map[eid]['mentions'] else 1, -len(ep_map[eid]['mentions'])))

        nodes = []
        edges = []
        pivot_counts = {}
        q_low = q_clean.lower()

        for eid in ep_order:
            ep = ep_map[eid]
            mentions = ep['mentions']
            spoken_cnt = len(mentions)
            total_cnt = spoken_cnt + (1 if ep['has_metadata_hit'] else 0)
            ep_node_id = f'ep-{eid}'

            if mentions:
                primary_blurb = mentions[0]['blurb']
                primary_start = mentions[0]['start']
                primary_approx = mentions[0]['approx']
                primary_kind = 'transcript'
                primary_text = mentions[0]['text']
                primary_seg_id = mentions[0]['seg_id']
            else:
                # Prefer title mention if description doesn't contain query, otherwise centered description blurb
                desc_blurb = extract_blurb(ep['description'], tokens, max_len=88)
                if not any(tok.lower() in desc_blurb.lower() for tok in tokens):
                    desc_blurb = extract_blurb(ep['title'] + ' — ' + ep['description'], tokens, max_len=88)
                primary_blurb = desc_blurb
                primary_start = None
                primary_approx = False
                primary_kind = 'metadata'
                primary_text = ep['description'][:600]
                primary_seg_id = None

            nodes.append({
                'id': ep_node_id,
                'type': 'episode',
                'episode_id': eid,
                'seg_id': primary_seg_id,
                'guid': ep['guid'],
                'title': ep['title'],
                'label': ep['label'],
                'subject_name': ep['subject_name'],
                'entity_type': ep['entity_type'],
                'published': ep['published'],
                'duration': ep['duration'],
                'audio': ep['audio'],
                'local_audio': ep['local_audio'],
                'link': ep['link'],
                'indexed': ep['indexed'],
                'queue_state': ep['queue_state'],
                'start': primary_start,
                'approx': primary_approx,
                'kind': primary_kind,
                'spoken_count': spoken_cnt,
                'mention_count': total_cnt,
                'blurb': primary_blurb,
                'full_text': primary_text,
                'mentions': mentions,
                'image': ep['image'],
            })
            edges.append({
                'source': 'hub',
                'target': ep_node_id,
                'kind': 'spoken' if spoken_cnt else 'notes',
                'weight': max(1, spoken_cnt),
                'label': f'{spoken_cnt} clips' if spoken_cnt > 1 else ('spoken' if spoken_cnt == 1 else ''),
            })

            # If an episode has multiple spoken mentions (e.g. Ep 132 with 13 FujiNet mentions),
            # attach each spoken mention as a clickable satellite node connected to the episode node!
            if spoken_cnt > 1:
                for m_idx, m in enumerate(mentions):
                    hit_id = f'hit-{m["seg_id"]}'
                    nodes.append({
                        'id': hit_id,
                        'type': 'mention',
                        'parent_id': ep_node_id,
                        'episode_id': eid,
                        'seg_id': m['seg_id'],
                        'guid': ep['guid'],
                        'title': ep['title'],
                        'label': ep['label'],
                        'subject_name': ep['subject_name'],
                        'entity_type': 'clip',
                        'published': ep['published'],
                        'duration': ep['duration'],
                        'audio': ep['audio'],
                        'local_audio': ep['local_audio'],
                        'link': ep['link'],
                        'indexed': ep['indexed'],
                        'queue_state': ep['queue_state'],
                        'start': m['start'],
                        'approx': m['approx'],
                        'kind': 'transcript',
                        'spoken_count': 1,
                        'mention_count': 1,
                        'clip_index': m_idx + 1,
                        'blurb': m['blurb'],
                        'full_text': m['text'],
                        'image': ep['image'],
                    })
                    edges.append({
                        'source': ep_node_id,
                        'target': hit_id,
                        'kind': 'clip',
                        'weight': 1,
                    })

            # Collect related pivot suggestions from matched episodes
            if ep['subject_name'] and ep['entity_type'] == 'person' and ep['subject_name'].lower() != q_low:
                pivot_counts[ep['subject_name']] = pivot_counts.get(ep['subject_name'], 0) + 2
            for tname, _ in FEATURED_TOPICS:
                if tname.lower() != q_low and tname.lower() in (ep['title'] + ' ' + ep['description']).lower():
                    pivot_counts[tname] = pivot_counts.get(tname, 0) + 1

        pivots = [k for k, _ in sorted(pivot_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
        hub_kind = classify_query(q_clean)
        hub = {
            'id': 'hub',
            'type': 'hub',
            'label': q_clean,
            'entity_type': hub_kind,
            'episode_count': len(ep_order),
            'spoken_mentions': len(seg_rows),
            'total_mentions': len(seg_rows) + len(meta_rows),
            'image': _topic_image_descriptor(c, hub_kind, q_clean),
        }

        return {
            'query': q_clean,
            'mode': mode,
            'hub': hub,
            'nodes': nodes,
            'edges': edges,
            'pivots': pivots,
            'stats': {
                'episodes': len(ep_order),
                'spoken_mentions': len(seg_rows),
                'metadata_mentions': len(meta_rows),
                'total_mentions': len(seg_rows) + len(meta_rows),
                'cached_images': img_stats['ready'],
            },
        }


def _fmt_timestamp(sec):
    n = max(0, int(float(sec or 0)))
    h, rem = divmod(n, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def clip_detail(seg_id):
    """Fetch a single spoken clip by its stable segment ID for unique shareable URLs."""
    seg_id = int(seg_id)
    feed_idx = _feed_visual_index()
    audio_dir = DATA / 'audio'
    with connect() as c:
        row = c.execute(
            '''SELECT s.id AS seg_id, s.episode_id, s.model AS source_model, s.start, s.end, s.text,
                      e.guid, e.title, e.description, e.link, e.audio, e.duration, e.published
               FROM segments s
               JOIN episodes e ON e.id=s.episode_id
               WHERE s.id=?''',
            (seg_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        eid = d['episode_id']
        idx_map = _episode_index_map(c)
        q_map = _queue_state_map(c)
        etype, subj, short = classify_episode(d['title'], d['description'])
        idx_state, _ = idx_map.get(eid, ('none', ''))
        # Grab neighboring segments for context around the shared clip
        neighbors = c.execute(
            '''SELECT id AS seg_id, start, end, text
               FROM segments
               WHERE episode_id=? AND start>=? AND start<=?
               ORDER BY start, id
               LIMIT 7''',
            (eid, max(0.0, float(d['start']) - 45.0), float(d['start']) + 45.0),
        ).fetchall()
        before = [dict(r) for r in neighbors if r['seg_id'] != seg_id and r['start'] < d['start']][-2:]
        after = [dict(r) for r in neighbors if r['seg_id'] != seg_id and r['start'] > d['start']][:2]
        return {
            'id': f'hit-{seg_id}',
            'type': 'mention',
            'seg_id': seg_id,
            'episode_id': eid,
            'guid': d['guid'],
            'title': d['title'],
            'label': short,
            'subject_name': subj,
            'entity_type': etype,
            'published': d['published'],
            'duration': d['duration'],
            'audio': d['audio'],
            'local_audio': (audio_dir / f'{eid}.audio').is_file(),
            'link': d['link'],
            'indexed': idx_state,
            'queue_state': q_map.get(eid),
            'start': float(d['start']),
            'end': float(d['end']) if d['end'] is not None else None,
            'approx': (d['source_model'] or '').startswith('openai:'),
            'kind': 'transcript',
            'spoken_count': 1,
            'mention_count': 1,
            'text': d['text'],
            'blurb': extract_blurb(d['text'], [], max_len=140),
            'full_text': d['text'],
            'context_before': before,
            'context_after': after,
            'image': _episode_image_descriptor(c, feed_idx, eid, d['guid'], etype, subj),
        }


def hydrate_favorites(clip_ids, episode_ids):
    """Read-only batch lookup for favorites stored strictly in the user's browser cookie."""
    feed_idx = _feed_visual_index()
    audio_dir = DATA / 'audio'
    cids = sorted({int(x) for x in clip_ids if str(x).isdigit()})[:200]
    eids = sorted({int(x) for x in episode_ids if str(x).isdigit()})[:200]
    clips_out = {}
    eps_out = {}
    with connect() as c:
        idx_map = _episode_index_map(c)
        if cids:
            ph = ','.join('?' for _ in cids)
            rows = c.execute(
                f'''SELECT s.id AS seg_id, s.episode_id, s.model AS source_model, s.start, s.end, s.text,
                           e.guid, e.title, e.description, e.link, e.audio, e.duration, e.published
                    FROM segments s
                    JOIN episodes e ON e.id=s.episode_id
                    WHERE s.id IN ({ph})''',
                cids,
            ).fetchall()
            for r in rows:
                d = dict(r)
                sid = d['seg_id']
                eid = d['episode_id']
                etype, subj, short = classify_episode(d['title'], d['description'])
                idx_state, _ = idx_map.get(eid, ('none', ''))
                clips_out[str(sid)] = {
                    'fav_key': f'c{sid}',
                    'id': f'hit-{sid}',
                    'type': 'mention',
                    'seg_id': sid,
                    'episode_id': eid,
                    'guid': d['guid'],
                    'title': d['title'],
                    'label': short,
                    'subject_name': subj,
                    'entity_type': 'clip',
                    'published': d['published'],
                    'duration': d['duration'],
                    'audio': d['audio'],
                    'local_audio': (audio_dir / f'{eid}.audio').is_file(),
                    'link': d['link'],
                    'indexed': idx_state,
                    'start': float(d['start']),
                    'end': float(d['end']) if d['end'] is not None else None,
                    'approx': (d['source_model'] or '').startswith('openai:'),
                    'kind': 'transcript',
                    'blurb': extract_blurb(d['text'], [], max_len=115),
                    'full_text': d['text'],
                    'image': _episode_image_descriptor(c, feed_idx, eid, d['guid'], etype, subj),
                }
        if eids:
            ph = ','.join('?' for _ in eids)
            rows = c.execute(f'SELECT * FROM episodes WHERE id IN ({ph})', eids).fetchall()
            for r in rows:
                d = dict(r)
                eid = d['id']
                etype, subj, short = classify_episode(d['title'], d['description'])
                idx_state, _ = idx_map.get(eid, ('none', ''))
                eps_out[str(eid)] = {
                    'fav_key': f'e{eid}',
                    'id': f'ep-{eid}',
                    'type': 'episode',
                    'seg_id': None,
                    'episode_id': eid,
                    'guid': d['guid'],
                    'title': d['title'],
                    'label': short,
                    'subject_name': subj,
                    'entity_type': etype,
                    'published': d['published'],
                    'duration': d['duration'],
                    'audio': d['audio'],
                    'local_audio': (audio_dir / f'{eid}.audio').is_file(),
                    'link': d['link'],
                    'indexed': idx_state,
                    'start': None,
                    'approx': False,
                    'kind': 'metadata',
                    'blurb': extract_blurb(d['description'], [], max_len=115),
                    'full_text': (d['description'] or '')[:600],
                    'image': _episode_image_descriptor(c, feed_idx, eid, d['guid'], etype, subj),
                }
    return {'clips': clips_out, 'episodes': eps_out}


def _render_clip_page(seg_id):
    page = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
    clip = clip_detail(seg_id)
    if not clip:
        return page.encode('utf-8')
    ts = ('~' if clip['approx'] else '') + _fmt_timestamp(clip['start'])
    og_title = html.escape(f'{clip["title"]} ({ts}) — ANTIC Clip', quote=True)
    og_desc = html.escape(f'“{clip["blurb"]}”', quote=True)
    meta_tags = (
        f'<title>{og_title}</title>'
        f'<meta name="description" content="{og_desc}">'
        f'<meta property="og:title" content="{og_title}">'
        f'<meta property="og:description" content="{og_desc}">'
        f'<meta property="og:type" content="music.song">'
    )
    page = re.sub(r'<title>.*?</title>', lambda _: meta_tags, page, count=1, flags=re.S)
    return page.encode('utf-8')


def episode_detail(eid):
    eid = int(eid)
    with connect() as c:
        ep = c.execute('SELECT * FROM episodes WHERE id=?', (eid,)).fetchone()
        if not ep:
            return None
        segs = c.execute(
            'SELECT id, model, chunk, start, end, text FROM segments WHERE episode_id=? ORDER BY start, id',
            (eid,),
        ).fetchall()
        tr = c.execute('SELECT model, complete FROM transcripts WHERE episode_id=?', (eid,)).fetchall()
        return {
            'episode': dict(ep),
            'local_audio': (DATA / 'audio' / f'{eid}.audio').is_file(),
            'transcripts': [dict(r) for r in tr],
            'segments': [
                {
                    **dict(r),
                    'approx': (r['model'] or '').startswith('openai:'),
                }
                for r in segs
            ],
        }


def job(fn, *args):
    if not LOCK.acquire(False):
        return False
    STATUS.update(running=True, error=None)

    def run():
        try:
            fn(*args)
        except Exception as e:
            STATUS.update(error=str(e), progress=None, message='Task stopped. Saved progress is preserved.')
        finally:
            STATUS['running'] = False
            LOCK.release()

    threading.Thread(target=run, daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200, mime='application/json', head_only=False):
        raw = json.dumps(body).encode() if mime == 'application/json' else body
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        if not head_only:
            self.wfile.write(raw)

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        files = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}
        if u.path in files:
            name = files[u.path]
            mime = {'html': 'text/html; charset=utf-8', 'js': 'text/javascript', 'css': 'text/css'}[name.split('.')[-1]]
            return self.reply((ROOT / 'static' / name).read_bytes(), mime=mime, head_only=True)
        if re.fullmatch(r'/clip/[0-9]+', u.path):
            return self.reply(_render_clip_page(int(u.path.split('/')[-1])), mime='text/html; charset=utf-8', head_only=True)
        if u.path == '/api/status':
            return self.reply({'ok': True, 'read_only': READ_ONLY}, head_only=True)
        return self.reply({'error': 'Not found'}, 404, head_only=True)

    def serve_audio(self, eid):
        path = DATA / 'audio' / f'{eid}.audio'
        if not path.is_file():
            return self.reply({'error': 'Local audio not cached'}, 404)
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get('Range')
        if rng and rng.startswith('bytes='):
            spec = rng[6:].split(',')[0].strip()
            parts = spec.split('-', 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                    end = int(parts[1]) if parts[1] else size - 1
                elif parts[1]:
                    suffix = int(parts[1])
                    start = max(0, size - suffix)
                    end = size - 1
                if start < 0 or end >= size or start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.end_headers()
                    return
                status = 206
            except ValueError:
                start, end = 0, size - 1
        length = end - start + 1
        mime = mimetypes.guess_type(str(path))[0] or 'audio/mpeg'
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        with path.open('rb') as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except BrokenPipeError:
                    break
                remaining -= len(chunk)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == '/api/search':
            qs = urllib.parse.parse_qs(u.query)
            q = qs.get('q', [''])[0]
            mode = qs.get('mode', ['all'])[0]
            return self.reply(search(q, mode=mode))
        if u.path == '/api/graph':
            qs = urllib.parse.parse_qs(u.query)
            q = qs.get('q', [''])[0]
            mode = qs.get('mode', ['all'])[0]
            return self.reply(graph_search(q, mode=mode))
        if u.path.startswith('/api/clip/'):
            tail = u.path[len('/api/clip/'):]
            if not tail.isdigit():
                return self.reply({'error': 'Invalid clip id'}, 400)
            clip = clip_detail(int(tail))
            return self.reply(clip) if clip else self.reply({'error': 'Clip not found'}, 404)
        if u.path == '/api/favorites/hydrate':
            qs = urllib.parse.parse_qs(u.query)
            c_raw = qs.get('clips', [''])[0]
            e_raw = qs.get('episodes', [''])[0]
            cids = [x.strip() for x in c_raw.split(',') if x.strip()]
            eids = [x.strip() for x in e_raw.split(',') if x.strip()]
            return self.reply(hydrate_favorites(cids, eids))
        if u.path == '/api/image/resolve':
            qs = urllib.parse.parse_qs(u.query)
            kind = qs.get('kind', ['topic'])[0]
            q = qs.get('q', [''])[0]
            ep_raw = qs.get('episode_id', [''])[0]
            ep_id = None
            if ep_raw:
                try:
                    ep_id = int(ep_raw)
                except ValueError:
                    return self.reply({'error': 'Invalid episode id'}, 400)
            return self.reply(resolve_node_image(kind=kind, query=q, episode_id=ep_id))
        if u.path.startswith('/api/image/'):
            key = u.path[len('/api/image/'):]
            raw_img, mime = image_cache.read_cached_image_file(connect, DATA, key)
            if raw_img is None:
                return self.reply({'error': 'Cached image not found'}, 404)
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(raw_img)))
            self.send_header('Cache-Control', 'public, max-age=604800')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(raw_img)
            return
        if u.path == '/api/episode':
            qs = urllib.parse.parse_qs(u.query)
            try:
                eid = int(qs.get('id', ['0'])[0])
            except ValueError:
                return self.reply({'error': 'Invalid episode id'}, 400)
            detail = episode_detail(eid)
            return self.reply(detail) if detail else self.reply({'error': 'Not found'}, 404)
        if u.path.startswith('/api/audio/'):
            tail = u.path[len('/api/audio/'):]
            if not tail.isdigit():
                return self.reply({'error': 'Invalid episode id'}, 400)
            return self.serve_audio(int(tail))
        if u.path == '/api/status':
            with connect() as c:
                stats = {
                    k: c.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                    for k, table in [('episodes', 'episodes'), ('segments', 'segments'), ('chunks', 'chunks')]
                }
                stats['indexed_complete'] = c.execute(
                    'SELECT count(DISTINCT episode_id) FROM transcripts WHERE complete=1'
                ).fetchone()[0]
                stats['indexed_any'] = c.execute(
                    'SELECT count(DISTINCT episode_id) FROM transcripts'
                ).fetchone()[0]
                stats['cached_images'] = c.execute(
                    "SELECT count(*) FROM image_cache WHERE status='ready'"
                ).fetchone()[0]
            return self.reply({
                **STATUS,
                **stats,
                'batch': batch_status(),
                'models': models(),
                'model_details': model_details(),
                'whisper': bool(shutil.which('whisper')),
                'whisper_cpp': bool(shutil.which('whisper-cli')),
                'ffmpeg': bool(shutil.which('ffmpeg')),
                'read_only': READ_ONLY,
            })
        if re.fullmatch(r'/clip/[0-9]+', u.path):
            seg_id = int(u.path.split('/')[-1])
            return self.reply(_render_clip_page(seg_id), mime='text/html; charset=utf-8')
        files = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}
        if u.path not in files:
            return self.reply({'error': 'Not found'}, 404)
        name = files[u.path]
        mime = {'html': 'text/html; charset=utf-8', 'js': 'text/javascript', 'css': 'text/css'}[name.split('.')[-1]]
        self.reply((ROOT / 'static' / name).read_bytes(), mime=mime)

    def do_POST(self):
        if READ_ONLY:
            return self.reply({'error': 'Archive is running in public read-only mode'}, 403)
        host = self.headers.get('Host', '')
        origin = self.headers.get('Origin')
        allowed_origins = {'http://' + host, 'https://' + host}
        if origin not in allowed_origins or self.headers.get('X-ANTIC-Local') != '1':
            return self.reply({'error': 'Local browser requests only'}, 403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size > 65536:
                raise ValueError('Request too large')
            body = json.loads(self.rfile.read(size) or '{}')
            if self.path == '/api/batch/pause':
                pause_batch()
                return self.reply({'accepted': True})
            if self.path == '/api/batch/reset':
                reset_batch()
                return self.reply({'accepted': True})
            if self.path == '/api/queue/add':
                ids = body.get('ids') or ([body['id']] if 'id' in body else [])
                res = queue_add(ids, model=body.get('model'), front=bool(body.get('front')))
                if body.get('start') and not STATUS['running']:
                    job(run_batch, None, True)
                return self.reply({'accepted': True, **res})
            if self.path == '/api/queue/prioritize':
                return self.reply({'accepted': True, 'batch': queue_prioritize(body['id'])})
            if self.path == '/api/queue/remove':
                return self.reply({'accepted': True, 'batch': queue_remove(body['id'])})
            if self.path == '/api/queue/retry':
                return self.reply({'accepted': True, 'batch': queue_retry(body.get('id'))})
            if self.path == '/api/batch/start':
                accepted = job(run_batch, body['model'], False, bool(body.get('skip_any_complete')))
            elif self.path == '/api/batch/resume':
                accepted = job(run_batch, None, True)
            elif self.path == '/api/import':
                accepted = job(import_feed)
            elif self.path == '/api/transcribe':
                accepted = job(transcribe, int(body['id']), body['model'])
            else:
                return self.reply({'error': 'Not found'}, 404)
            self.reply({'accepted': accepted}, 202 if accepted else 409)
        except Exception as e:
            self.reply({'error': str(e)}, 400)


def main():
    global READ_ONLY
    p = argparse.ArgumentParser()
    p.add_argument('--import-feed', action='store_true')
    p.add_argument('--port', type=int, default=8765)
    p.add_argument('--read-only', action='store_true', help='Disable mutating admin/indexing POST endpoints for public hosting')
    a = p.parse_args()
    READ_ONLY = bool(a.read_only)
    connect().close()
    if a.import_feed:
        try:
            import_feed()
            print(STATUS['message'])
        except Exception as e:
            p.exit(1, f'Feed import failed: {e}\n')
        return
    try:
        server = ThreadingHTTPServer(('127.0.0.1', a.port), Handler)
    except OSError as e:
        p.exit(1, f'Cannot start local server: {e}\n')
    if not READ_ONLY:
        recover_batch()
    mode_label = ' (read-only)' if READ_ONLY else ''
    print(f'ANTIC archive{mode_label}: http://127.0.0.1:{a.port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
