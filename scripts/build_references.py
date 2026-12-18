"""Exact Wikipedia links -> attributed Commons images. No SQLite or audio access.
Default: inspect saved links and rebuild static catalog using cached metadata.
--fetch: explicitly request public Wikipedia/Commons JSON metadata (no image downloads).
"""
import argparse
import json
import re
import time
import urllib.request
import urllib.error
from datetime import timezone, datetime
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urlsplit, unquote, quote, urlencode
from pathlib import Path
from scripts.build_artwork import ROOT, embed

class Markup(HTMLParser):
    def __init__(self): super().__init__(convert_charrefs=True); self.links=[]; self.text=[]
    def handle_starttag(self, tag, attrs):
        if tag=='a': self.links.extend(v for k,v in attrs if k=='href' and v)
    def handle_data(self, data): self.text.append(data)

def plain(value):
    p=Markup(); p.feed(value or ''); return ' '.join(' '.join(p.text).split())

def article_url(raw):
    try:
        u=urlsplit(raw)
        if u.scheme not in ('http','https') or u.username or u.password or u.port: return None
        if not re.fullmatch(r'[a-z]{2,12}\.wikipedia\.org',u.hostname or ''): return None
        if not u.path.startswith('/wiki/'): return None
        title=unquote(u.path[6:]).replace('_',' ').strip()
        if not title or ':' in title: return None
        return 'https://'+u.hostname+'/wiki/'+quote(title.replace(' ','_'),safe='()-,.')
    except ValueError: return None

def candidates(payload):
    result={}
    for item in ET.fromstring(payload).findall('./channel/item'):
        guid=(item.findtext('guid') or '').strip()
        p=Markup()
        for tag in ('description','{http://purl.org/rss/1.0/modules/content/}encoded'):
            p.feed(item.findtext(tag,''))
        links=sorted({url for raw in p.links if (url:=article_url(raw))})
        if guid and links: result[guid]=links
    return result

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): raise ValueError('Unexpected API redirect; skipped')

class RateLimited(Exception):
    def __init__(self, retry_after=None):
        self.retry_after = retry_after
        super().__init__('HTTP 429 Too Many Requests')


def retry_deadline(value, now):
    """Retry-After supports integer seconds or an HTTP date; otherwise wait an hour."""
    if value:
        value = value.strip()
        if re.fullmatch(r'[0-9]+', value):
            try: return now + int(value)
            except (ValueError, OverflowError): pass
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None: date = date.replace(tzinfo=timezone.utc)
            return max(now, date.timestamp())
        except (ValueError, TypeError, OverflowError): pass
    return now + 3600


def api(host, **params):
    url='https://'+host+'/w/api.php?'+urlencode({'action':'query','format':'json','formatversion':2,**params})
    req=urllib.request.Request(url,headers={'User-Agent':'ANTIC-local-reference-catalog/1.0'})
    try:
        with urllib.request.build_opener(NoRedirect).open(req,timeout=25) as response:
            data=json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 429:
            retry_after = error.headers.get('Retry-After') if error.headers else None
            error.close()
            raise RateLimited(retry_after) from error
        raise
    if 'error' in data: raise ValueError(data['error'].get('info','API error'))
    return data

def only_page(data):
    pages=data.get('query',{}).get('pages',[])
    if len(pages)!=1 or 'missing' in pages[0] or 'invalid' in pages[0]: raise ValueError('Article/file absent or ambiguous')
    return pages[0]

def attributed_image(page, file_page):
    if 'disambiguation' in page.get('pageprops',{}): raise ValueError('Disambiguation article; no image selected')
    infos=file_page.get('imageinfo',[])
    if len(infos)!=1: raise ValueError('No unique Commons image metadata')
    info=infos[0]; meta=info.get('extmetadata',{})
    def field(name): return plain(meta.get(name,{}).get('value',''))
    artist=field('Artist'); license_name=field('LicenseShortName'); license_url=field('LicenseUrl')
    if license_url.startswith('//'): license_url='https:'+license_url
    u=urlsplit(license_url)
    if not artist or not license_name or u.scheme!='https' or u.hostname!='creativecommons.org' or not re.fullmatch(r'/(licenses/(by|by-sa)/[0-9.]+|publicdomain/(zero|mark)/1\.0)/?',u.path):
        raise ValueError('Missing attribution or unsupported/unclear license')
    image=info.get('thumburl',''); source=info.get('descriptionurl','')
    if urlsplit(image).scheme!='https' or urlsplit(image).hostname!='upload.wikimedia.org': raise ValueError('No Wikimedia thumbnail')
    if urlsplit(source).scheme!='https' or urlsplit(source).hostname!='commons.wikimedia.org': raise ValueError('Not a Commons source file')
    return {'title':page['title'],'image':image,'source':source,'artist':artist,'credit':field('Credit'),'license':license_name,'license_url':license_url}

def resolve(url):
    u=urlsplit(url); title=unquote(u.path[6:])
    page=only_page(api(u.hostname,titles=title,redirects=1,prop='pageimages|pageprops',piprop='name',pilicense='free'))
    if 'disambiguation' in page.get('pageprops',{}): raise ValueError('Disambiguation article; skipped')
    filename=page.get('pageimage')
    if not filename: raise ValueError('No free lead image supplied by article')
    file_page=only_page(api('commons.wikimedia.org',titles='File:'+filename,prop='imageinfo',iiprop='url|extmetadata',iiurlwidth=400))
    return attributed_image(page,file_page)

def save_json(path, value):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(value,indent=2))
    temp.replace(path)


def populate(links, cache, cache_path, cooldown_path, retry_errors=False, limit=0):
    """Stop globally on 429, including a Commons request inside an article lookup."""
    now = time.time()
    if cooldown_path.exists():
        cooldown = json.loads(cooldown_path.read_text())
        if now < cooldown['retry_at']:
            return 0, f"Rate-limit cooldown active until {cooldown['retry_at_utc']}. No requests made; retry manually later."
    count = 0
    for url in sorted({u for values in links.values() for u in values}):
        if url in cache and not (retry_errors and cache[url]['status']=='unavailable'): continue
        if limit and count >= limit: break
        count += 1
        try:
            cache[url]={'status':'ready',**resolve(url)}
        except RateLimited as error:
            deadline=retry_deadline(error.retry_after,time.time())
            try: display=datetime.fromtimestamp(deadline,timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError): display=f'Unix timestamp {deadline}'
            # Persist the gate first: a subsequent invocation must not evade Retry-After.
            save_json(cooldown_path,{'retry_at':deadline,'retry_at_utc':display,'retry_after':error.retry_after})
            cache[url]={'status':'unavailable','reason':'HTTP 429: rate limited; retry manually after cooldown'}
            save_json(cache_path,cache)
            return count, f"HTTP 429: stopped immediately. Do not retry before {display}. Cached successes preserved; use --retry-errors later."
        except Exception as error:
            cache[url]={'status':'unavailable','reason':str(error)[:300]}
        save_json(cache_path,cache)
        time.sleep(.25)
    return count, None


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--fetch',action='store_true');parser.add_argument('--limit',type=int,default=0,help='Limit article lookups (each may use two API requests); 0 means all');parser.add_argument('--retry-errors',action='store_true');args=parser.parse_args()
    links=candidates((ROOT/'data/feed.xml').read_bytes())
    cache_path=ROOT/'data/reference-images.json'
    cache=json.loads(cache_path.read_text()) if cache_path.exists() else {}
    count, stopped = (0, None)
    if args.fetch:
        count, stopped = populate(links,cache,cache_path,ROOT/'data/reference-cooldown.json',args.retry_errors,args.limit)
    episodes={guid:[{'article':url,**cache.get(url,{'status':'not fetched'})} for url in urls] for guid,urls in links.items()}
    ready=sum(any(x['status']=='ready' for x in refs) for refs in episodes.values())
    data={'episodes':episodes,'linked_episodes':len(episodes),'unique_articles':len({u for v in links.values() for u in v}),'illustrated_episodes':ready}
    target=ROOT/'static/index.html';target.write_text(embed(target.read_text(),data,'reference-data'))
    print(f'{len(episodes)} episodes with exact article links; {data["unique_articles"]} unique articles; {ready} episodes with attributed images. {count} article lookups attempted.')
    if stopped: print(stopped)
    return 2 if stopped else 0

if __name__=='__main__': raise SystemExit(main())
