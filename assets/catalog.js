// Keep catalog links separate from playable YouTube results and their lyric checks.
const sourceNames = {youtube: 'YouTube', spotify: 'Spotify', apple: 'Apple Music'};
let searchSource = 'youtube';

function setSource(source) {
  searchSource = Object.hasOwn(sourceNames, source) ? source : 'youtube';
  closeSuggest();
  for (const button of $('search-sources').children) {
    button.setAttribute('aria-pressed', String(button.dataset.source === searchSource));
  }
  const input = $('searchInput');
  input.placeholder = searchSource === 'youtube' ? 'Song, artist or YouTube link' : 'Song or artist';
  input.setAttribute('aria-label', 'Search ' + sourceNames[searchSource] + ' by song or artist' +
    (searchSource === 'youtube' ? ', or paste a YouTube link' : ''));
  input.setAttribute('aria-autocomplete', searchSource === 'youtube' ? 'list' : 'none');
}

$('search-sources').addEventListener('click', event => {
  const source = event.target.closest('button')?.dataset.source;
  if (!source) return;
  const input = $('searchInput');
  if (input.value.trim() && !parseLink(input.value.trim())) {
    setSource(source);
    doSearch();
  } else {
    if (currentScreen === 'results') goHome();
    setSource(source);
    setStatus('');
    input.focus();
  }
});

function prepareCatalog(source, q) {
  const link = $('catalog-link');
  link.classList.toggle('hidden', source === 'youtube');
  $('results-head').textContent = '';
  $('catalog-note').textContent = '';
  $('catalog-results').replaceChildren();
  if (source === 'youtube') return;

  const name = sourceNames[source];
  $('results-head').textContent = name + ' matches for “' + q + '”';
  link.href = source === 'spotify'
    ? 'https://open.spotify.com/search/' + encodeURIComponent(q) + '/tracks'
    : 'https://music.apple.com/il/search?term=' + encodeURIComponent(q);
  link.querySelector('span').textContent = 'Search all of ' + name;
  $('catalog-note').textContent = (source === 'spotify'
    ? 'ListenBrainz matches songs from Apple Music or MusicBrainz to Spotify. ' : '') +
    'Choose “Find lyrics” to look up a YouTube version in Letras.';
  $('catalog-results').innerHTML = '<li class="skeleton" aria-hidden="true"></li>'.repeat(6);
}

function renderCatalog(source, tracks) {
  const name = sourceNames[source];
  const list = $('catalog-results');
  list.replaceChildren();
  setStatus(tracks.length ? '' : 'No matches here. Try fewer words or search directly on ' + name + '.');
  for (const track of tracks) {
    const row = document.createElement('li');
    const label = track.artist + ' – ' + track.title;
    const album = track.album ? ' · <bdi>' + escapeHtml(track.album) + '</bdi>' : '';
    row.innerHTML =
      '<a class="catalog-track" target="_blank" rel="noopener noreferrer">' +
        '<span class="catalog-disc" aria-hidden="true"></span>' +
        '<span class="catalog-details"><strong dir="auto">' + escapeHtml(track.title) + '</strong>' +
        '<span><bdi>' + escapeHtml(track.artist) + '</bdi>' + album + '</span></span>' +
        '<span class="catalog-duration">' + fmtDuration(track.duration) + '</span>' +
        '<span class="catalog-open">' + icon(source) + '<span>' + name + '</span>' + icon('external') + '</span>' +
      '</a><button class="catalog-lyrics">' + icon('wave') + 'Find lyrics</button>';
    const link = row.querySelector('a');
    link.href = track.url;
    link.setAttribute('aria-label', 'Open ' + label + ' on ' + name + ' in a new tab');
    link.title = label + (track.album ? ' · ' + track.album : '');
    const button = row.querySelector('button');
    button.setAttribute('aria-label', 'Find lyrics for ' + label + ' on YouTube');
    button.onclick = () => {
      setSource('youtube');
      $('searchInput').value = Array.from(track.artist + ' ' + track.title).slice(0, 300).join('');
      doSearch();
    };
    list.append(row);
  }
}
