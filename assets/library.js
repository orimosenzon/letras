// Local library, discovery and YouTube link handling. No account or remote history.
const $ = id => document.getElementById(id);
const storage = {
  getItem(key) { try { return localStorage.getItem(key); } catch { return null; } },
  setItem(key, value) {
    try { localStorage.setItem(key, value); return true; }
    catch { setStatus('Allow site storage to save changes in this browser.', true); return false; }
  },
  removeItem(key) { try { localStorage.removeItem(key); } catch {} }
};

const videoPattern = /^[\w-]{11}$/;
const videoUrl = v => 'https://www.youtube.com/watch?v=' + v;
const videoHosts = ['youtube.com', 'music.youtube.com', 'm.youtube.com', 'youtube-nocookie.com'];
function secondsFrom(value) {
  const text = (value || '').toLowerCase();
  const parts = text.match(/^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$/);
  const seconds = parts ? (+parts[1] || 0) * 3600 + (+parts[2] || 0) * 60 + (+parts[3] || 0) : Number(text);
  return seconds >= 0 && seconds < 86400 ? seconds : 0;
}

function parseLink(input) {
  const looksLikeUrl = /^(?:https?:\/\/|(?:www\.|music\.|m\.)?(?:youtube(?:-nocookie)?\.com|youtu\.be)\/)/i;
  if (!looksLikeUrl.test(input)) return null;
  try {
    const u = new URL(/^https?:\/\//i.test(input) ? input : 'https://' + input);
    const host = u.hostname.replace(/^www\./, '');
    const path = u.pathname.replace(/\/+$/, '').split('/').slice(1);
    let v;
    if (u.username || u.password) return {};
    if (host === 'youtu.be' && path.length === 1) v = path[0];
    else if (videoHosts.includes(host)) {
      if (path.length === 1 && path[0] === 'watch') v = u.searchParams.get('v');
      if (path.length === 2 && ['shorts', 'embed', 'live', 'v'].includes(path[0])) v = path[1];
    } else if (u.origin === location.origin && path[0] === 'song') v = path[1];
    if (!v || !videoPattern.test(v)) return {};
    const t = u.searchParams.get('t') || u.searchParams.get('start') || new URLSearchParams(u.hash.slice(1)).get('t');
    return { v, start: secondsFrom(t), lang: u.origin === location.origin ? u.searchParams.get('lang') : '' };
  } catch { return {}; }
}
function ytVideoId(url) { return parseLink(url)?.v || null; }

// The artwork is a single local sheet. These are real, playable YouTube uploads.
const picks = [
  ['yKNxeF4KMsY', 'Yellow', 'Coldplay', 'Coldplay - Yellow (Official Video)'],
  ['QDYfEBY9NM4', 'Let It Be', 'The Beatles', 'The Beatles - Let It Be (Remastered 2009)'],
  ['mOd-hetRES0', 'עוף גוזל', 'אריק איינשטיין'],
  ['ttEMYvpoR-k', 'Hallelujah', 'Leonard Cohen'],
  ['9cpFiFRchiw', 'Solo le pido a Dios', 'Mercedes Sosa'],
  ['JGwWNGJdvx8', 'Shape of You', 'Ed Sheeran'],
  ['rm9coqlk8fY', 'Knockin’ on Heaven’s Door', 'Bob Dylan'],
  ['0y0gaLiyiak', 'רכבת לילה לקהיר', 'משינה'],
  ['WZM4iXT3-ic', 'עטור מצחך', 'אריק איינשטיין'],
  ['hsmAqYE1fTg', 'Amor de mis amores', 'Paco'],
  ['c6zN9U7mxrM', 'לו יהי', 'חוה אלברשטיין'],
  ['NAEppFUWLfc', 'The Sound of Silence', 'Simon & Garfunkel']
].map(([v, name, artist, title], index) => ({v, name, artist, index, title: title || artist + ' - ' + name}));

const icon = name => '<svg class="icon" aria-hidden="true" width="20" height="20" viewBox="0 0 24 24"><use href="#i-' + name + '"/></svg>';
const openSong = song => selectSong({url: videoUrl(song.v), title: song.title, duration: song.duration});
const activeSong = () => ({v: currentVideoId, title: currentSongTitle, duration: songDurationHint});
let libraryView = 'discover';

function readList(key) {
  try {
    const songs = JSON.parse(storage.getItem('letras_' + key));
    return Array.isArray(songs) ? songs.filter(s => s && videoPattern.test(s.v) && typeof s.title === 'string') : [];
  } catch { return []; }
}
const recentSongs = () => readList('recent');
const favorites = () => readList('favorites');

function addRecent(v, title, duration) {
  if (!v || !title) return;
  const list = recentSongs().filter(r => r.v !== v);
  list.unshift({ v, title, duration: duration || null });
  storage.setItem('letras_recent', JSON.stringify(list.slice(0, 30)));
}

function toggleFavorite({v, title, duration}) {
  if (!v || !title) return;
  const songs = favorites();
  const next = songs.filter(s => s.v !== v);
  if (next.length === songs.length) next.unshift({v, title, duration});
  if (!storage.setItem('letras_favorites', JSON.stringify(next))) return;
  updateHearts();
  if (currentScreen === 'search' && libraryView !== 'discover') renderRecent();
}

function updateHearts() {
  const saved = new Set(favorites().map(s => s.v));
  const playerBtn = $('player-save');
  playerBtn.dataset.song = currentVideoId || '';
  playerBtn.disabled = !currentSongTitle;
  document.querySelectorAll('.heart[data-song]').forEach(btn => {
    const on = saved.has(btn.dataset.song);
    btn.setAttribute('aria-pressed', String(on));
    btn.title = on ? 'Remove from favorites' : 'Add to favorites';
    btn.setAttribute('aria-label', btn.title + (btn.dataset.title ? ' · ' + btn.dataset.title : ''));
  });
}

function heartFor(song) {
  const btn = document.createElement('button');
  btn.className = 'heart';
  btn.dataset.song = song.v;
  btn.dataset.title = song.title;
  btn.innerHTML = icon('heart');
  btn.onclick = () => toggleFavorite(song);
  return btn;
}

function libraryCard(song) {
  const item = document.createElement('article');
  item.className = 'record';
  const pick = picks.find(p => p.v === song.v);
  const play = document.createElement('button');
  play.className = 'record-play';
  play.title = song.title;
  const cover = document.createElement('span');
  cover.className = 'cover';
  if (pick) {
    cover.style.setProperty('--x', (pick.index % 4) * (100/3) + '%');
    cover.style.setProperty('--y', Math.floor(pick.index / 4) * 50 + '%');
  } else {
    cover.style.backgroundImage = 'url("https://i.ytimg.com/vi/' + song.v + '/mqdefault.jpg")';
    cover.classList.add('thumbnail');
  }
  cover.innerHTML = '<span class="play-dot">' + icon('play') + '</span>';
  const name = document.createElement('strong');
  name.dir = 'auto';
  name.textContent = pick?.name || song.title;
  play.append(cover, name);
  if (pick) {
    const by = document.createElement('span');
    by.dir = 'auto';
    by.textContent = pick.artist;
    play.append(by);
  }
  play.onclick = () => openSong(song);
  item.append(play, heartFor(song));
  return item;
}

function renderRecent() {
  const home = libraryView === 'discover';
  const history = libraryView === 'history';
  const list = home ? recentSongs().slice(0, 6) : history ? recentSongs() : favorites();
  $('recent').classList.toggle('hidden', home && !list.length);
  $('picks').classList.toggle('hidden', !home && list.length > 0);
  $('library-title').textContent = home ? 'Recently played' : history ? 'Listening history' : 'Favorites';
  const action = $('history-action');
  action.classList.toggle('hidden', !list.length || libraryView === 'favorites');
  action.textContent = home ? 'View history' : 'Clear history';
  action.onclick = home ? () => showLibrary('history') : () => {
    if (window.confirm('Clear your listening history on this browser?')) {
      storage.removeItem('letras_recent');
      renderRecent();
    }
  };
  $('recent-list').replaceChildren(...list.map(libraryCard));
  if (!home && !list.length) {
    const message = document.createElement('p');
    message.className = 'empty-library';
    message.textContent = history ? 'Songs you open will appear here on this device.' :
      'Tap the heart on a song to save it here on this device.';
    $('recent-list').append(message);
  }
  updateHearts();
  requestAnimationFrame(updateArrows);
}

function updateArrows() {
  const list = $('pick-list');
  $('prev-picks').disabled = list.scrollLeft <= 1;
  $('next-picks').disabled = list.scrollLeft + list.clientWidth >= list.scrollWidth - 1;
}

function movePicks(direction) {
  const list = $('pick-list');
  const stride = list.children[1].offsetLeft - list.children[0].offsetLeft;
  const count = Math.max(1, Math.round(list.clientWidth / stride));
  list.scrollBy({left: direction * count * stride, behavior: motion()});
}

function shufflePick() {
  const others = picks.filter(p => p.v !== recentSongs()[0]?.v);
  openSong(others[Math.floor(Math.random() * others.length)]);
}

function showLibrary(view) {
  const target = view === 'discover' ? '/' : '/?library=' + view;
  if (location.pathname + location.search !== target) pushNav(target);
  showSearch(view);
  window.scrollTo(0, 0);
}

function highlightView(view) {
  document.querySelectorAll('nav [data-view]').forEach(link => {
    if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
}

function clearSearch() {
  $('searchInput').value = '';
  closeSuggest();
  setStatus('');
  $('searchInput').focus();
}

function openHelp() { $('shortcuts').showModal(); }

document.querySelectorAll('nav [data-view]').forEach(link => link.addEventListener('click', event => {
  if (event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  showLibrary(link.dataset.view);
}));
$('pick-list').replaceChildren(...picks.map(libraryCard));
$('pick-list').addEventListener('scroll', updateArrows, {passive: true});
window.addEventListener('resize', updateArrows);
window.addEventListener('storage', () => currentScreen === 'search' ? renderRecent() : updateHearts());
$('shortcuts').addEventListener('click', event => {
  if (event.target === $('shortcuts') && !event.target.matches(':hover')) event.target.close();
});
document.addEventListener('keydown', e => {
  if (e.key === '?' && !e.ctrlKey && !e.metaKey && !e.altKey &&
      !e.target.matches('input,textarea,select') && !$('shortcuts').open) {
    e.preventDefault();
    openHelp();
  }
});

// Filter only the pages the listener requested. A sparse match should never trigger
// an automatic crawl through every remaining page.
let resultsFilter = 'all';

function resetFilters() {
  resultsFilter = 'all';
  $('filter-status').textContent = '';
  $('filters').classList.add('hidden');
  $('filter-more').classList.add('hidden');
}

function refreshFilters() {
  const counts = {all: 0, lyrics: 0, synced: 0, pending: 0};
  for (const button of $('results-grid').querySelectorAll('[data-lyrics]')) {
    const state = button.dataset.lyrics;
    const hasLyrics = state === 'synced' || state === 'plain';
    counts.all++;
    if (hasLyrics) counts.lyrics++;
    if (state === 'synced') counts.synced++;
    if (state === 'pending') counts.pending++;
    const match = resultsFilter === 'all' || (resultsFilter === 'lyrics' ? hasLyrics : state === 'synced');
    button.parentElement.classList.toggle('hidden', !match);
  }
  for (const button of $('filters').children) {
    const filter = button.dataset.match;
    button.setAttribute('aria-pressed', String(filter === resultsFilter));
    if (button.firstElementChild) button.firstElementChild.textContent = counts[filter];
  }
  const filtering = resultsFilter !== 'all';
  $('filter-status').textContent = !filtering ? '' : counts.pending ? 'Checking more songs for lyrics…'
    : counts[resultsFilter] || loadingMore ? '' : 'No matches in these results. Try All to see every version.';
  $('filter-more').classList.toggle('hidden', !filtering || loadingMore || nextOffset === null ||
    $('results-end').classList.contains('error'));
}

$('filters').addEventListener('click', event => {
  const button = event.target.closest('[data-match]');
  if (!button) return;
  resultsFilter = button.dataset.match;
  refreshFilters();
  maybeLoadMore();
});
