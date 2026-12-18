"""Automatic image resolver and local disk + SQLite cache for ANTIC visual graph bubbles.

Standard library only. Resolves images for:
  1. Publisher RSS episode artwork (exact GUID URLs)
  2. Linked Wikipedia reference articles (exact URLs from show notes)
  3. People & Atari objects / topics (via show-note website og:image, Wikipedia REST/Search, and Wikimedia Commons)

All downloaded images are verified by magic bytes, capped in size, written atomically to
`data/images/`, and indexed in the SQLite `image_cache` table so repeat visits are instant
and offline-capable.
"""
import hashlib
import html
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

USER_AGENT = 'ANTIC-Local-Archive/2.0 (https://ataripodcast.libsyn.com; local-podcast-archive)'
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_HTML_BYTES = 160 * 1024
MISS_TTL_SECONDS = 24 * 3600
REQUEST_TIMEOUT = 10

_MASTER_LOCK = threading.Lock()
_KEY_LOCKS = {}
_NET_SEMAPHORE = threading.Semaphore(4)
_WIKI_COOLDOWN_UNTIL = 0.0


def init_schema(conn):
    conn.execute(
        '''CREATE TABLE IF NOT EXISTS image_cache(
               cache_key TEXT PRIMARY KEY,
               query TEXT,
               kind TEXT,
               status TEXT NOT NULL,
               filename TEXT,
               mime TEXT,
               source_url TEXT,
               page_url TEXT,
               title TEXT,
               attribution TEXT,
               fetched_at INTEGER
           )'''
    )


def make_cache_key(kind, identifier):
    raw = f'{(kind or "topic").strip().lower()}::{(identifier or "").strip().lower()}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]


def _key_lock(cache_key):
    with _MASTER_LOCK:
        lock = _KEY_LOCKS.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[cache_key] = lock
        return lock


def is_safe_public_url(raw_url):
    try:
        u = urllib.parse.urlsplit((raw_url or '').strip())
        if u.scheme not in ('http', 'https'):
            return False
        if not u.hostname or u.username or u.password:
            return False
        host = u.hostname.lower().strip('.')
        if host in ('localhost', '127.0.0.1', '::1', '0.0.0.0') or host.endswith('.local') or host.endswith('.internal'):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        except ValueError:
            pass
        return True
    except ValueError:
        return False


def _host_resolves_public(raw_url):
    try:
        host = urllib.parse.urlsplit(raw_url).hostname
        if not host:
            return False
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        if not infos:
            return False
        for _, _, _, _, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        return True
    except Exception:
        return False


def sniff_image_format(data):
    """Detect safe raster image format from magic bytes; returns (mime, ext) or (None, None)."""
    if not data or len(data) < 64:
        return None, None
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif', '.gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp', '.webp'
    return None, None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_safe_public_url(resolved) or not _host_resolves_public(resolved):
            raise ValueError('Blocked unsafe redirect target')
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _open_url(url, accept='*/*', max_bytes=MAX_IMAGE_BYTES, timeout=REQUEST_TIMEOUT):
    if not is_safe_public_url(url) or not _host_resolves_public(url):
        raise ValueError('URL is not a safe public HTTP(S) address')
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': USER_AGENT,
            'Accept': accept,
        },
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if not is_safe_public_url(final_url):
            raise ValueError('Redirected to unsafe URL')
        chunks = []
        total = 0
        while True:
            block = resp.read(min(65536, max_bytes - total + 1))
            if not block:
                break
            total += len(block)
            if total > max_bytes:
                raise ValueError('Response exceeded size limit')
            chunks.append(block)
        return b''.join(chunks), resp.headers.get('Content-Type', ''), final_url


def _note_wiki_rate_limit(err):
    global _WIKI_COOLDOWN_UNTIL
    retry_after = 60
    try:
        hdr = err.headers.get('Retry-After') if err.headers else None
        if hdr and hdr.strip().isdigit():
            retry_after = max(15, min(3600, int(hdr.strip())))
    except Exception:
        pass
    _WIKI_COOLDOWN_UNTIL = max(_WIKI_COOLDOWN_UNTIL, time.time() + retry_after)


def _wiki_json(url):
    global _WIKI_COOLDOWN_UNTIL
    if time.time() < _WIKI_COOLDOWN_UNTIL:
        raise _RateLimited()
    try:
        raw, _, _ = _open_url(url, accept='application/json', max_bytes=256 * 1024, timeout=8)
        return json.loads(raw.decode('utf-8', errors='replace'))
    except urllib.error.HTTPError as err:
        if err.code == 429:
            _note_wiki_rate_limit(err)
            raise _RateLimited() from err
        raise


class _RateLimited(Exception):
    pass


class _MetaImageParser(HTMLParser):
    def __init__(self, query_tokens):
        super().__init__(convert_charrefs=True)
        self.og_images = []
        self.icons = []
        self.imgs = []
        self.title = ''
        self._in_title = False
        self.query_tokens = [t.lower() for t in query_tokens if len(t) >= 3]

    def handle_starttag(self, tag, attrs):
        d = {k.lower(): (v or '').strip() for k, v in attrs if k}
        if tag == 'title':
            self._in_title = True
        elif tag == 'meta':
            prop = (d.get('property') or d.get('name') or '').lower()
            content = d.get('content', '')
            if content and prop in ('og:image', 'og:image:secure_url', 'twitter:image', 'twitter:image:src'):
                self.og_images.append(content)
        elif tag == 'link':
            rel = d.get('rel', '').lower()
            href = d.get('href', '')
            if href and ('apple-touch-icon' in rel or 'icon' in rel):
                prio = 0 if 'apple-touch-icon' in rel else 1
                self.icons.append((prio, href))
        elif tag == 'img':
            src = d.get('src', '')
            alt = (d.get('alt', '') + ' ' + src).lower()
            if src and not src.startswith('data:') and self.query_tokens:
                if any(tok in alt for tok in self.query_tokens):
                    self.imgs.append(src)

    def handle_endtag(self, tag):
        if tag == 'title':
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and len(self.title) < 200:
            self.title += data


def _extract_page_image_candidate(page_url, query_tokens):
    try:
        raw, ctype, final_url = _open_url(page_url, accept='text/html,application/xhtml+xml', max_bytes=MAX_HTML_BYTES, timeout=7)
    except Exception:
        return None
    if 'html' not in ctype.lower() and b'<html' not in raw[:512].lower() and b'<meta' not in raw[:2048].lower():
        return None
    parser = _MetaImageParser(query_tokens)
    try:
        parser.feed(raw.decode('utf-8', errors='replace'))
    except Exception:
        return None
    candidates = []
    candidates.extend(parser.og_images)
    candidates.extend(parser.imgs[:3])
    candidates.extend(href for _, href in sorted(parser.icons, key=lambda x: x[0])[:2])
    for cand in candidates:
        full = urllib.parse.urljoin(final_url, cand)
        if not is_safe_public_url(full):
            continue
        if full.lower().endswith('.svg') or '.svg?' in full.lower():
            continue
        return {
            'image_url': full,
            'page_url': final_url,
            'title': ' '.join(parser.title.split())[:120] or urllib.parse.urlsplit(final_url).hostname,
            'attribution': f'Site preview · {urllib.parse.urlsplit(final_url).hostname}',
        }
    return None


def _wiki_rest_summary(title, host='en.wikipedia.org'):
    slug = urllib.parse.quote(title.strip().replace(' ', '_'), safe='(),-._')
    url = f'https://{host}/api/rest_v1/page/summary/{slug}'
    data = _wiki_json(url)
    if data.get('type') == 'disambiguation':
        return None
    thumb = (data.get('thumbnail') or {}).get('source') or (data.get('originalimage') or {}).get('source')
    if not thumb:
        return None
    page_url = ((data.get('content_urls') or {}).get('desktop') or {}).get('page') or f'https://{host}/wiki/{slug}'
    desc = data.get('description') or ''
    return {
        'image_url': thumb,
        'page_url': page_url,
        'title': data.get('title') or title,
        'description': desc,
        'attribution': f'Wikipedia · {data.get("title") or title}',
    }


def _tokens_match_title(query, title, description=''):
    q_tokens = [t.lower() for t in re.findall(r'[a-zA-Z0-9]+', query) if len(t) >= 2]
    if not q_tokens:
        return False
    hay = (title + ' ' + (description or '')).lower()
    title_low = title.lower()
    # Strong match if all query tokens appear in the title, or last name + Atari context match.
    if all(t in title_low for t in q_tokens):
        return True
    if len(q_tokens) >= 2 and q_tokens[-1] in title_low and q_tokens[0] in title_low:
        return True
    if len(q_tokens) == 1 and q_tokens[0] in title_low:
        return True
    if any(t in title_low for t in q_tokens) and ('atari' in hay or 'computer' in hay or 'game' in hay or 'programmer' in hay):
        return True
    return False


def _wiki_search_image(query, kind='topic'):
    # 1. Try direct REST summary for exact title (or Atari-qualified title for short hardware/software terms).
    direct_titles = [query]
    if kind != 'person' and 'atari' not in query.lower():
        direct_titles.append(f'Atari {query}')
        direct_titles.append(f'{query} (Atari)')
    for candidate_title in direct_titles:
        try:
            hit = _wiki_rest_summary(candidate_title)
            if hit:
                if kind == 'person':
                    # Make sure the person's name tokens match the resolved title.
                    if _tokens_match_title(query, hit['title'], hit.get('description', '')):
                        return hit
                else:
                    return hit
        except _RateLimited:
            raise
        except Exception:
            pass

    # 2. MediaWiki search with pageimages thumbnail.
    search_terms = [query] if kind == 'person' else [f'{query} Atari', query]
    for sterm in search_terms:
        params = urllib.parse.urlencode({
            'action': 'query',
            'generator': 'search',
            'gsrsearch': sterm,
            'gsrlimit': 5,
            'prop': 'pageimages|description|info',
            'inprop': 'url',
            'piprop': 'thumbnail',
            'pithumbsize': 360,
            'format': 'json',
            'formatversion': 2,
        })
        try:
            data = _wiki_json(f'https://en.wikipedia.org/w/api.php?{params}')
        except _RateLimited:
            raise
        except Exception:
            continue
        pages = sorted(data.get('query', {}).get('pages', []), key=lambda p: p.get('index', 999))
        for page in pages:
            thumb = (page.get('thumbnail') or {}).get('source')
            if not thumb:
                continue
            title = page.get('title') or ''
            desc = page.get('description') or ''
            if 'disambiguation' in desc.lower():
                continue
            if _tokens_match_title(query, title, desc):
                return {
                    'image_url': thumb,
                    'page_url': page.get('fullurl') or f'https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(" ", "_"))}',
                    'title': title,
                    'attribution': f'Wikipedia · {title}',
                }

    # 3. Wikimedia Commons file search for objects/hardware/people whose file names match the query.
    params = urllib.parse.urlencode({
        'action': 'query',
        'generator': 'search',
        'gsrnamespace': 6,
        'gsrsearch': query,
        'gsrlimit': 6,
        'prop': 'imageinfo',
        'iiprop': 'url|mime|extmetadata',
        'iiurlwidth': 360,
        'format': 'json',
        'formatversion': 2,
    })
    try:
        data = _wiki_json(f'https://commons.wikimedia.org/w/api.php?{params}')
    except _RateLimited:
        raise
    except Exception:
        return None
    pages = sorted(data.get('query', {}).get('pages', []), key=lambda p: p.get('index', 999))
    q_tokens = [t.lower() for t in re.findall(r'[a-zA-Z0-9]+', query) if len(t) >= 3]
    for page in pages:
        title = page.get('title') or ''
        title_low = title.lower()
        if q_tokens and not all(t in title_low for t in q_tokens):
            continue
        infos = page.get('imageinfo') or []
        if not infos:
            continue
        info = infos[0]
        mime = (info.get('mime') or '').lower()
        if mime not in ('image/jpeg', 'image/png', 'image/webp', 'image/gif'):
            continue
        thumb = info.get('thumburl') or info.get('url')
        if not thumb:
            continue
        meta = info.get('extmetadata') or {}
        artist = re.sub(r'<[^>]+>', '', html.unescape((meta.get('Artist') or {}).get('value', ''))).strip()
        lic = re.sub(r'<[^>]+>', '', html.unescape((meta.get('LicenseShortName') or {}).get('value', ''))).strip()
        attrib = 'Wikimedia Commons'
        if artist or lic:
            attrib = ' · '.join(p for p in ['Wikimedia Commons', artist[:50], lic] if p)
        return {
            'image_url': thumb,
            'page_url': info.get('descriptionurl') or f'https://commons.wikimedia.org/wiki/{urllib.parse.quote(title.replace(" ", "_"))}',
            'title': title.replace('File:', ''),
            'attribution': attrib,
        }
    return None


def _wiki_url_to_title(wiki_url):
    try:
        u = urllib.parse.urlsplit(wiki_url)
        if not u.hostname or not u.hostname.endswith('.wikipedia.org'):
            return None, None
        if not u.path.startswith('/wiki/'):
            return None, None
        title = urllib.parse.unquote(u.path[6:]).replace('_', ' ').strip()
        if not title or ':' in title:
            return None, None
        return u.hostname, title
    except Exception:
        return None, None


def get_cached_entry(conn, data_dir, cache_key):
    row = conn.execute('SELECT * FROM image_cache WHERE cache_key=?', (cache_key,)).fetchone()
    if not row:
        return None
    d = dict(row)
    if d['status'] == 'ready' and d.get('filename'):
        img_path = data_dir / 'images' / d['filename']
        if img_path.is_file():
            return {
                'status': 'ready',
                'cache_key': cache_key,
                'image_url': f'/api/image/{cache_key}',
                'source_url': d.get('source_url') or '',
                'page_url': d.get('page_url') or '',
                'title': d.get('title') or '',
                'attribution': d.get('attribution') or '',
                'cached': True,
            }
        # File vanished from disk; treat as uncached so it can be re-fetched.
        return None
    if d['status'] == 'miss':
        age = time.time() - (d.get('fetched_at') or 0)
        if age < MISS_TTL_SECONDS:
            return {
                'status': 'miss',
                'cache_key': cache_key,
                'cached': True,
            }
    return None


def read_cached_image_file(connect_fn, data_dir, cache_key):
    if not re.fullmatch(r'[0-9a-f]{24}', cache_key or ''):
        return None, None
    with connect_fn() as c:
        row = c.execute(
            "SELECT filename, mime FROM image_cache WHERE cache_key=? AND status='ready'",
            (cache_key,),
        ).fetchone()
    if not row or not row['filename']:
        return None, None
    path = data_dir / 'images' / Path(row['filename']).name
    if not path.is_file():
        return None, None
    return path.read_bytes(), row['mime'] or 'image/jpeg'


def cache_stats(connect_fn, data_dir):
    with connect_fn() as c:
        ready = c.execute("SELECT count(*) FROM image_cache WHERE status='ready'").fetchone()[0]
        total = c.execute('SELECT count(*) FROM image_cache').fetchone()[0]
    img_dir = data_dir / 'images'
    files = sum(1 for p in img_dir.iterdir() if p.is_file()) if img_dir.is_dir() else 0
    return {'ready': ready, 'total': total, 'files': files}


def _save_image_to_disk(data_dir, cache_key, raw_bytes):
    mime, ext = sniff_image_format(raw_bytes)
    if not mime:
        raise ValueError('Not a valid supported raster image')
    img_dir = data_dir / 'images'
    img_dir.mkdir(parents=True, exist_ok=True)
    filename = f'{cache_key}{ext}'
    target = img_dir / filename
    tmp = img_dir / f'{cache_key}.tmp'
    tmp.write_bytes(raw_bytes)
    tmp.replace(target)
    return filename, mime


def _store_cache_row(connect_fn, cache_key, query, kind, status, filename='', mime='', source_url='', page_url='', title='', attribution=''):
    with connect_fn() as c:
        c.execute(
            '''INSERT OR REPLACE INTO image_cache
               (cache_key, query, kind, status, filename, mime, source_url, page_url, title, attribution, fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (cache_key, query, kind, status, filename, mime, source_url, page_url, title, attribution, int(time.time())),
        )


def _select_matching_show_note_urls(query, show_note_urls):
    if not query or not show_note_urls:
        return []
    q_tokens = [t.lower() for t in re.findall(r'[a-zA-Z0-9]+', query) if len(t) >= 3]
    if not q_tokens:
        return []
    scored = []
    seen = set()
    for raw in show_note_urls:
        if not raw or raw in seen or not is_safe_public_url(raw):
            continue
        seen.add(raw)
        u = urllib.parse.urlsplit(raw)
        host = (u.hostname or '').lower()
        path = (u.path or '').lower()
        # Skip binary downloads and giant forum redirect chains
        if any(path.endswith(ext) for ext in ('.xex', '.atr', '.zip', '.mp3', '.pdf', '.rom', '.bin')):
            continue
        if 'wikipedia.org' in host:
            continue
        score = 0
        for tok in q_tokens:
            if tok in host:
                score += 5
            elif tok in path:
                score += 2
        if score >= 5 or (score >= 2 and ('github.com' in host or 'atari' in host)):
            # Prefer root or clean project pages over deep forum pagination links
            if 'forums.' in host and 'topic/' not in path:
                score -= 2
            if not path or path == '/':
                score += 3
            scored.append((score, raw))
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return [u for _, u in scored[:3]]


def resolve_and_cache(
    connect_fn,
    data_dir,
    kind='topic',
    query='',
    direct_url='',
    wiki_url='',
    show_note_urls=None,
    reference_cache=None,
    allow_network=True,
):
    """Resolve an image for a bubble (episode, person, or object/topic) and cache it locally."""
    kind = (kind or 'topic').strip().lower()
    query = (query or '').strip()
    direct_url = (direct_url or '').strip()
    wiki_url = (wiki_url or '').strip()

    canonical_id = direct_url or wiki_url or query
    if not canonical_id:
        return {'status': 'miss', 'cache_key': '', 'cached': False}
    cache_key = make_cache_key(kind, canonical_id)

    with connect_fn() as c:
        existing = get_cached_entry(c, data_dir, cache_key)
    if existing:
        return existing

    if not allow_network:
        return {'status': 'unfetched', 'cache_key': cache_key, 'cached': False}

    lock = _key_lock(cache_key)
    with lock:
        with connect_fn() as c:
            existing = get_cached_entry(c, data_dir, cache_key)
        if existing:
            return existing

        candidate = None
        rate_limited = False

        with _NET_SEMAPHORE:
            # 1. Exact publisher episode artwork URL (always highest fidelity for episodes)
            if direct_url and is_safe_public_url(direct_url):
                candidate = {
                    'image_url': direct_url,
                    'page_url': direct_url,
                    'title': query or 'Episode artwork',
                    'attribution': 'Publisher episode artwork · ANTIC RSS',
                }

            # 2. Pre-resolved local reference-images.json entry for exact Wikipedia URL
            if not candidate and wiki_url and reference_cache:
                ref = reference_cache.get(wiki_url)
                if isinstance(ref, dict) and ref.get('status') == 'ready' and ref.get('image'):
                    candidate = {
                        'image_url': ref['image'],
                        'page_url': ref.get('source') or wiki_url,
                        'title': ref.get('title') or query,
                        'attribution': f"Wikimedia · {ref.get('artist', 'Wikipedia')} ({ref.get('license', '')})".strip(),
                    }

            # 3. Exact linked Wikipedia article summary API
            if not candidate and wiki_url:
                host, title = _wiki_url_to_title(wiki_url)
                if host and title:
                    try:
                        candidate = _wiki_rest_summary(title, host=host)
                    except _RateLimited:
                        rate_limited = True
                    except Exception:
                        pass

            # 4. Show-note official project websites matching the query (e.g. fujinet.online for "FujiNet")
            if not candidate and query and show_note_urls:
                q_tokens = re.findall(r'[a-zA-Z0-9]+', query)
                for site_url in _select_matching_show_note_urls(query, show_note_urls):
                    cand = _extract_page_image_candidate(site_url, q_tokens)
                    if cand:
                        candidate = cand
                        break

            # 5. Wikipedia + Wikimedia Commons lookup for people and objects/topics
            if not candidate and query:
                try:
                    candidate = _wiki_search_image(query, kind=kind)
                except _RateLimited:
                    rate_limited = True
                except Exception:
                    pass

            # Download and cache the chosen candidate image on disk
            if candidate and candidate.get('image_url'):
                try:
                    raw, _, final_img_url = _open_url(
                        candidate['image_url'],
                        accept='image/webp,image/png,image/jpeg,image/gif,image/*;q=0.8',
                        max_bytes=MAX_IMAGE_BYTES,
                        timeout=REQUEST_TIMEOUT,
                    )
                    filename, mime = _save_image_to_disk(data_dir, cache_key, raw)
                    _store_cache_row(
                        connect_fn,
                        cache_key=cache_key,
                        query=query,
                        kind=kind,
                        status='ready',
                        filename=filename,
                        mime=mime,
                        source_url=final_img_url,
                        page_url=candidate.get('page_url') or '',
                        title=candidate.get('title') or query,
                        attribution=candidate.get('attribution') or '',
                    )
                    return {
                        'status': 'ready',
                        'cache_key': cache_key,
                        'image_url': f'/api/image/{cache_key}',
                        'source_url': final_img_url,
                        'page_url': candidate.get('page_url') or '',
                        'title': candidate.get('title') or query,
                        'attribution': candidate.get('attribution') or '',
                        'cached': False,
                    }
                except urllib.error.HTTPError as err:
                    if err.code == 429 and 'wikimedia.org' in candidate['image_url']:
                        _note_wiki_rate_limit(err)
                        rate_limited = True
                except Exception:
                    pass

        if rate_limited:
            return {'status': 'rate_limited', 'cache_key': cache_key, 'cached': False}

        _store_cache_row(
            connect_fn,
            cache_key=cache_key,
            query=query,
            kind=kind,
            status='miss',
        )
        return {'status': 'miss', 'cache_key': cache_key, 'cached': False}
