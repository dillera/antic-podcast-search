"""Build a static, attributed artwork catalog from saved RSS; no network or DB access."""
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
ITUNES = '{http://www.itunes.com/dtds/podcast-1.0.dtd}'

def safe_url(value):
    try:
        url = urlsplit(value or '')
        if url.scheme == 'https' and url.hostname and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return None

def catalog(payload):
    channel = ET.fromstring(payload).find('channel')
    result = {'source':'ANTIC The Atari 8-bit Podcast · publisher RSS', 'episodes':{}, 'total':0}
    if channel is None: return result
    for item in channel.findall('item'):
        result['total'] += 1
        guid = (item.findtext('guid') or '').strip()
        image = item.find(ITUNES+'image')
        url = safe_url(image.get('href')) if image is not None else None
        if not guid or not url: continue
        result['episodes'][guid] = {'url':url, 'kind':'Episode artwork',
            'source':safe_url(item.findtext('link')),
            'credit':'Publisher-provided via ANTIC RSS; photographer/artist credit not supplied in feed.'}
    return result

def embed(page, data, element_id="artwork-data"):
    # Escape HTML delimiters so even hostile feed strings cannot close the JSON script.
    encoded = json.dumps(data,ensure_ascii=True).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    block = '<script type="application/json" id="'+element_id+'">'+encoded+'</script>'
    pattern = r'<script type="application/json" id="'+re.escape(element_id)+r'">.*?</script>'
    if re.search(pattern,page,re.S): return re.sub(pattern,lambda _:block,page,flags=re.S)
    return page.replace('<script src="/app.js">',block+'<script src="/app.js">')

if __name__ == '__main__':
    data = catalog((ROOT/'data/feed.xml').read_bytes())
    page = ROOT/'static/index.html'
    page.write_text(embed(page.read_text(),data))
    print(f"Cataloged {len(data['episodes'])} episode artworks across {data['total']} items. No subject identities inferred.")
