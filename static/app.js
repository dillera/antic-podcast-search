const $ = s => document.querySelector(s);
const SVG_NS = 'http://www.w3.org/2000/svg';

let status = {};
let graphData = null;
let listResults = [];
let searchMode = 'all';
let viewMode = 'graph';
let expandAllNodes = false;
let modalData = null;

const QUEUE_STORAGE = 'antic_playback_queue_v1';
const FAV_COOKIE = 'antic_favs_v1';
let playQueue = [];
let playIndex = -1;
let playRate = 1;
let clipSkim = false;
let clipLimit = null;

// Cookie-backed user favorites (never persisted on the server)
let favOrder = []; // e.g. ['c829', 'e76'] newest-first
let favKeys = new Set();
const favCache = new Map(); // favKey -> hydrated clip/episode object
let toastTimer = null;

let selectedNodeId = null;
let playingKey = null; // `${episode_id}:${start ?? 'full'}`

// Interactive graph layout & viewport state
let layoutNodes = [];
let layoutEdges = [];
let nodeById = new Map();
let viewTransform = { x: 0, y: 0, k: 1 };
let graphGeneration = 0;

// Client-side memory cache of resolved /api/image/<key> entries
const imageRegistry = new Map();
const imageInflight = new Map();
let cachedImagesCount = 0;

const DEFAULT_MAX_EPISODES = 26;

/* ==================== UTILITIES ==================== */

function node(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  return el;
}

function fmtTime(s) {
  const n = Math.max(0, Math.floor(Number(s) || 0));
  const h = Math.floor(n / 3600);
  const m = Math.floor((n % 3600) / 60);
  const sec = String(n % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

function fmtDate(pub) {
  if (!pub) return '';
  const d = new Date(pub);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function hashHue(str) {
  let h = 0;
  for (const ch of String(str || 'antic')) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return h;
}

function highlightNode(tag, text, query, cls) {
  const el = node(tag, '', cls);
  const tokens = (query || '').match(/\w+/g);
  if (!tokens || !tokens.length) {
    el.textContent = text || '';
    return el;
  }
  const unique = [...new Set(tokens.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))].sort((a, b) => b.length - a.length);
  const re = new RegExp(`(${unique.join('|')})`, 'ig');
  const parts = String(text || '').split(re);
  for (let i = 0; i < parts.length; i++) {
    if (!parts[i]) continue;
    if (i % 2 === 1) el.append(node('mark', parts[i]));
    else el.append(document.createTextNode(parts[i]));
  }
  return el;
}

async function request(url, body) {
  const r = await fetch(
    url,
    body !== undefined
      ? {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-ANTIC-Local': '1' },
          body: JSON.stringify(body),
        }
      : {}
  );
  const data = await r.json();
  if (!r.ok) throw Error(data.error || 'Request failed.');
  return data;
}

/* ==================== VECTOR ICONS FOR EVERY BUBBLE ==================== */

function iconColorFor(entityType) {
  switch (entityType) {
    case 'person': return '#8ab8ff';
    case 'hardware': return '#daef83';
    case 'game': return '#f59b7c';
    case 'clip': return '#f6c967';
    case 'show':
    case 'topic': return '#64d6c4';
    default: return '#b9d8b2';
  }
}

function createCategoryIconGroup(entityType, r) {
  const color = iconColorFor(entityType);
  const g = svgEl('g', {
    class: 'node-icon-group',
    stroke: color,
    fill: 'none',
    'stroke-width': 1.9,
    'stroke-linecap': 'round',
    'stroke-linejoin': 'round',
  });
  const s = (r * 0.82) / 16;
  g.setAttribute('transform', `scale(${s.toFixed(3)})`);

  if (entityType === 'person') {
    g.append(
      svgEl('circle', { cx: 0, cy: -5, r: 4.5, fill: color, 'fill-opacity': 0.22 }),
      svgEl('path', { d: 'M -8.5 9.5 C -8.5 4.2 -4.8 1.8 0 1.8 C 4.8 1.8 8.5 4.2 8.5 9.5', fill: color, 'fill-opacity': 0.16 }),
      svgEl('circle', { cx: 7.5, cy: -6.5, r: 1.6, fill: color, stroke: 'none' })
    );
  } else if (entityType === 'hardware') {
    g.append(
      svgEl('rect', { x: -7, y: -7, width: 14, height: 14, rx: 2.5, fill: color, 'fill-opacity': 0.16 }),
      svgEl('rect', { x: -3.2, y: -3.2, width: 6.4, height: 6.4, rx: 1, fill: color, 'fill-opacity': 0.55, stroke: 'none' }),
      svgEl('path', { d: 'M -4 -10.5 V -7 M 0 -10.5 V -7 M 4 -10.5 V -7 M -4 7 V 10.5 M 0 7 V 10.5 M 4 7 V 10.5 M -10.5 -4 H -7 M -10.5 0 H -7 M -10.5 4 H -7 M 7 -4 H 10.5 M 7 0 H 10.5 M 7 4 H 10.5' })
    );
  } else if (entityType === 'game') {
    // Classic Atari CX40 joystick
    g.append(
      svgEl('rect', { x: -8.5, y: 2.5, width: 17, height: 7, rx: 2, fill: color, 'fill-opacity': 0.2 }),
      svgEl('path', { d: 'M 0 2.5 V -7.5' }),
      svgEl('circle', { cx: 0, cy: -8.2, r: 2.4, fill: color }),
      svgEl('circle', { cx: -5.3, cy: 5.8, r: 1.5, fill: '#ff7d6b', stroke: 'none' })
    );
  } else if (entityType === 'clip') {
    // Glowing audio waveform bars
    g.append(
      svgEl('path', { d: 'M -8 -2 V 2 M -4 -6 V 6 M 0 -9 V 9 M 4 -5 V 5 M 8 -3 V 3', 'stroke-width': 2.4 })
    );
  } else if (entityType === 'show' || entityType === 'topic') {
    // Atari-Fuji inspired emblem
    g.append(
      svgEl('path', { d: 'M 0 -9.5 V 9.5', 'stroke-width': 2.5 }),
      svgEl('path', { d: 'M -3.5 -9.5 C -3.5 0 -5 6.5 -10 9.5', 'stroke-width': 2.2 }),
      svgEl('path', { d: 'M 3.5 -9.5 C 3.5 0 5 6.5 10 9.5', 'stroke-width': 2.2 })
    );
  } else {
    // Retro podcast microphone
    g.append(
      svgEl('rect', { x: -3.6, y: -9.5, width: 7.2, height: 11.5, rx: 3.6, fill: color, 'fill-opacity': 0.22 }),
      svgEl('path', { d: 'M -7 -1.5 A 7 7 0 0 0 7 -1.5 M 0 5.5 V 10 M -4 10 H 4' })
    );
  }
  return g;
}

function makeHtmlIconSvg(entityType) {
  const svg = svgEl('svg', { viewBox: '-14 -14 28 28', 'aria-hidden': 'true' });
  svg.append(createCategoryIconGroup(entityType, 16));
  return svg;
}

function renderAvatarInto(container, imgInfo, entityType, altText) {
  container.replaceChildren();
  const resolved = getResolvedImage(imgInfo);
  if (resolved && resolved.status === 'ready' && resolved.image_url) {
    const img = document.createElement('img');
    img.src = resolved.image_url;
    img.alt = altText || '';
    img.decoding = 'async';
    img.onerror = () => {
      container.replaceChildren(makeHtmlIconSvg(entityType));
    };
    container.append(img);
  } else {
    container.append(makeHtmlIconSvg(entityType));
  }
}

/* ==================== AUTOMATIC IMAGE RESOLVER & CACHE ==================== */

function getResolvedImage(imgInfo) {
  if (!imgInfo) return null;
  if (imgInfo.status === 'ready' && imgInfo.image_url) {
    if (imgInfo.cache_key) imageRegistry.set(imgInfo.cache_key, imgInfo);
    return imgInfo;
  }
  if (imgInfo.cache_key && imageRegistry.has(imgInfo.cache_key)) {
    return imageRegistry.get(imgInfo.cache_key);
  }
  return imgInfo;
}

function applyImageToNodes(cacheKey, resolved) {
  if (!resolved || resolved.status !== 'ready' || !resolved.image_url) return;
  document.querySelectorAll(`[data-img-key="${cacheKey}"]`).forEach(imgEl => {
    if (imgEl.tagName.toLowerCase() === 'image') {
      if (imgEl.getAttribute('href') !== resolved.image_url) {
        const parent = imgEl.closest('.g-node');
        const ic = parent ? parent.querySelector('.node-icon-group') : null;
        imgEl.onload = () => {
          imgEl.classList.add('loaded');
          if (ic) ic.style.opacity = '0.08';
        };
        imgEl.onerror = () => {
          imgEl.classList.remove('loaded');
          if (ic) ic.style.opacity = '1';
        };
        imgEl.setAttribute('href', resolved.image_url);
      }
    } else if (imgEl.classList.contains('card-avatar')) {
      renderAvatarInto(imgEl, resolved, imgEl.dataset.entityType || 'episode', imgEl.dataset.alt || '');
    }
  });

  // Update inspector if currently showing this image
  if (selectedNodeId && nodeById.has(selectedNodeId)) {
    const sel = nodeById.get(selectedNodeId);
    if (sel.image?.cache_key === cacheKey) {
      sel.image = { ...sel.image, ...resolved };
      renderAvatarInto($('#insp-avatar'), sel.image, sel.entity_type, sel.title || sel.label);
      syncInspectorCredit(sel.image);
    }
  }
  // Update player thumb if currently playing this episode
  const cur = playQueue[playIndex];
  if (cur && cur.image_key === cacheKey) {
    cur.image_url = resolved.image_url;
    renderAvatarInto($('#player-thumb'), resolved, cur.entity_type || 'episode', cur.title);
  }
}

async function resolveSingleImage(imgInfo) {
  if (!imgInfo || !imgInfo.cache_key) return null;
  const key = imgInfo.cache_key;
  if (imageRegistry.has(key)) return imageRegistry.get(key);
  if (imageInflight.has(key)) return imageInflight.get(key);

  const qs = new URLSearchParams();
  if (imgInfo.kind) qs.set('kind', imgInfo.kind);
  if (imgInfo.q) qs.set('q', imgInfo.q);
  if (imgInfo.episode_id) qs.set('episode_id', String(imgInfo.episode_id));

  const promise = request(`/api/image/resolve?${qs.toString()}`)
    .then(res => {
      if (res.status === 'ready' || res.status === 'miss') {
        imageRegistry.set(key, res);
        if (res.status === 'ready') {
          if (!res.cached) {
            cachedImagesCount += 1;
            $('#cache-pill').textContent = `${cachedImagesCount.toLocaleString()} images cached`;
          }
          applyImageToNodes(key, res);
        }
      }
      return res;
    })
    .catch(() => null)
    .finally(() => {
      imageInflight.delete(key);
    });

  imageInflight.set(key, promise);
  return promise;
}

function kickOffAutoImages(items, generation) {
  if (!$('#auto-images').checked) return;
  const seen = new Set();
  const queue = [];
  for (const item of items) {
    const img = item?.image;
    if (!img || !img.cache_key) continue;
    const cached = getResolvedImage(img);
    if (cached && cached.status === 'ready') {
      applyImageToNodes(img.cache_key, cached);
      continue;
    }
    if (!img.resolve || seen.has(img.cache_key)) continue;
    if (imageRegistry.has(img.cache_key)) continue;
    seen.add(img.cache_key);
    queue.push(img);
  }
  if (!queue.length) return;

  const CONCURRENCY = 4;
  let cursor = 0;
  async function worker() {
    while (cursor < queue.length) {
      if (generation !== graphGeneration) return;
      const job = queue[cursor++];
      await resolveSingleImage(job);
    }
  }
  for (let i = 0; i < Math.min(CONCURRENCY, queue.length); i++) {
    worker();
  }
}

/* ==================== AUDIO PLAYBACK QUEUE ==================== */

function makePlaybackKey(id, start) {
  return `${id}:${start === null || start === undefined ? 'full' : Math.floor(Number(start))}`;
}

function loadSavedQueue() {
  try {
    const raw = JSON.parse(localStorage.getItem(QUEUE_STORAGE) || 'null');
    if (raw && Array.isArray(raw.items)) {
      playQueue = raw.items;
      playIndex = typeof raw.index === 'number' ? raw.index : -1;
      playRate = Number(raw.rate) || 1;
      clipSkim = Boolean(raw.clipSkim);
    }
  } catch (_) {}
  $('#play-rate').value = String(playRate);
  $('#clip-skim').checked = clipSkim;
  renderPlaybackQueue();
  if (playQueue.length && playIndex >= 0 && playIndex < playQueue.length) {
    syncPlayerHeader(playQueue[playIndex]);
    $('#player').hidden = false;
  }
}

function saveQueue() {
  try {
    localStorage.setItem(
      QUEUE_STORAGE,
      JSON.stringify({ items: playQueue, index: playIndex, rate: playRate, clipSkim })
    );
  } catch (_) {}
}

function makeQueueItem(r) {
  const eid = r.episode_id ?? r.id;
  const src = r.local_audio ? `/api/audio/${eid}` : r.audio;
  const img = getResolvedImage(r.image);
  const segId = r.seg_id !== undefined && r.seg_id !== null ? Number(r.seg_id) : null;
  return {
    key: `${eid}:${r.start ?? 'full'}:${Date.now()}:${Math.random().toString(36).slice(2, 6)}`,
    id: eid,
    episode_id: eid,
    seg_id: segId,
    title: r.title,
    audio: r.audio,
    src,
    start: r.start === null || r.start === undefined ? null : Number(r.start),
    approx: Boolean(r.approx),
    kind: r.kind || (r.start === null || r.start === undefined ? 'metadata' : 'transcript'),
    snippet: (r.blurb || r.text || '').slice(0, 140),
    blurb: (r.blurb || r.text || '').slice(0, 140),
    entity_type: r.entity_type || 'episode',
    image_key: img?.cache_key || '',
    image_url: img?.status === 'ready' ? img.image_url : '',
  };
}

function syncPlayerHeader(item) {
  if (!item) return;
  $('#playtitle').textContent = item.title;
  $('#playkind').textContent =
    item.start === null
      ? 'EPISODE · PLAYING FROM BEGINNING'
      : item.approx
        ? `SPOKEN CLIP (~30s) · ${fmtTime(item.start)}`
        : `SPOKEN CLIP · ${fmtTime(item.start)}`;
  $('#playsnippet').textContent = item.snippet || '';
  $('#playpos').textContent = playQueue.length ? `Queue ${playIndex + 1} / ${playQueue.length}` : '';
  const imgInfo = item.image_url
    ? { status: 'ready', image_url: item.image_url, cache_key: item.image_key }
    : item.image_key && imageRegistry.has(item.image_key)
      ? imageRegistry.get(item.image_key)
      : null;
  renderAvatarInto($('#player-thumb'), imgInfo, item.entity_type || 'episode', item.title);
  syncPlayerFavAndShare(item);
}

function highlightPlayingGraphNodes() {
  document.querySelectorAll('.g-node.is-playing').forEach(el => el.classList.remove('is-playing'));
  document.querySelectorAll('.g-edge.is-playing').forEach(el => el.classList.remove('is-playing'));
  if (!playingKey) return;

  const activeNodeIds = new Set();
  for (const n of layoutNodes) {
    if (n.type === 'hub' || n.type === 'topic') continue;
    const nk = makePlaybackKey(n.episode_id, n.start);
    if (nk === playingKey) {
      activeNodeIds.add(n.id);
      if (n.parent_id) activeNodeIds.add(n.parent_id);
    }
  }
  // If no exact timestamp node matched, fall back to matching episode node
  if (!activeNodeIds.size) {
    const playEpId = Number(String(playingKey).split(':')[0]);
    for (const n of layoutNodes) {
      if (n.type === 'episode' && n.episode_id === playEpId) activeNodeIds.add(n.id);
    }
  }
  for (const id of activeNodeIds) {
    const el = document.querySelector(`.g-node[data-id="${id}"]`);
    if (el) el.classList.add('is-playing');
  }
  layoutEdges.forEach((e, idx) => {
    if (activeNodeIds.has(e.target) && (e.source === 'hub' || activeNodeIds.has(e.source))) {
      const edgeEl = document.querySelector(`.g-edge[data-edge-idx="${idx}"]`);
      if (edgeEl) edgeEl.classList.add('is-playing');
    }
  });
}

function playQueueIndex(idx, autoplay = true) {
  if (idx < 0 || idx >= playQueue.length) return;
  playIndex = idx;
  const item = playQueue[idx];
  const audio = $('audio');
  $('#player').hidden = false;
  syncPlayerHeader(item);
  playingKey = makePlaybackKey(item.id, item.start);
  highlightPlayingGraphNodes();
  clipLimit = clipSkim && item.start !== null ? item.start + 45 : null;
  saveQueue();
  renderPlaybackQueue();

  const targetStart = item.start ?? 0;
  if (item.seg_id) {
    setBrowserUrl(`/clip/${item.seg_id}`, $('#query').value.trim());
  }
  const src = item.src || item.audio;
  const seekAndPlay = () => {
    try { audio.currentTime = targetStart; } catch (_) {}
    audio.playbackRate = playRate;
    if (autoplay) audio.play().catch(() => {});
  };
  if (audio.dataset.src === src && audio.readyState >= 1) {
    seekAndPlay();
  } else {
    audio.dataset.src = src;
    audio.src = src;
    audio.addEventListener('loadedmetadata', seekAndPlay, { once: true });
    audio.load();
  }
}

function playNow(r) {
  if (!r || !r.audio) return;
  const item = makeQueueItem(r);
  if (playIndex >= 0 && playIndex < playQueue.length) {
    playQueue.splice(playIndex + 1, 0, item);
    playQueueIndex(playIndex + 1, true);
  } else {
    playQueue.push(item);
    playQueueIndex(playQueue.length - 1, true);
  }
}

function enqueue(r, next = false) {
  if (!r || !r.audio) return false;
  const item = makeQueueItem(r);
  if (next && playIndex >= 0 && playIndex < playQueue.length) {
    playQueue.splice(playIndex + 1, 0, item);
  } else {
    playQueue.push(item);
  }
  $('#player').hidden = false;
  if (playIndex === -1) {
    playIndex = 0;
    syncPlayerHeader(playQueue[0]);
  } else {
    syncPlayerHeader(playQueue[playIndex]);
  }
  saveQueue();
  renderPlaybackQueue();
  return true;
}

function removeQueueItem(idx) {
  if (idx < 0 || idx >= playQueue.length) return;
  const wasCurrent = idx === playIndex;
  playQueue.splice(idx, 1);
  if (!playQueue.length) {
    playIndex = -1;
    playingKey = null;
    $('audio').pause();
    clipLimit = null;
    highlightPlayingGraphNodes();
  } else if (wasCurrent) {
    playIndex = Math.min(idx, playQueue.length - 1);
    playQueueIndex(playIndex, !$('audio').paused);
  } else if (idx < playIndex) {
    playIndex -= 1;
  }
  if (playIndex >= 0 && playQueue[playIndex]) syncPlayerHeader(playQueue[playIndex]);
  saveQueue();
  renderPlaybackQueue();
}

function moveQueueItem(from, to) {
  if (to < 0 || to >= playQueue.length || from === to) return;
  const [moved] = playQueue.splice(from, 1);
  playQueue.splice(to, 0, moved);
  if (playIndex === from) playIndex = to;
  else if (from < playIndex && to >= playIndex) playIndex -= 1;
  else if (from > playIndex && to <= playIndex) playIndex += 1;
  if (playIndex >= 0 && playQueue[playIndex]) syncPlayerHeader(playQueue[playIndex]);
  saveQueue();
  renderPlaybackQueue();
}

function renderPlaybackQueue() {
  $('#queue-count').textContent = String(playQueue.length);
  $('#queue-count-top').textContent = String(playQueue.length);
  $('#queue-drawer-title').textContent = `Up Next (${playQueue.length})`;
  $('#btn-prev').disabled = playIndex <= 0;
  $('#btn-next').disabled = playIndex < 0 || playIndex >= playQueue.length - 1;
  const list = $('#queue-list');
  list.replaceChildren();
  if (!playQueue.length) {
    list.append(node('li', 'Your audio queue is empty. Click any bubble to play or "+ Queue" to line up clips.', 'queue-empty'));
    return;
  }
  let dragFrom = -1;
  playQueue.forEach((item, idx) => {
    const li = node('li', '', 'queue-item' + (idx === playIndex ? ' current' : ''));
    li.draggable = true;
    li.ondragstart = () => { dragFrom = idx; li.classList.add('dragging'); };
    li.ondragend = () => { li.classList.remove('dragging'); };
    li.ondragover = e => { e.preventDefault(); };
    li.ondrop = e => {
      e.preventDefault();
      if (dragFrom !== -1 && dragFrom !== idx) moveQueueItem(dragFrom, idx);
      dragFrom = -1;
    };

    const main = node('div', '', 'qi-main');
    main.onclick = () => playQueueIndex(idx, true);
    const metaLabel =
      (idx === playIndex ? '▶ PLAYING · ' : `#${idx + 1} · `) +
      (item.start === null ? '0:00 (full episode)' : (item.approx ? '~' : '') + fmtTime(item.start));
    main.append(node('span', metaLabel, 'qi-meta'), node('span', item.title, 'qi-title'));
    if (item.snippet) main.append(node('span', item.snippet, 'qi-snip'));

    const acts = node('div', '', 'qi-actions');
    const up = node('button', '↑', 'secondary');
    up.type = 'button';
    up.disabled = idx === 0;
    up.onclick = e => { e.stopPropagation(); moveQueueItem(idx, idx - 1); };
    const down = node('button', '↓', 'secondary');
    down.type = 'button';
    down.disabled = idx === playQueue.length - 1;
    down.onclick = e => { e.stopPropagation(); moveQueueItem(idx, idx + 1); };
    const del = node('button', '✕', 'secondary');
    del.type = 'button';
    del.onclick = e => { e.stopPropagation(); removeQueueItem(idx); };
    acts.append(up, down, del);
    li.append(main, acts);
    list.append(li);
  });
}

const audioEl = $('audio');
audioEl.addEventListener('ended', () => {
  if (playIndex + 1 < playQueue.length) playQueueIndex(playIndex + 1, true);
});
audioEl.addEventListener('timeupdate', () => {
  if (clipLimit !== null && audioEl.currentTime >= clipLimit) {
    clipLimit = null;
    if (playIndex + 1 < playQueue.length) playQueueIndex(playIndex + 1, true);
    else audioEl.pause();
  }
});
audioEl.addEventListener('ratechange', () => {
  playRate = audioEl.playbackRate;
  saveQueue();
});

$('#btn-prev').onclick = () => { if (playIndex > 0) playQueueIndex(playIndex - 1, true); };
$('#btn-next').onclick = () => { if (playIndex + 1 < playQueue.length) playQueueIndex(playIndex + 1, true); };
$('#btn-back15').onclick = () => { audioEl.currentTime = Math.max(0, (audioEl.currentTime || 0) - 15); };
$('#btn-fwd30').onclick = () => { audioEl.currentTime = (audioEl.currentTime || 0) + 30; };
$('#play-rate').onchange = () => {
  playRate = Number($('#play-rate').value) || 1;
  audioEl.playbackRate = playRate;
  saveQueue();
};
$('#clip-skim').onchange = () => {
  clipSkim = $('#clip-skim').checked;
  const cur = playQueue[playIndex];
  clipLimit = clipSkim && cur && cur.start !== null ? cur.start + 45 : null;
  saveQueue();
};
function toggleQueueDrawer() {
  const drawer = $('#queue-drawer');
  drawer.hidden = !drawer.hidden;
  if (!drawer.hidden) {
    $('#favs-drawer').hidden = true;
    renderPlaybackQueue();
  }
}
$('#toggle-queue').onclick = toggleQueueDrawer;
$('#open-queue-top').onclick = toggleQueueDrawer;
$('#queue-close').onclick = () => { $('#queue-drawer').hidden = true; };
$('#queue-clear').onclick = () => {
  playQueue = [];
  playIndex = -1;
  playingKey = null;
  clipLimit = null;
  audioEl.pause();
  highlightPlayingGraphNodes();
  saveQueue();
  renderPlaybackQueue();
};
$('#close').onclick = () => {
  audioEl.pause();
  playingKey = null;
  highlightPlayingGraphNodes();
  $('#player').hidden = true;
  $('#queue-drawer').hidden = true;
};

/* ==================== NODE-AND-EDGE VISUAL GRAPH ==================== */

function computeGraphLayout(data) {
  const hub = { ...data.hub, x: 0, y: 0, r: 46, fixed: true };
  const allNodes = data.nodes || [];
  const allEdges = data.edges || [];

  // Apply clean density limit when not expanded so huge queries stay spacious & readable
  const episodeNodes = allNodes.filter(n => n.type === 'episode');
  const topicNodes = allNodes.filter(n => n.type === 'topic');
  const mentionNodes = allNodes.filter(n => n.type === 'mention');

  const showAll = expandAllNodes || !data.query || episodeNodes.length <= DEFAULT_MAX_EPISODES;
  const visibleEpisodes = showAll ? episodeNodes : episodeNodes.slice(0, DEFAULT_MAX_EPISODES);
  const visibleEpIds = new Set(visibleEpisodes.map(n => n.id));
  const visibleMentions = mentionNodes.filter(n => visibleEpIds.has(n.parent_id));

  const expandBtn = $('#graph-expand-all');
  if (data.query && episodeNodes.length > DEFAULT_MAX_EPISODES) {
    expandBtn.hidden = false;
    expandBtn.textContent = showAll
      ? `Show top ${DEFAULT_MAX_EPISODES}`
      : `Show all ${episodeNodes.length} episodes`;
  } else {
    expandBtn.hidden = true;
  }

  const placed = [hub];
  const placedMap = new Map([['hub', hub]]);

  if (!data.query) {
    // Explore constellation: inner ring = topics, outer ring = spotlight episodes
    const topicR = Math.max(255, topicNodes.length * 30);
    topicNodes.forEach((n, i) => {
      const a = (i / Math.max(1, topicNodes.length)) * Math.PI * 2 - Math.PI / 2;
      const item = {
        ...n,
        r: Math.min(34, 24 + Math.min(10, Math.sqrt(n.mention_count || 1) * 1.1)),
        x: Math.cos(a) * topicR,
        y: Math.sin(a) * topicR,
        targetR: topicR,
      };
      placed.push(item);
      placedMap.set(item.id, item);
    });

    const epR = topicR + 245;
    visibleEpisodes.forEach((n, i) => {
      const a = ((i + 0.5) / Math.max(1, visibleEpisodes.length)) * Math.PI * 2 - Math.PI / 2;
      const item = {
        ...n,
        r: 25,
        x: Math.cos(a) * epR,
        y: Math.sin(a) * epR,
        targetR: epR,
      };
      placed.push(item);
      placedMap.set(item.id, item);
    });
  } else {
    // Search constellation: spoken episodes on inner golden orbit, show-notes episodes on spaced outer rings,
    // and multi-mention spoken clips fanned outward around their parent episode!
    const spokenEps = visibleEpisodes.filter(n => n.spoken_count > 0);
    const notesEps = visibleEpisodes.filter(n => !n.spoken_count);

    // Place spoken episodes on inner orbit
    const spokenOrbit = spokenEps.length === 1 ? 235 : Math.max(250, spokenEps.length * 46);
    spokenEps.forEach((n, i) => {
      const a = (i / Math.max(1, spokenEps.length)) * Math.PI * 2 - Math.PI * 0.72;
      const radius = Math.min(36, 27 + Math.min(9, n.spoken_count * 1.1));
      const item = {
        ...n,
        r: radius,
        x: Math.cos(a) * spokenOrbit,
        y: Math.sin(a) * spokenOrbit,
        angle: a,
        targetR: spokenOrbit,
      };
      placed.push(item);
      placedMap.set(item.id, item);

      // Fan satellite spoken clip nodes outward from this episode
      const kids = visibleMentions.filter(m => m.parent_id === n.id);
      if (kids.length) {
        const arcSpan = Math.min(Math.PI * 1.45, Math.max(Math.PI * 0.55, kids.length * 0.28));
        const startA = a - arcSpan / 2;
        kids.forEach((m, kIdx) => {
          const frac = kids.length === 1 ? 0.5 : kIdx / (kids.length - 1);
          const ca = startA + frac * arcSpan;
          const tier = kids.length > 7 ? (kIdx % 2 === 0 ? 195 : 320) : 210;
          const kid = {
            ...m,
            r: 22,
            x: item.x + Math.cos(ca) * tier,
            y: item.y + Math.sin(ca) * tier,
            parentAnchorR: tier,
          };
          placed.push(kid);
          placedMap.set(kid.id, kid);
        });
      }
    });

    // Distribute show-notes episodes onto concentric rings so each bubble + blurb pill has generous space
    const ringCapacities = [12, 20, 28, 36, 44];
    const baseOuterR = spokenEps.length ? 360 : 285;
    let remaining = [...notesEps];
    let ringIdx = 0;
    while (remaining.length) {
      const cap = ringCapacities[ringIdx] || 48;
      const batch = remaining.splice(0, cap);
      const orbitR = baseOuterR + ringIdx * 215;
      // Avoid crowding directly behind the spoken cluster on ring 0
      const avoidAngle = spokenEps.length === 1 ? placedMap.get(spokenEps[0].id).angle : null;
      batch.forEach((n, i) => {
        let a;
        if (avoidAngle !== null && ringIdx === 0 && batch.length < cap) {
          // Spread across the 250-degree arc opposite the single big spoken cluster
          const span = Math.PI * 1.45;
          const start = avoidAngle + Math.PI - span / 2;
          a = start + (batch.length === 1 ? span / 2 : (i / (batch.length - 1)) * span);
        } else {
          a = ((i + ringIdx * 0.37) / Math.max(1, batch.length)) * Math.PI * 2 - Math.PI / 2;
        }
        const item = {
          ...n,
          r: 24,
          x: Math.cos(a) * orbitR,
          y: Math.sin(a) * orbitR,
          targetR: orbitR,
        };
        placed.push(item);
        placedMap.set(item.id, item);
      });
      ringIdx += 1;
    }
  }

  // Filter edges to visible nodes
  const visibleEdges = allEdges.filter(e => placedMap.has(e.source) && placedMap.has(e.target));

  // Gentle box-aware collision relaxation so no blurb pills overlap
  const ITERATIONS = 42;
  for (let iter = 0; iter < ITERATIONS; iter++) {
    for (let i = 0; i < placed.length; i++) {
      const a = placed[i];
      const aw = a.type === 'hub' ? 115 : a.type === 'mention' ? 92 : 98;
      const ah = a.type === 'hub' ? 88 : a.type === 'mention' ? 68 : 74;
      for (let j = i + 1; j < placed.length; j++) {
        const b = placed[j];
        const bw = b.type === 'hub' ? 115 : b.type === 'mention' ? 92 : 98;
        const bh = b.type === 'hub' ? 88 : b.type === 'mention' ? 68 : 74;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const minX = aw + bw;
        const minY = ah + bh;
        if (Math.abs(dx) < minX && Math.abs(dy) < minY) {
          const ox = minX - Math.abs(dx);
          const oy = minY - Math.abs(dy);
          const dist = Math.hypot(dx, dy) || 0.01;
          const push = Math.min(ox, oy) * 0.36;
          const ux = (dx / dist) * push;
          const uy = (dy / dist) * push;
          if (!a.fixed) { a.x -= ux; a.y -= uy; }
          if (!b.fixed) { b.x += ux; b.y += uy; }
        }
      }
    }
    // Soft radial / parent-tether pull
    for (const n of placed) {
      if (n.fixed) continue;
      if (n.parent_id && placedMap.has(n.parent_id)) {
        const p = placedMap.get(n.parent_id);
        const dx = n.x - p.x;
        const dy = n.y - p.y;
        const d = Math.hypot(dx, dy) || 1;
        const desired = n.parentAnchorR || 205;
        const pull = (desired - d) * 0.05;
        n.x += (dx / d) * pull;
        n.y += (dy / d) * pull;
      } else if (n.targetR) {
        const d = Math.hypot(n.x, n.y) || 1;
        const pull = (n.targetR - d) * 0.035;
        n.x += (n.x / d) * pull;
        n.y += (n.y / d) * pull;
      }
    }
  }

  return { nodes: placed, edges: visibleEdges, map: placedMap };
}

function edgePathD(src, dst) {
  const mx = (src.x + dst.x) / 2;
  const my = (src.y + dst.y) / 2;
  const dx = dst.x - src.x;
  const dy = dst.y - src.y;
  // Subtle organic curve perpendicular to the edge
  const bend = Math.min(28, Math.hypot(dx, dy) * 0.06);
  const len = Math.hypot(dx, dy) || 1;
  const cx = mx - (dy / len) * bend;
  const cy = my + (dx / len) * bend;
  return `M ${src.x.toFixed(1)} ${src.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${dst.x.toFixed(1)} ${dst.y.toFixed(1)}`;
}

function applyViewportTransform() {
  $('#graph-viewport').setAttribute(
    'transform',
    `translate(${viewTransform.x.toFixed(1)}, ${viewTransform.y.toFixed(1)}) scale(${viewTransform.k.toFixed(3)})`
  );
  // Keep hovered nodes large and legible even when zoomed out to fit big graphs
  const hoverScale = Math.min(2.75, Math.max(1.55, 1.45 / Math.max(0.25, viewTransform.k)));
  const hubHoverScale = Math.min(1.85, Math.max(1.22, 1.15 / Math.max(0.25, viewTransform.k)));
  const svg = $('#graph-svg');
  svg.style.setProperty('--node-hover-scale', hoverScale.toFixed(3));
  svg.style.setProperty('--hub-hover-scale', hubHoverScale.toFixed(3));
}

function fitGraph(padding = 72) {
  const canvas = $('#graph-canvas');
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height || !layoutNodes.length) return;

  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const n of layoutNodes) {
    const padX = n.type === 'hub' ? 110 : 102;
    const padTop = n.r + 16;
    const padBot = n.r + (n.type === 'hub' ? 68 : 88);
    minX = Math.min(minX, n.x - padX);
    maxX = Math.max(maxX, n.x + padX);
    minY = Math.min(minY, n.y - padTop);
    maxY = Math.max(maxY, n.y + padBot);
  }
  const gw = Math.max(200, maxX - minX);
  const gh = Math.max(200, maxY - minY);
  const scale = Math.min(1.12, Math.max(0.24, Math.min((rect.width - padding * 2) / gw, (rect.height - padding * 2) / gh)));
  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;
  viewTransform = {
    x: rect.width / 2 - cx * scale,
    y: rect.height / 2 - cy * scale,
    k: scale,
  };
  applyViewportTransform();
}

function setHoverSpotlight(nodeId) {
  const nodes = document.querySelectorAll('.g-node');
  const edges = document.querySelectorAll('.g-edge');
  if (!nodeId) {
    nodes.forEach(el => el.classList.remove('is-dim'));
    edges.forEach(el => { el.classList.remove('is-dim', 'is-hot'); });
    return;
  }
  const related = new Set([nodeId, 'hub']);
  const hovered = nodeById.get(nodeId);
  if (hovered?.parent_id) related.add(hovered.parent_id);
  layoutEdges.forEach((e, idx) => {
    const isHit =
      e.source === nodeId ||
      e.target === nodeId ||
      (hovered?.parent_id && e.source === 'hub' && e.target === hovered.parent_id);
    if (isHit) {
      related.add(e.source);
      related.add(e.target);
    }
    const edgeEl = document.querySelector(`.g-edge[data-edge-idx="${idx}"]`);
    if (edgeEl) {
      edgeEl.classList.toggle('is-hot', isHit);
      edgeEl.classList.toggle('is-dim', !isHit);
    }
  });
  nodes.forEach(el => {
    el.classList.toggle('is-dim', !related.has(el.dataset.id));
  });
}

function updateEdgesForNode(nodeId) {
  layoutEdges.forEach((e, idx) => {
    if (e.source !== nodeId && e.target !== nodeId) return;
    const s = nodeById.get(e.source);
    const t = nodeById.get(e.target);
    if (!s || !t) return;
    const el = document.querySelector(`.g-edge[data-edge-idx="${idx}"]`);
    if (el) el.setAttribute('d', edgePathD(s, t));
    const lbl = document.querySelector(`.g-edge-label[data-edge-idx="${idx}"]`);
    if (lbl) {
      lbl.setAttribute('x', ((s.x + t.x) / 2).toFixed(1));
      lbl.setAttribute('y', ((s.y + t.y) / 2 - 5).toFixed(1));
    }
  });
}

function renderGraph(data) {
  graphData = data;
  graphGeneration += 1;
  const gen = graphGeneration;

  // Header summary
  const stats = data.stats || {};
  if (!data.query) {
    $('#graph-heading').textContent = 'Explore the ANTIC Universe';
    $('#graph-subtitle').textContent =
      `${stats.topics || 0} featured Atari topics · ${stats.episodes || 0} spotlight episodes · Click a topic to map mentions or an episode to play`;
  } else {
    $('#graph-heading').textContent = `“${data.query}” Mention Graph`;
    const parts = [];
    if (stats.total_mentions) parts.push(`${stats.total_mentions} mentions`);
    if (stats.episodes) parts.push(`${stats.episodes} episodes`);
    if (stats.spoken_mentions) parts.push(`${stats.spoken_mentions} timestamped spoken clips`);
    parts.push('Click any bubble to start playing');
    $('#graph-subtitle').textContent = parts.join(' · ');
  }

  // Pivot chips bar
  const pivotBar = $('#pivot-bar');
  pivotBar.replaceChildren();
  const pivots = data.pivots || [];
  if (pivots.length) {
    pivotBar.append(node('span', data.query ? 'Related:' : 'Try:', 'pivot-label'));
    for (const p of pivots) {
      const btn = node('button', p, 'pivot-chip');
      btn.type = 'button';
      btn.onclick = () => runSearch(p);
      pivotBar.append(btn);
    }
  }

  const edgesG = $('#graph-edges');
  const nodesG = $('#graph-nodes');
  edgesG.replaceChildren();
  nodesG.replaceChildren();

  const playableCount = (data.nodes || []).filter(n => (n.type === 'episode' || n.type === 'mention') && n.audio).length;
  $('#graph-play-all').disabled = playableCount === 0;
  $('#graph-play-all').textContent = data.query ? `▶ Play all (${playableCount})` : '▶ Play spotlight';

  if (data.query && !(data.nodes || []).length) {
    layoutNodes = [];
    layoutEdges = [];
    nodeById = new Map();
    $('#graph-empty').hidden = false;
    $('#graph-empty-text').textContent = `No matches for “${data.query}” in this filter. Try switching filter tabs or searching another topic.`;
    $('#node-inspector').hidden = true;
    return;
  }
  $('#graph-empty').hidden = true;

  const laid = computeGraphLayout(data);
  layoutNodes = laid.nodes;
  layoutEdges = laid.edges;
  nodeById = laid.map;

  // Render edges first (beneath bubbles)
  layoutEdges.forEach((e, idx) => {
    const s = nodeById.get(e.source);
    const t = nodeById.get(e.target);
    if (!s || !t) return;
    const path = svgEl('path', {
      class: `g-edge edge-${e.kind || 'notes'}`,
      'data-edge-idx': idx,
      d: edgePathD(s, t),
    });
    if (e.kind === 'spoken' && e.weight > 1) {
      path.style.strokeWidth = String(Math.min(4.5, 2.2 + Math.sqrt(e.weight) * 0.55));
    }
    edgesG.append(path);
    if (e.label) {
      const lbl = svgEl('text', {
        class: 'g-edge-label',
        'data-edge-idx': idx,
        x: ((s.x + t.x) / 2).toFixed(1),
        y: ((s.y + t.y) / 2 - 6).toFixed(1),
      });
      lbl.textContent = e.label;
      edgesG.append(lbl);
    }
  });

  // Render nodes (circular bubble with cached image / vector icon + compact blurb card)
  for (const n of layoutNodes) {
    const cls = [
      'g-node',
      `type-${n.type}`,
      `entity-${n.entity_type || 'episode'}`,
      n.spoken_count > 0 && n.type === 'episode' ? 'has-spoken' : '',
      n.id === selectedNodeId ? 'is-selected' : '',
    ].filter(Boolean).join(' ');

    const g = svgEl('g', {
      class: cls,
      'data-id': n.id,
      transform: `translate(${n.x.toFixed(1)}, ${n.y.toFixed(1)})`,
      tabindex: '0',
      role: 'button',
      'aria-label': n.type === 'hub'
        ? n.label
        : n.type === 'topic'
          ? `Explore ${n.label}`
          : `Play ${n.title}${n.start !== null && n.start !== undefined ? ' at ' + fmtTime(n.start) : ''}`,
    });

    const inner = svgEl('g', { class: 'g-node-inner' });
    g.append(inner);

    // Ambient halo for hub
    if (n.type === 'hub') {
      inner.append(svgEl('circle', { r: n.r + 28, fill: 'url(#hub-glow)', 'pointer-events': 'none' }));
    }

    // Pulsing ring when playing
    inner.append(svgEl('circle', { class: 'node-play-pulse', r: n.r + 5 }));

    // Tinted circle base
    const hue = hashHue(n.subject_name || n.label || n.id);
    const clipId = `clip-${gen}-${n.id.replace(/[^a-zA-Z0-9_-]/g, '')}`;
    const cp = svgEl('clipPath', { id: clipId });
    cp.append(svgEl('circle', { r: n.r - 2 }));
    inner.append(cp);

    const ring = svgEl('circle', {
      class: 'node-ring',
      r: n.r,
      filter: 'url(#soft-shadow)',
    });
    ring.style.fill = `hsl(${hue} 24% 15%)`;
    inner.append(ring);

    // Every visual bubble ALWAYS gets a crisp category vector icon inside it!
    const iconGroup = createCategoryIconGroup(n.entity_type || 'episode', n.r);
    inner.append(iconGroup);

    // Cached photo layer (fades in smoothly over icon once ready!)
    const resolvedImg = getResolvedImage(n.image);
    const imgKey = n.image?.cache_key || '';
    const imgEl = svgEl('image', {
      class: 'node-img',
      x: -(n.r - 2),
      y: -(n.r - 2),
      width: (n.r - 2) * 2,
      height: (n.r - 2) * 2,
      'clip-path': `url(#${clipId})`,
      preserveAspectRatio: 'xMidYMid slice',
      ...(imgKey ? { 'data-img-key': imgKey } : {}),
    });
    if (resolvedImg && resolvedImg.status === 'ready' && resolvedImg.image_url) {
      imgEl.onload = () => {
        imgEl.classList.add('loaded');
        iconGroup.style.opacity = '0.08';
      };
      imgEl.onerror = () => {
        imgEl.classList.remove('loaded');
        iconGroup.style.opacity = '1';
      };
      imgEl.setAttribute('href', resolvedImg.image_url);
      imgEl.classList.add('loaded');
      iconGroup.style.opacity = '0.08';
    }
    inner.append(imgEl);

    // Play badge overlay on hover for playable nodes
    if (n.type === 'episode' || n.type === 'mention') {
      const hoverPlay = svgEl('g', { class: 'node-play-hover' });
      hoverPlay.append(
        svgEl('circle', { r: n.r - 2, fill: 'rgba(8, 16, 13, 0.52)' }),
        svgEl('polygon', {
          points: `${-Math.round(n.r * 0.22)},${-Math.round(n.r * 0.34)} ${Math.round(n.r * 0.38)},0 ${-Math.round(n.r * 0.22)},${Math.round(n.r * 0.34)}`,
          fill: '#daef83',
        })
      );
      inner.append(hoverPlay);
    }

    // Small corner badge (timestamp or clip count) directly on the bubble
    let cornerText = '';
    let cornerBg = '#162620';
    let cornerFg = '#daef83';
    if (n.type === 'mention' && n.start !== null && n.start !== undefined) {
      cornerText = (n.approx ? '~' : '') + fmtTime(n.start);
      cornerBg = '#2a2313';
      cornerFg = '#f6c967';
    } else if (n.type === 'episode' && n.spoken_count > 1) {
      cornerText = `${n.spoken_count}×`;
      cornerBg = '#233118';
      cornerFg = '#daef83';
    } else if (n.type === 'episode' && n.spoken_count === 1 && n.start !== null && n.start !== undefined) {
      cornerText = fmtTime(n.start);
      cornerBg = '#2a2313';
      cornerFg = '#f6c967';
    } else if (n.type === 'topic' && n.mention_count) {
      cornerText = String(n.mention_count);
      cornerBg = '#152c29';
      cornerFg = '#64d6c4';
    }
    if (cornerText) {
      const bw = Math.max(26, cornerText.length * 6.5 + 10);
      const bx = n.r * 0.62;
      const by = -n.r * 0.72;
      const badgeG = svgEl('g', { 'pointer-events': 'none' });
      badgeG.append(
        svgEl('rect', {
          x: bx - bw / 2,
          y: by - 9,
          width: bw,
          height: 17,
          rx: 8.5,
          fill: cornerBg,
          stroke: cornerFg,
          'stroke-width': 1.1,
        })
      );
      const bt = svgEl('text', {
        x: bx,
        y: by + 3.2,
        'text-anchor': 'middle',
        fill: cornerFg,
        'font-family': 'monospace',
        'font-size': '9.5',
        'font-weight': '700',
      });
      bt.textContent = cornerText;
      badgeG.append(bt);
      inner.append(badgeG);
    }

    // Hearted favorite badge on top-left of playable bubbles
    if (n.type === 'episode' || n.type === 'mention') {
      const fkey = favKeyFor(n);
      if (fkey) {
        const fx = -n.r * 0.66;
        const fy = -n.r * 0.68;
        const favG = svgEl('g', {
          class: 'node-fav-badge' + (favKeys.has(fkey) ? ' is-fav' : ''),
          'data-fav-badge': fkey,
        });
        favG.append(
          svgEl('circle', {
            cx: fx,
            cy: fy,
            r: 9.5,
            fill: '#2b131c',
            stroke: '#ff6b8b',
            'stroke-width': 1.2,
          })
        );
        const ft = svgEl('text', {
          x: fx,
          y: fy + 3.5,
          'text-anchor': 'middle',
          fill: '#ff6b8b',
          'font-size': '11',
          'font-weight': '700',
        });
        ft.textContent = '♥';
        favG.append(ft);
        inner.append(favG);
      }
    }

    // Compact Blurb Pill beneath each bubble (shows title + highlighted tiny blurb around mention!)
    const pillW = n.type === 'hub' ? 196 : n.type === 'mention' ? 176 : 188;
    const pillH = n.type === 'hub' ? 68 : 132;
    const fo = svgEl('foreignObject', {
      class: 'node-card-fo',
      x: -pillW / 2,
      y: n.r + 6,
      width: pillW,
      height: pillH,
    });
    const pill = node('div', '', 'node-pill' + (n.type === 'hub' ? ' node-pill-hub' : ''));
    if (n.type === 'hub') {
      pill.append(node('div', n.label, 'node-pill-title'));
      const sub = data.query
        ? `${n.total_mentions || 0} mentions · ${n.episode_count || 0} episodes`
        : 'ANTIC 8-bit Podcast';
      pill.append(node('div', sub, 'node-pill-sub'));
    } else if (n.type === 'topic') {
      const tRow = node('div', '', 'node-pill-title');
      tRow.append(node('span', 'TOPIC', 'node-badge-pill node-badge-topic'), document.createTextNode(n.label));
      pill.append(tRow, node('div', n.blurb || '', 'node-pill-sub'));
    } else if (n.type === 'mention') {
      const tRow = node('div', '', 'node-pill-title');
      const ts = (n.approx ? '~' : '') + fmtTime(n.start);
      tRow.append(node('span', `▶ ${ts}`, 'node-badge-pill node-badge-spoken'), document.createTextNode(n.label));
      pill.append(tRow, highlightNode('div', n.blurb || '', data.query, 'node-pill-blurb'));
    } else {
      const tRow = node('div', '', 'node-pill-title');
      if (n.spoken_count > 1) {
        tRow.append(node('span', `${n.spoken_count} CLIPS`, 'node-badge-pill node-badge-count'));
      } else if (n.spoken_count === 1 && n.start !== null && n.start !== undefined) {
        tRow.append(node('span', `▶ ${fmtTime(n.start)}`, 'node-badge-pill node-badge-spoken'));
      }
      tRow.append(document.createTextNode(n.label));
      pill.append(tRow);
      if (n.blurb) {
        pill.append(highlightNode('div', n.blurb, data.query, 'node-pill-blurb'));
      }
    }
    fo.append(pill);
    inner.append(fo);

    // Interactions: Hover pop-and-grow + spotlight, Drag, Click to Play / Explore!
    let hoverRaf = 0;
    g.addEventListener('mouseenter', () => {
      if (hoverRaf) cancelAnimationFrame(hoverRaf);
      if (nodesG.lastChild !== g) nodesG.appendChild(g); // bring to top without breaking hover
      hoverRaf = requestAnimationFrame(() => {
        hoverRaf = 0;
        g.classList.add('is-hovered');
      });
      setHoverSpotlight(n.id);
    });
    g.addEventListener('mouseleave', () => {
      if (hoverRaf) {
        cancelAnimationFrame(hoverRaf);
        hoverRaf = 0;
      }
      g.classList.remove('is-hovered');
      setHoverSpotlight(null);
    });

    attachNodePointerHandlers(g, n);
    g.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        handleNodeClick(n);
      }
    });

    nodesG.append(g);
  }

  fitGraph();
  highlightPlayingGraphNodes();

  // Trigger automatic image loading & local caching for hub + visible nodes
  kickOffAutoImages(layoutNodes, gen);
}

function handleNodeClick(n) {
  if (n.type === 'topic') {
    runSearch(n.query || n.label);
    return;
  }
  if (n.type === 'hub') {
    if (graphData?.query) {
      queueAllGraphPlayables(true);
    }
    return;
  }
  // Clicking any episode or spoken mention bubble IMMEDIATELY starts the player!
  selectedNodeId = n.id;
  document.querySelectorAll('.g-node.is-selected').forEach(el => el.classList.remove('is-selected'));
  const el = document.querySelector(`.g-node[data-id="${n.id}"]`);
  if (el) el.classList.add('is-selected');

  if (n.audio) {
    playNow(n);
  }
  openNodeInspector(n);
}

function syncInspectorCredit(img) {
  const creditEl = $('#insp-credit');
  const resolved = getResolvedImage(img);
  if (resolved && resolved.status === 'ready' && resolved.attribution) {
    creditEl.hidden = false;
    creditEl.replaceChildren(document.createTextNode(`Cached image · ${resolved.attribution}`));
    if (resolved.page_url && /^https?:\/\//.test(resolved.page_url)) {
      const a = node('a', ' Source ↗');
      a.href = resolved.page_url;
      a.target = '_blank';
      a.rel = 'noreferrer';
      creditEl.append(a);
    }
  } else {
    creditEl.hidden = true;
  }
}

function openNodeInspector(n) {
  const insp = $('#node-inspector');
  insp.hidden = false;

  renderAvatarInto($('#insp-avatar'), n.image, n.entity_type || 'episode', n.title);
  syncInspectorCredit(n.image);
  if (n.image?.resolve && $('#auto-images').checked) {
    resolveSingleImage(n.image);
  }

  const badge =
    n.kind === 'transcript' && n.start !== null && n.start !== undefined
      ? (n.approx ? `SPOKEN CLIP (~30s) · ${fmtTime(n.start)}` : `SPOKEN CLIP · ${fmtTime(n.start)}`)
      : 'EPISODE NOTES · PLAYS FROM START';
  $('#insp-badge').textContent = badge;
  $('#insp-title').textContent = n.title;

  const metaParts = [];
  if (n.published) metaParts.push(fmtDate(n.published));
  if (n.duration) metaParts.push(n.duration);
  if (n.indexed === 'complete') metaParts.push('Indexed ✓');
  else if (n.indexed === 'partial') metaParts.push('Partial index');
  $('#insp-meta').textContent = metaParts.join(' · ');

  const blurbEl = $('#insp-blurb');
  const q = graphData?.query || '';
  const textToShow = n.full_text || n.blurb || '';
  const shown = textToShow.length > 340 ? (n.blurb || textToShow.slice(0, 340) + '…') : textToShow;
  blurbEl.replaceWith(highlightNode('p', shown, q, 'inspector-blurb'));
  document.querySelector('.inspector-blurb').id = 'insp-blurb';

  // If this episode (or parent episode) has multiple spoken mentions, show quick-jump timestamp chips!
  const clipsBox = $('#insp-clips');
  clipsBox.replaceChildren();
  const epNode = n.type === 'mention' && n.parent_id ? nodeById.get(n.parent_id) : n;
  const mentions = epNode?.mentions || [];
  if (mentions.length > 1) {
    clipsBox.hidden = false;
    mentions.forEach(m => {
      const b = node('button', `▶ ${(m.approx ? '~' : '') + fmtTime(m.start)}`, 'clip-jump-btn');
      b.type = 'button';
      b.title = m.blurb;
      b.onclick = () => {
        const clipPayload = {
          ...epNode,
          seg_id: m.seg_id,
          start: m.start,
          approx: m.approx,
          kind: 'transcript',
          blurb: m.blurb,
          text: m.text,
          full_text: m.text,
        };
        playNow(clipPayload);
        openNodeInspector(clipPayload);
      };
      clipsBox.append(b);
    });
  } else {
    clipsBox.hidden = true;
  }

  // Action buttons
  const acts = $('#insp-actions');
  acts.replaceChildren();

  const playBtn = node(
    'button',
    n.start !== null && n.start !== undefined ? `▶ Play ${fmtTime(n.start)}` : '▶ Play episode'
  );
  playBtn.type = 'button';
  playBtn.disabled = !n.audio;
  playBtn.onclick = () => playNow(n);
  acts.append(playBtn);

  acts.append(makeHeartButton(n, true));
  if (n.seg_id) {
    acts.append(makeShareButton(n.seg_id, '🔗 Share clip'));
  }

  const nextBtn = node('button', '+ Next', 'secondary');
  nextBtn.type = 'button';
  nextBtn.disabled = !n.audio;
  nextBtn.onclick = () => {
    enqueue(n, true);
    nextBtn.textContent = 'Up next ✓';
    setTimeout(() => { nextBtn.textContent = '+ Next'; }, 1200);
  };
  acts.append(nextBtn);

  const qBtn = node('button', '+ Queue', 'secondary');
  qBtn.type = 'button';
  qBtn.disabled = !n.audio;
  qBtn.onclick = () => {
    enqueue(n, false);
    qBtn.textContent = 'Queued ✓';
    setTimeout(() => { qBtn.textContent = '+ Queue'; }, 1200);
  };
  acts.append(qBtn);

  if (n.indexed === 'complete' || n.indexed === 'partial') {
    const trBtn = node('button', 'Transcript', 'secondary');
    trBtn.type = 'button';
    trBtn.onclick = () => openTranscript(n.episode_id);
    acts.append(trBtn);
  }

  if (n.subject_name && n.subject_name.toLowerCase() !== (graphData?.query || '').toLowerCase()) {
    const pivBtn = node('button', `Map “${n.subject_name}” ↗`, 'secondary');
    pivBtn.type = 'button';
    pivBtn.onclick = () => runSearch(n.subject_name);
    acts.append(pivBtn);
  }

  if (!status.read_only) {
    const idxBtn = node('button', n.queue_state === 'pending' ? 'Prioritize index ↑' : '+ Index', 'secondary index-button');
    idxBtn.type = 'button';
    idxBtn.disabled = !n.audio || !selectedModelReady();
    idxBtn.onclick = async () => {
      try {
        await request('/api/queue/add', {
          id: n.episode_id,
          model: $('#model').value,
          front: true,
          start: !status.running,
        });
        await update();
      } catch (e) {
        $('#error').textContent = e.message;
        $('#indexer-panel').hidden = false;
      }
    };
    acts.append(idxBtn);
  }

  if (n.link && /^https?:\/\//.test(n.link)) {
    const a = node('a', 'Page ↗');
    a.href = n.link;
    a.target = '_blank';
    a.rel = 'noreferrer';
    acts.append(a);
  }
}

$('#insp-close').onclick = () => {
  $('#node-inspector').hidden = true;
  selectedNodeId = null;
  document.querySelectorAll('.g-node.is-selected').forEach(el => el.classList.remove('is-selected'));
};

function queueAllGraphPlayables(autoplayFirst = false) {
  if (!graphData) return;
  const playables = [];
  // Spoken satellite mentions first, then single-spoken/notes episodes
  const mentions = (graphData.nodes || []).filter(n => n.type === 'mention' && n.audio);
  const episodes = (graphData.nodes || []).filter(n => n.type === 'episode' && n.audio && !(n.spoken_count > 1));
  playables.push(...mentions, ...episodes);
  if (!playables.length) return;

  const startIdx = playQueue.length;
  let added = 0;
  for (const p of playables) {
    if (enqueue(p, false)) added++;
  }
  if (added) {
    if (autoplayFirst) playQueueIndex(startIdx, true);
    const btn = $('#graph-play-all');
    const prev = btn.textContent;
    btn.textContent = `Queued ${added} ✓`;
    setTimeout(() => { btn.textContent = prev; }, 1600);
  }
}

$('#graph-play-all').onclick = () => queueAllGraphPlayables(true);
$('#graph-expand-all').onclick = () => {
  expandAllNodes = !expandAllNodes;
  if (graphData) renderGraph(graphData);
};

/* ==================== PAN, ZOOM & NODE DRAG ==================== */

function attachNodePointerHandlers(gEl, n) {
  let dragging = false;
  let moved = false;
  let startX = 0;
  let startY = 0;
  let origX = 0;
  let origY = 0;

  gEl.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    e.stopPropagation();
    dragging = true;
    moved = false;
    startX = e.clientX;
    startY = e.clientY;
    origX = n.x;
    origY = n.y;
    try { gEl.setPointerCapture(e.pointerId); } catch (_) {}
  });

  gEl.addEventListener('pointermove', e => {
    if (!dragging) return;
    const dx = e.clientX - startX;
    const dy = e.clientY - startY;
    if (!moved && Math.hypot(dx, dy) > 5) moved = true;
    if (!moved) return;
    n.x = origX + dx / viewTransform.k;
    n.y = origY + dy / viewTransform.k;
    gEl.setAttribute('transform', `translate(${n.x.toFixed(1)}, ${n.y.toFixed(1)})`);
    updateEdgesForNode(n.id);
  });

  const endDrag = e => {
    if (!dragging) return;
    dragging = false;
    try { gEl.releasePointerCapture(e.pointerId); } catch (_) {}
    if (!moved) {
      handleNodeClick(n);
    }
  };
  gEl.addEventListener('pointerup', endDrag);
  gEl.addEventListener('pointercancel', () => { dragging = false; });
}

(function initPanZoom() {
  const svg = $('#graph-svg');
  let panning = false;
  let startX = 0;
  let startY = 0;
  let origX = 0;
  let origY = 0;

  svg.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    if (e.target.closest('.g-node')) return;
    panning = true;
    startX = e.clientX;
    startY = e.clientY;
    origX = viewTransform.x;
    origY = viewTransform.y;
    svg.classList.add('panning');
    try { svg.setPointerCapture(e.pointerId); } catch (_) {}
  });

  svg.addEventListener('pointermove', e => {
    if (!panning) return;
    viewTransform.x = origX + (e.clientX - startX);
    viewTransform.y = origY + (e.clientY - startY);
    applyViewportTransform();
  });

  const stopPan = e => {
    if (!panning) return;
    panning = false;
    svg.classList.remove('panning');
    try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
  };
  svg.addEventListener('pointerup', stopPan);
  svg.addEventListener('pointercancel', stopPan);

  svg.addEventListener('wheel', e => {
    e.preventDefault();
    const rect = svg.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.13 : 1 / 1.13;
    const nextK = Math.min(2.6, Math.max(0.22, viewTransform.k * factor));
    const ratio = nextK / viewTransform.k;
    viewTransform.x = mx - (mx - viewTransform.x) * ratio;
    viewTransform.y = my - (my - viewTransform.y) * ratio;
    viewTransform.k = nextK;
    applyViewportTransform();
  }, { passive: false });

  function zoomCenter(factor) {
    const rect = svg.getBoundingClientRect();
    const mx = rect.width / 2;
    const my = rect.height / 2;
    const nextK = Math.min(2.6, Math.max(0.22, viewTransform.k * factor));
    const ratio = nextK / viewTransform.k;
    viewTransform.x = mx - (mx - viewTransform.x) * ratio;
    viewTransform.y = my - (my - viewTransform.y) * ratio;
    viewTransform.k = nextK;
    applyViewportTransform();
  }

  $('#zoom-in').onclick = () => zoomCenter(1.25);
  $('#zoom-out').onclick = () => zoomCenter(0.8);
  $('#zoom-fit').onclick = () => fitGraph();
})();

/* ==================== LIST VIEW ==================== */

function renderListView(data) {
  const q = data.query || '';
  const items = [];
  for (const n of data.nodes || []) {
    if (n.type === 'mention') items.push(n);
    else if (n.type === 'episode' && !(n.spoken_count > 1)) items.push(n);
  }
  listResults = items;

  const headingLabel = q ? `Search results for “${q}”` : searchMode === 'indexed' ? 'Indexed episodes' : 'Spotlight episodes';
  $('#heading').textContent = headingLabel;
  $('#resultcount').textContent = `${items.length} shown`;
  $('#queue-all-results').disabled = !items.some(r => r.audio);

  const container = $('#results');
  container.replaceChildren();
  if (!items.length) {
    container.append(
      node(
        'p',
        status.episodes
          ? 'No matches. Try a different name, shorter phrase, or switch the filter tab.'
          : 'Your archive is empty. Refresh the official feed to begin.',
        'empty'
      )
    );
    return;
  }

  for (const r of items) {
    const card = node('article', '', 'card');

    const avatar = node('div', '', 'card-avatar');
    avatar.dataset.entityType = r.entity_type || 'episode';
    avatar.dataset.alt = r.title;
    if (r.image?.cache_key) avatar.dataset.imgKey = r.image.cache_key;
    avatar.title = 'Click to play';
    avatar.onclick = () => playNow(r);
    renderAvatarInto(avatar, r.image, r.entity_type || 'episode', r.title);

    const body = node('div', '', 'card-body');
    const meta = node('div', '', 'meta');
    const metaLeft = node('div', '', 'meta-left');
    const matchLabel =
      r.kind === 'transcript' && r.start !== null && r.start !== undefined
        ? r.approx
          ? `SPOKEN CLIP · ~${fmtTime(r.start)} (30s)`
          : `SPOKEN CLIP · ${fmtTime(r.start)}`
        : 'EPISODE NOTES · PLAYS FROM START';
    metaLeft.append(node('span', matchLabel, r.kind));
    if (r.indexed === 'complete') metaLeft.append(node('span', 'INDEXED ✓', 'badge badge-indexed'));
    else if (r.indexed === 'partial') metaLeft.append(node('span', 'PARTIAL INDEX', 'badge badge-partial'));
    if (r.queue_state === 'pending' || r.queue_state === 'active') {
      metaLeft.append(node('span', r.queue_state === 'active' ? 'INDEXING…' : 'IN INDEX QUEUE', 'badge badge-queued'));
    }
    if (r.approx) metaLeft.append(node('span', 'OPENAI PILOT', 'badge badge-approx'));
    meta.append(metaLeft, node('span', fmtDate(r.published)));

    const snippet = r.blurb || (r.full_text || '').slice(0, 260);
    body.append(meta, highlightNode('h3', r.title, q), highlightNode('p', snippet, q));

    const actions = node('div', '', 'actions');
    const playBtn = node(
      'button',
      r.start === null || r.start === undefined ? '▶ Listen' : `▶ Listen ${r.approx ? '~' : ''}${fmtTime(r.start)}`
    );
    playBtn.type = 'button';
    playBtn.disabled = !r.audio;
    playBtn.onclick = () => playNow(r);
    actions.append(playBtn);

    actions.append(makeHeartButton(r, false));
    if (r.seg_id) {
      actions.append(makeShareButton(r.seg_id, '🔗 Share'));
    }

    const nextBtn = node('button', '+ Play next', 'secondary');
    nextBtn.type = 'button';
    nextBtn.disabled = !r.audio;
    nextBtn.onclick = () => {
      enqueue(r, true);
      nextBtn.textContent = 'Up next ✓';
      setTimeout(() => { nextBtn.textContent = '+ Play next'; }, 1200);
    };
    actions.append(nextBtn);

    const qBtn = node('button', '+ Queue', 'secondary');
    qBtn.type = 'button';
    qBtn.disabled = !r.audio;
    qBtn.onclick = () => {
      enqueue(r, false);
      qBtn.textContent = 'Queued ✓';
      setTimeout(() => { qBtn.textContent = '+ Queue'; }, 1200);
    };
    actions.append(qBtn);

    if (r.indexed === 'complete' || r.indexed === 'partial') {
      const trBtn = node('button', 'Transcript', 'secondary');
      trBtn.type = 'button';
      trBtn.onclick = () => openTranscript(r.episode_id);
      actions.append(trBtn);
    }

    if (!status.read_only) {
      const idxBtn = node('button', r.queue_state === 'pending' ? 'Prioritize index ↑' : '+ Index queue', 'secondary index-button');
      idxBtn.type = 'button';
      idxBtn.disabled = !r.audio || !selectedModelReady();
      idxBtn.onclick = async () => {
        try {
          await request('/api/queue/add', {
            id: r.episode_id,
            model: $('#model').value,
            front: true,
            start: !status.running,
          });
          await update();
          await search();
        } catch (e) {
          $('#error').textContent = e.message;
        }
      };
      actions.append(idxBtn);
    }

    if (r.link && /^https?:\/\//.test(r.link)) {
      const link = node('a', 'Episode page ↗');
      link.href = r.link;
      link.target = '_blank';
      link.rel = 'noreferrer';
      actions.append(link);
    }

    body.append(actions);
    card.append(avatar, body);
    container.append(card);
  }
}

$('#queue-all-results').onclick = () => {
  let count = 0;
  for (const r of listResults) {
    if (r.audio && enqueue(r, false)) count++;
  }
  if (count) {
    const btn = $('#queue-all-results');
    btn.textContent = `Queued ${count} ✓`;
    setTimeout(() => { btn.textContent = 'Queue all shown ▶+'; }, 1500);
    $('#queue-drawer').hidden = false;
  }
};

/* ==================== SEARCH CONTROLLER ==================== */

async function search() {
  try {
    const q = ($('#query').value || '').trim();
    $('#clear-query').hidden = !q;
    selectedNodeId = null;
    $('#node-inspector').hidden = true;

    const data = await request(`/api/graph?q=${encodeURIComponent(q)}&mode=${encodeURIComponent(searchMode)}`);
    cachedImagesCount = Math.max(cachedImagesCount, data.stats?.cached_images || 0);
    $('#cache-pill').textContent = `${cachedImagesCount.toLocaleString()} images cached`;

    renderGraph(data);
    renderListView(data);
    await update();
  } catch (e) {
    $('#error').textContent = e.message;
  }
}

function runSearch(q) {
  $('#query').value = q || '';
  expandAllNodes = false;
  $('#shared-clip-banner').hidden = true;
  setBrowserUrl('/', (q || '').trim());
  search();
}

$('#search').onsubmit = e => {
  e.preventDefault();
  expandAllNodes = false;
  $('#shared-clip-banner').hidden = true;
  setBrowserUrl('/', ($('#query').value || '').trim());
  search();
};
$('#clear-query').onclick = () => runSearch('');
$('#brand-home').onclick = e => {
  e.preventDefault();
  runSearch('');
};
$('#query').oninput = () => {
  $('#clear-query').hidden = !$('#query').value.trim();
};

document.querySelectorAll('.filter-tab').forEach(tab => {
  tab.onclick = () => {
    searchMode = tab.dataset.mode;
    document.querySelectorAll('.filter-tab').forEach(t => t.classList.toggle('active', t === tab));
    expandAllNodes = false;
    search();
  };
});

document.querySelectorAll('.view-btn').forEach(btn => {
  btn.onclick = () => {
    viewMode = btn.dataset.view;
    document.querySelectorAll('.view-btn').forEach(b => b.classList.toggle('active', b === btn));
    $('#graph-view').hidden = viewMode !== 'graph';
    $('#list-view').hidden = viewMode !== 'list';
    if (viewMode === 'graph' && graphData) {
      requestAnimationFrame(() => fitGraph());
    } else if (viewMode === 'list' && listResults.length) {
      kickOffAutoImages(listResults, graphGeneration);
    }
  };
});

/* ==================== STATUS & TRANSCRIPTION QUEUE ==================== */

function selectedModelReady() {
  const path = $('#model').value;
  const detail = (status.model_details || []).find(m => m.path === path);
  if (detail) return Boolean(detail.available && status.ffmpeg);
  return Boolean(status.models?.length && (status.whisper_cpp || status.whisper) && status.ffmpeg);
}

async function update() {
  try {
    status = await request('/api/status');
    const indexedTxt = `${(status.indexed_complete || 0).toLocaleString()} indexed` +
      (status.indexed_any > status.indexed_complete ? ` (+${status.indexed_any - status.indexed_complete} partial)` : '');
    $('#counts').textContent =
      `${status.episodes.toLocaleString()} eps · ${indexedTxt} · ${status.segments.toLocaleString()} clips`;

    cachedImagesCount = Math.max(cachedImagesCount, status.cached_images || 0);
    $('#cache-pill').textContent = `${cachedImagesCount.toLocaleString()} images cached`;

    $('#toggle-indexer').hidden = Boolean(status.read_only);
    if (status.read_only) {
      $('#indexer-panel').hidden = true;
      return;
    }

    $('#state').textContent = status.running ? 'Indexing…' : status.error ? 'Error' : 'Tools';
    const dot = $('#status-dot');
    dot.classList.toggle('busy', Boolean(status.running));
    dot.classList.toggle('err', Boolean(status.error && !status.running));

    $('#progress').textContent = status.message;
    $('#error').textContent = status.error || '';
    $('#import').disabled = status.running;

    const p = status.progress;
    const track = $('#progress-track');
    if (p && p.chunks_total > 0 && status.running) {
      track.hidden = false;
      const pct = Math.min(100, Math.round((p.chunks_done / p.chunks_total) * 100));
      $('#progress-bar').style.width = `${pct}%`;
    } else {
      track.hidden = true;
    }

    const select = $('#model');
    const old = select.value;
    const details = status.model_details || (status.models || []).map(m => ({ path: m, label: m.split('/').pop(), available: true }));
    select.replaceChildren(
      ...details.map(m => {
        const o = node('option', m.label + (m.available ? '' : ' (binary missing)'));
        o.value = m.path;
        return o;
      })
    );
    if (details.some(m => m.path === old)) select.value = old;
    $('#modelhelp').textContent = details.length
      ? 'Select a local model (.bin uses Apple Silicon Metal GPU via whisper.cpp; .pt uses legacy CPU Whisper).'
      : 'No local Whisper model found. Place a .bin (GGML) or .pt model in data/models/ and refresh.';

    renderBatch();
    document.querySelectorAll('.index-button').forEach(b => { b.disabled = !selectedModelReady(); });
  } catch (e) {
    $('#error').textContent = e.message;
  }
}

function renderBatch() {
  const b = status.batch;
  const ready = selectedModelReady();
  $('#batch-start').disabled = status.running || !ready || !$('#batch-consent').checked || (b && b.state !== 'complete');
  $('#batch-pause').disabled = !b || b.state !== 'running';
  $('#batch-resume').disabled = status.running || !b || !['paused', 'error'].includes(b.state);
  $('#batch-retry').disabled = status.running || !b || !(b.counts?.error);
  $('#batch-reset').disabled = status.running || !b;
  $('#model').disabled = status.running;

  const counts = b?.counts || {};
  $('#batch-status').textContent = b
    ? `${b.state.toUpperCase()} (${b.model_name || 'model'}) · ${counts.complete || 0}/${b.total} complete · ` +
      `${counts.pending || 0} pending · ${counts.skipped || 0} without audio · ${counts.error || 0} failed` +
      (b.current ? ` · Active: ${b.current.title}` : '') +
      (b.error ? ` · Error: ${b.error}` : '')
    : 'No indexing queue active. Click "+ Index" on any node or use "Index all" above.';

  const wrap = $('#index-queue-wrap');
  const list = $('#index-queue-list');
  const items = b?.items || [];
  if (!items.length) {
    wrap.hidden = true;
    list.replaceChildren();
    return;
  }
  wrap.hidden = false;
  $('#index-queue-meta').textContent = `Showing next ${items.length} of ${(counts.active || 0) + (counts.pending || 0) + (counts.error || 0)} queued`;
  list.replaceChildren();
  items.forEach((item, idx) => {
    const li = node('li', '', 'index-queue-item ' + item.state);
    const info = node('div', '', 'iq-info');
    info.append(
      node('span', `#${idx + 1} · ${item.title}`, 'iq-title'),
      node(
        'span',
        `${item.state.toUpperCase()}` +
          (item.duration ? ` · ${item.duration}` : '') +
          (item.chunks_done ? ` · ${item.chunks_done} chunks saved` : '') +
          (item.error ? ` · ${item.error}` : ''),
        'iq-meta'
      )
    );
    const btns = node('div', '', 'iq-btns');
    if (item.state === 'pending' && idx > 0) {
      const top = node('button', 'Top ↑', 'secondary');
      top.type = 'button';
      top.onclick = async () => {
        try { await request('/api/queue/prioritize', { id: item.id }); await update(); }
        catch (e) { $('#error').textContent = e.message; }
      };
      btns.append(top);
    }
    if (item.state === 'error') {
      const retry = node('button', 'Retry ↻', 'secondary');
      retry.type = 'button';
      retry.onclick = async () => {
        try { await request('/api/queue/retry', { id: item.id }); await update(); }
        catch (e) { $('#error').textContent = e.message; }
      };
      btns.append(retry);
    }
    if (item.state !== 'active') {
      const rem = node('button', '✕', 'secondary');
      rem.type = 'button';
      rem.onclick = async () => {
        try { await request('/api/queue/remove', { id: item.id }); await update(); }
        catch (e) { $('#error').textContent = e.message; }
      };
      btns.append(rem);
    }
    li.append(info, btns);
    list.append(li);
  });
}

function toggleIndexerPanel(force) {
  const panel = $('#indexer-panel');
  const nextHidden = force !== undefined ? !force : !panel.hidden;
  panel.hidden = nextHidden;
  $('#toggle-indexer').setAttribute('aria-expanded', String(!nextHidden));
}
$('#toggle-indexer').onclick = () => toggleIndexerPanel();
$('#close-indexer').onclick = () => toggleIndexerPanel(false);

$('#batch-consent').onchange = renderBatch;
$('#model').onchange = renderBatch;
$('#auto-images').onchange = () => {
  if ($('#auto-images').checked && layoutNodes.length) {
    kickOffAutoImages(layoutNodes, graphGeneration);
  }
};
$('#batch-start').onclick = async () => {
  try {
    await request('/api/batch/start', {
      model: $('#model').value,
      skip_any_complete: $('#batch-skip-any').checked,
    });
    await update();
  } catch (e) { $('#error').textContent = e.message; }
};
$('#batch-pause').onclick = async () => {
  try { await request('/api/batch/pause', {}); await update(); }
  catch (e) { $('#error').textContent = e.message; }
};
$('#batch-resume').onclick = async () => {
  try { await request('/api/batch/resume', {}); await update(); }
  catch (e) { $('#error').textContent = e.message; }
};
$('#batch-retry').onclick = async () => {
  try { await request('/api/queue/retry', {}); await update(); }
  catch (e) { $('#error').textContent = e.message; }
};
$('#batch-reset').onclick = async () => {
  try { await request('/api/batch/reset', {}); await update(); await search(); }
  catch (e) { $('#error').textContent = e.message; }
};
$('#import').onclick = async () => {
  try { await request('/api/import', {}); update(); }
  catch (e) { $('#error').textContent = e.message; }
};

/* ==================== TRANSCRIPT MODAL ==================== */

function renderModalSegments() {
  if (!modalData) return;
  const q = ($('#modal-filter').value || '').trim().toLowerCase();
  const segs = modalData.segments.filter(s => !q || s.text.toLowerCase().includes(q));
  $('#modal-count').textContent = `${segs.length} / ${modalData.segments.length} segments`;
  const box = $('#modal-segments');
  box.replaceChildren();
  if (!segs.length) {
    box.append(node('p', 'No matching transcript lines.', 'empty'));
    return;
  }
  const ep = modalData.episode;
  for (const s of segs) {
    const row = node('div', '', 'seg-row');
    const payload = {
      id: ep.id,
      episode_id: ep.id,
      seg_id: s.id,
      title: ep.title,
      audio: ep.audio,
      local_audio: modalData.local_audio,
      start: s.start,
      approx: s.approx,
      kind: 'transcript',
      text: s.text,
      blurb: s.text.slice(0, 140),
    };
    const playBtn = node('button', (s.approx ? '~' : '') + fmtTime(s.start) + ' ▶', 'seg-time');
    playBtn.type = 'button';
    playBtn.onclick = () => playNow(payload);
    const favBtn = makeHeartButton(payload, false, 'secondary seg-q heart-btn');
    const shareBtn = makeShareButton(s.id, '🔗', 'secondary seg-q');
    const qBtn = node('button', '+ Queue', 'secondary seg-q');
    qBtn.type = 'button';
    qBtn.onclick = () => {
      enqueue(payload, false);
      qBtn.textContent = 'Queued ✓';
      setTimeout(() => { qBtn.textContent = '+ Queue'; }, 1200);
    };
    row.append(playBtn, favBtn, shareBtn, qBtn, highlightNode('p', s.text, q));
    box.append(row);
  }
}

async function openTranscript(eid) {
  try {
    modalData = await request(`/api/episode?id=${encodeURIComponent(eid)}`);
    $('#modal-title').textContent = modalData.episode.title;
    $('#modal-filter').value = $('#query').value || '';
    renderModalSegments();
    $('#transcript-modal').showModal();
  } catch (e) {
    $('#error').textContent = e.message;
  }
}

$('#modal-filter').oninput = renderModalSegments;
$('#modal-close').onclick = () => $('#transcript-modal').close();

/* ==================== SHAREABLE CLIP URLS & COOKIE FAVORITES ==================== */

function showToast(msg) {
  const t = $('#toast');
  if (!t) return;
  t.textContent = msg;
  t.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 2600);
}

function clipShareUrl(segId) {
  return `${window.location.origin}/clip/${segId}`;
}

function setBrowserUrl(pathname, query) {
  try {
    const qs = query ? `?q=${encodeURIComponent(query)}` : '';
    const next = pathname + qs;
    if (window.location.pathname + window.location.search !== next) {
      window.history.replaceState(null, '', next);
    }
  } catch (_) {}
}

async function copyClipUrl(segId, btn) {
  const url = clipShareUrl(segId);
  let ok = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(url);
      ok = true;
    }
  } catch (_) {}
  if (!ok) {
    try {
      const ta = document.createElement('textarea');
      ta.value = url;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.append(ta);
      ta.select();
      ok = document.execCommand('copy');
      ta.remove();
    } catch (_) {}
  }
  if (btn) {
    const prev = btn.textContent;
    btn.textContent = ok ? 'Copied ✓' : 'Link ready';
    setTimeout(() => { btn.textContent = prev; }, 1400);
  }
  showToast(ok ? `Copied clip URL: ${url}` : url);
}

function makeShareButton(segId, label = '🔗 Share', cls = 'secondary') {
  const btn = node('button', label, cls);
  btn.type = 'button';
  btn.title = `Copy unique shareable URL (${clipShareUrl(segId)})`;
  btn.onclick = e => {
    e.stopPropagation();
    copyClipUrl(segId, btn);
  };
  return btn;
}

function favKeyFor(item) {
  if (!item) return null;
  if (item.fav_key) return item.fav_key;
  if (item.seg_id !== undefined && item.seg_id !== null) return `c${item.seg_id}`;
  const eid = item.episode_id ?? item.id;
  if (eid !== undefined && eid !== null && /^\d+$/.test(String(eid))) return `e${eid}`;
  return null;
}

function readFavCookie() {
  favOrder = [];
  favKeys = new Set();
  const cookies = (document.cookie || '').split(';');
  for (const part of cookies) {
    const idx = part.indexOf('=');
    if (idx === -1) continue;
    const k = part.slice(0, idx).trim();
    if (k !== FAV_COOKIE) continue;
    const val = decodeURIComponent(part.slice(idx + 1).trim());
    for (const token of val.split(',')) {
      const clean = token.trim();
      if (/^[ce]\d+$/.test(clean) && !favKeys.has(clean)) {
        favKeys.add(clean);
        favOrder.push(clean);
      }
    }
    break;
  }
}

function writeFavCookie() {
  // Keep compact ID list safely under the 4 KB per-cookie browser limit
  let list = [...favOrder];
  while (list.length && encodeURIComponent(list.join(',')).length > 3600) {
    const dropped = list.pop();
    favKeys.delete(dropped);
  }
  favOrder = list;
  const secure = window.location.protocol === 'https:' ? '; Secure' : '';
  document.cookie = `${FAV_COOKIE}=${encodeURIComponent(favOrder.join(','))}; path=/; max-age=31536000; SameSite=Lax${secure}`;
}

function syncHeartButton(btn, key, withLabel) {
  const on = Boolean(key && favKeys.has(key));
  btn.classList.toggle('is-fav', on);
  btn.setAttribute('aria-pressed', String(on));
  btn.textContent = withLabel ? (on ? '♥ Favorited' : '♡ Favorite') : (on ? '♥' : '♡');
}

function makeHeartButton(item, withLabel = false, cls = 'secondary heart-btn') {
  const key = favKeyFor(item);
  const btn = node('button', '', cls);
  btn.type = 'button';
  if (key) btn.dataset.favBtn = key;
  btn.dataset.favLabel = withLabel ? '1' : '0';
  btn.title = 'Heart favorite (stored locally in your browser cookie)';
  syncHeartButton(btn, key, withLabel);
  btn.onclick = e => {
    e.stopPropagation();
    toggleFavorite(item);
  };
  return btn;
}

function syncPlayerFavAndShare(item) {
  const favBtn = $('#player-fav');
  const shareBtn = $('#player-share');
  if (!favBtn || !shareBtn) return;
  const key = favKeyFor(item);
  favBtn.dataset.favBtn = key || '';
  favBtn.dataset.favLabel = '0';
  syncHeartButton(favBtn, key, false);
  if (item && item.seg_id) {
    shareBtn.hidden = false;
    shareBtn.onclick = () => copyClipUrl(item.seg_id, shareBtn);
  } else {
    shareBtn.hidden = true;
  }
}

function syncFavoriteUi() {
  const count = favOrder.length;
  $('#fav-count-top').textContent = String(count);
  $('#open-favs-top').classList.toggle('has-favs', count > 0);
  $('#favs-drawer-title').textContent = `Hearted (${count})`;
  $('#favs-play-all').disabled = count === 0;

  document.querySelectorAll('[data-fav-btn]').forEach(btn => {
    syncHeartButton(btn, btn.dataset.favBtn, btn.dataset.favLabel === '1');
  });
  document.querySelectorAll('[data-fav-badge]').forEach(badge => {
    badge.classList.toggle('is-fav', favKeys.has(badge.dataset.favBadge));
  });
  if (!$('#favs-drawer').hidden) {
    renderFavoritesDrawer();
  }
}

function toggleFavorite(item) {
  const key = favKeyFor(item);
  if (!key) return;
  if (favKeys.has(key)) {
    favKeys.delete(key);
    favOrder = favOrder.filter(k => k !== key);
    showToast('Removed from cookie favorites');
  } else {
    favKeys.add(key);
    favOrder.unshift(key);
    favCache.set(key, {
      ...item,
      fav_key: key,
      episode_id: item.episode_id ?? item.id,
      blurb: item.blurb || item.snippet || item.text || '',
    });
    showToast('Saved to favorites ♥ (in your browser cookie)');
  }
  writeFavCookie();
  syncFavoriteUi();
}

async function hydrateFavorites() {
  const missingClips = [];
  const missingEps = [];
  for (const k of favOrder) {
    if (favCache.has(k)) continue;
    if (k.startsWith('c')) missingClips.push(k.slice(1));
    else if (k.startsWith('e')) missingEps.push(k.slice(1));
  }
  if (!missingClips.length && !missingEps.length) return;
  try {
    const qs = new URLSearchParams();
    if (missingClips.length) qs.set('clips', missingClips.join(','));
    if (missingEps.length) qs.set('episodes', missingEps.join(','));
    const data = await request(`/api/favorites/hydrate?${qs.toString()}`);
    for (const [sid, obj] of Object.entries(data.clips || {})) {
      favCache.set(`c${sid}`, obj);
    }
    for (const [eid, obj] of Object.entries(data.episodes || {})) {
      favCache.set(`e${eid}`, obj);
    }
  } catch (_) {}
}

async function renderFavoritesDrawer() {
  const list = $('#favs-list');
  if (!favOrder.length) {
    list.replaceChildren(
      node('li', 'No favorites yet. Tap ♡ on any spoken clip or episode to save it in your browser cookie.', 'queue-empty')
    );
    return;
  }
  await hydrateFavorites();
  list.replaceChildren();
  let rendered = 0;
  for (const key of favOrder) {
    const item = favCache.get(key);
    if (!item) continue;
    rendered += 1;
    const li = node('li', '', 'queue-item');
    const main = node('div', '', 'qi-main');
    main.onclick = () => {
      playNow(item);
      if (item.seg_id) openNodeInspector(item);
    };
    const metaLabel =
      item.start !== null && item.start !== undefined
        ? `♥ CLIP · ${(item.approx ? '~' : '') + fmtTime(item.start)}`
        : '♥ EPISODE · FROM START';
    main.append(node('span', metaLabel, 'qi-meta'), node('span', item.title, 'qi-title'));
    if (item.blurb) main.append(node('span', item.blurb, 'qi-snip'));

    const acts = node('div', '', 'qi-actions');
    if (item.seg_id) {
      acts.append(makeShareButton(item.seg_id, '🔗', 'secondary'));
    }
    const qBtn = node('button', '+Q', 'secondary');
    qBtn.type = 'button';
    qBtn.title = 'Add to audio queue';
    qBtn.onclick = e => {
      e.stopPropagation();
      enqueue(item, false);
      qBtn.textContent = '✓';
      setTimeout(() => { qBtn.textContent = '+Q'; }, 1000);
    };
    const unfav = node('button', '♥', 'secondary heart-btn is-fav');
    unfav.type = 'button';
    unfav.title = 'Remove from favorites';
    unfav.onclick = e => {
      e.stopPropagation();
      toggleFavorite(item);
    };
    acts.append(qBtn, unfav);
    li.append(main, acts);
    list.append(li);
  }
  if (!rendered) {
    list.append(node('li', 'Saved favorite items could not be found in the current archive.', 'queue-empty'));
  }
}

$('#open-favs-top').onclick = () => {
  const drawer = $('#favs-drawer');
  drawer.hidden = !drawer.hidden;
  if (!drawer.hidden) {
    $('#queue-drawer').hidden = true;
    renderFavoritesDrawer();
  }
};
$('#favs-close').onclick = () => { $('#favs-drawer').hidden = true; };
$('#favs-clear').onclick = () => {
  favOrder = [];
  favKeys = new Set();
  writeFavCookie();
  syncFavoriteUi();
  showToast('Cleared cookie favorites');
};
$('#favs-play-all').onclick = async () => {
  await hydrateFavorites();
  const items = favOrder.map(k => favCache.get(k)).filter(i => i && i.audio);
  if (!items.length) return;
  const startIdx = playQueue.length;
  for (const it of items) enqueue(it, false);
  playQueueIndex(startIdx, true);
  $('#favs-drawer').hidden = true;
};
$('#player-fav').onclick = () => {
  const cur = playQueue[playIndex];
  if (cur) toggleFavorite(cur);
};

async function loadSharedClipFromUrl() {
  const pathMatch = window.location.pathname.match(/^\/clip\/(\d+)$/);
  const qs = new URLSearchParams(window.location.search);
  const segIdStr = pathMatch ? pathMatch[1] : qs.get('clip');
  const qParam = qs.get('q');
  if (qParam) {
    $('#query').value = qParam;
  }
  if (!segIdStr || !/^\d+$/.test(segIdStr)) return;

  try {
    const clip = await request(`/api/clip/${segIdStr}`);
    const banner = $('#shared-clip-banner');
    banner.hidden = false;
    renderAvatarInto($('#shared-avatar'), clip.image, clip.entity_type || 'clip', clip.title);
    if (clip.image?.resolve && $('#auto-images').checked) {
      resolveSingleImage(clip.image).then(res => {
        if (res?.status === 'ready') {
          renderAvatarInto($('#shared-avatar'), res, clip.entity_type || 'clip', clip.title);
        }
      });
    }
    const ts = (clip.approx ? '~' : '') + fmtTime(clip.start);
    $('#shared-badge').textContent = `SHARED SPOKEN CLIP #${clip.seg_id} · ${ts}`;
    $('#shared-title').textContent = clip.title;
    $('#shared-quote').textContent = `“${clip.text}”`;

    const ctxParts = [
      ...(clip.context_before || []).map(c => c.text),
      ...(clip.context_after || []).map(c => c.text),
    ];
    const ctxEl = $('#shared-context');
    if (ctxParts.length) {
      ctxEl.hidden = false;
      ctxEl.textContent = `Context: …${ctxParts.join(' · ').slice(0, 260)}…`;
    } else {
      ctxEl.hidden = true;
    }

    const acts = $('#shared-actions');
    acts.replaceChildren();
    const playBtn = node('button', `▶ Play at ${ts}`);
    playBtn.type = 'button';
    playBtn.disabled = !clip.audio;
    playBtn.onclick = () => playNow(clip);
    acts.append(
      playBtn,
      makeHeartButton(clip, true),
      makeShareButton(clip.seg_id, '🔗 Copy link')
    );
    if (clip.indexed === 'complete' || clip.indexed === 'partial') {
      const trBtn = node('button', 'Transcript', 'secondary');
      trBtn.type = 'button';
      trBtn.onclick = () => openTranscript(clip.episode_id);
      acts.append(trBtn);
    }

    // Queue & attempt playback at the shared timestamp (browsers may require 1 click if autoplay is blocked)
    if (clip.audio) {
      playNow(clip);
    }
    selectedNodeId = clip.id;
    const matchNode = document.querySelector(`.g-node[data-id="${clip.id}"]`);
    if (matchNode) matchNode.classList.add('is-selected');
    openNodeInspector(clip);
  } catch (e) {
    showToast(`Shared clip #${segIdStr} not found`);
  }
}

$('#shared-close').onclick = () => {
  $('#shared-clip-banner').hidden = true;
  setBrowserUrl('/', ($('#query').value || '').trim());
};

/* ==================== INIT ==================== */

let wasRunning = false;
setInterval(async () => {
  await update();
  if (wasRunning && !status.running) search();
  wasRunning = status.running;
}, 3000);

window.addEventListener('resize', () => {
  if (viewMode === 'graph' && layoutNodes.length) fitGraph();
});

readFavCookie();
syncFavoriteUi();
loadSavedQueue();
const initQs = new URLSearchParams(window.location.search);
if (initQs.get('q')) $('#query').value = initQs.get('q');
update().then(async () => {
  await search();
  await loadSharedClipFromUrl();
});
