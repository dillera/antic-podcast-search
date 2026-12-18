#!/usr/bin/env python3
"""Idempotently merge completed OpenAI pilot transcripts into archive.sqlite3.

Reads data/openai-pilot/pilot.sqlite3 strictly read-only so pilot state is never altered.
"""
import argparse
import sqlite3
from pathlib import Path

import app

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PILOT_DB = ROOT / 'data' / 'openai-pilot' / 'pilot.sqlite3'


def _parse_duration(value):
    parts = str(value or '').strip().split(':')
    if not 1 <= len(parts) <= 3 or any(not p.isdigit() for p in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total if total > 0 else None


def merge_pilot(pilot_db=DEFAULT_PILOT_DB, overwrite_local=False):
    pilot_db = Path(pilot_db)
    if not pilot_db.exists():
        raise FileNotFoundError(f'Pilot database not found: {pilot_db}')

    pcon = sqlite3.connect(pilot_db.resolve().as_uri() + '?mode=ro', uri=True)
    pcon.row_factory = sqlite3.Row
    try:
        pcon.execute('PRAGMA query_only=ON')
        cfg = dict(pcon.execute('SELECT key, value FROM config'))
        pilot_model = 'openai:' + (cfg.get('model') or 'gpt-transcribe')
        rows = pcon.execute(
            "SELECT episode, start, end, status, text FROM chunks ORDER BY episode, start"
        ).fetchall()
    finally:
        pcon.close()

    by_episode = {}
    for r in rows:
        by_episode.setdefault(r['episode'], []).append(dict(r))

    summary = {
        'model': pilot_model,
        'episodes_merged': 0,
        'episodes_complete': 0,
        'episodes_partial': 0,
        'episodes_skipped': 0,
        'chunks_merged': 0,
    }

    with app.connect() as c:
        for eid, items in sorted(by_episode.items()):
            ep = c.execute('SELECT id, title, duration FROM episodes WHERE id=?', (eid,)).fetchone()
            if not ep:
                summary['episodes_skipped'] += 1
                continue

            if not overwrite_local:
                other = c.execute(
                    'SELECT 1 FROM transcripts WHERE episode_id=? AND model<>? AND complete=1',
                    (eid, pilot_model),
                ).fetchone()
                if other:
                    summary['episodes_skipped'] += 1
                    continue

            complete_items = [x for x in items if x['status'] == 'complete' and (x['text'] or '').strip()]
            has_incomplete = any(x['status'] != 'complete' for x in items)
            if not complete_items:
                summary['episodes_skipped'] += 1
                continue

            # Replace any prior pilot segments for this episode cleanly (idempotent)
            old_ids = [
                r[0]
                for r in c.execute(
                    'SELECT id FROM segments WHERE episode_id=? AND model=?',
                    (eid, pilot_model),
                )
            ]
            if old_ids:
                c.executemany('DELETE FROM segment_fts WHERE rowid=?', [(i,) for i in old_ids])
                c.execute('DELETE FROM segments WHERE episode_id=? AND model=?', (eid, pilot_model))
            c.execute('DELETE FROM chunks WHERE episode_id=? AND model=?', (eid, pilot_model))

            for item in complete_items:
                text = item['text'].strip()
                start = int(item['start'])
                end = float(item['end']) if item['end'] is not None else float(start + 30)
                cur = c.execute(
                    'INSERT INTO segments(episode_id, model, chunk, start, end, text) VALUES(?,?,?,?,?,?)',
                    (eid, pilot_model, start, float(start), end, text),
                )
                c.execute('INSERT INTO segment_fts(rowid, text) VALUES(?,?)', (cur.lastrowid, text))
                c.execute(
                    'INSERT OR REPLACE INTO chunks(episode_id, model, start) VALUES(?,?,?)',
                    (eid, pilot_model, start),
                )
                summary['chunks_merged'] += 1

            feed_secs = _parse_duration(ep['duration'])
            max_end = max(float(x['end'] or x['start']) for x in complete_items)
            # Consider episode complete if there are no incomplete chunks and coverage reaches the feed duration
            is_complete = (
                not has_incomplete
                and feed_secs is not None
                and max_end >= feed_secs - 35
            )
            c.execute(
                'INSERT OR REPLACE INTO transcripts(episode_id, model, complete) VALUES(?,?,?)',
                (eid, pilot_model, 1 if is_complete else 0),
            )
            summary['episodes_merged'] += 1
            if is_complete:
                summary['episodes_complete'] += 1
            else:
                summary['episodes_partial'] += 1

    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--pilot-db', default=str(DEFAULT_PILOT_DB))
    p.add_argument('--overwrite-local', action='store_true')
    args = p.parse_args()
    result = merge_pilot(args.pilot_db, overwrite_local=args.overwrite_local)
    print(
        f"Merged {result['chunks_merged']} chunks across {result['episodes_merged']} episodes "
        f"({result['episodes_complete']} complete, {result['episodes_partial']} partial, "
        f"{result['episodes_skipped']} skipped) under model {result['model']}."
    )


if __name__ == '__main__':
    main()
