// Controls use the same timeline as line highlighting, including the listener's offset.
const motion = () => matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
let loopIndex = -1;
let loopSeekAt = 0;
let textSize = Number(storage.getItem('letras_size')) || 0;

function resizeLyrics(step) {
  textSize = Math.max(-2, Math.min(4, textSize + step));
  $('reader').style.setProperty('--scale', 1 + textSize * 0.1);
  $('smaller').disabled = textSize <= -2;
  $('larger').disabled = textSize >= 4;
  if (step) {
    storage.setItem('letras_size', textSize);
    renderChords();
    followLine();
  }
}
resizeLyrics(0);

function centerLine(el, behavior = motion()) {
  if (!el) return;
  const box = $('lyrics');
  const line = el.getBoundingClientRect();
  const rect = box.getBoundingClientRect();
  box.scrollTo({top: box.scrollTop + line.top - rect.top - Math.max(0, (box.clientHeight - line.height) / 2), behavior});
}

let followTimer;
function holdScroll() {
  if (!isSynced && !estReady) return;
  userScrollUntil = Date.now() + 6500;
  $('follow').classList.remove('hidden');
  clearTimeout(followTimer);
  followTimer = setTimeout(followLine, 6500);
}
function followLine() {
  clearTimeout(followTimer);
  userScrollUntil = 0;
  $('follow').classList.add('hidden');
  centerLine($('lyrics').querySelector('.segment.active'));
}

function togglePlay() {
  if (!ytPlayer?.getPlayerState) return;
  if (ytPlayer.getPlayerState() === 1) ytPlayer.pauseVideo();
  else ytPlayer.playVideo();
}
function setLoop(index) {
  loopIndex = index;
  loopSeekAt = 0;
  $('repeat').setAttribute('aria-pressed', String(index >= 0));
  $('repeat').title = index >= 0 ? 'Stop repeating (R)' : 'Repeat current line (R)';
}
function toggleRepeat() {
  if ($('repeat').disabled) return;
  setLoop(loopIndex >= 0 ? -1 : lastSegIdx);
  if (loopIndex >= 0) {
    followLine();
    ytPlayer.seekTo(Math.max(0, segments[loopIndex].start - syncOffset), true);
    ytPlayer.playVideo();
  }
}
function cycleSpeed() {
  const speeds = usableSpeeds();
  if (speeds.length > 1) {
    const rate = speeds[(speeds.indexOf(ytPlayer.getPlaybackRate()) + 1) % speeds.length];
    ytPlayer.setPlaybackRate(rate);
  }
}
function usableSpeeds() {
  const rates = ytPlayer?.getAvailablePlaybackRates?.() || [];
  return [1, 0.75, 0.5, 1.25, 1.5].filter(rate => rates.includes(rate));
}
function resetPractice() {
  checkBuffering(0);
  setLoop(-1);
  followLine();
  $('practice').querySelectorAll('button').forEach(b => b.disabled = true);
  $('speed').textContent = '1×';
  $('zen-play').disabled = true;
  displayPlaying(false);
}
function displayPlaying(playing) {
  const label = playing ? 'Pause' : 'Play';
  if ($('play-toggle').title === label) return;
  for (const button of [$('play-toggle'), $('zen-play')]) {
    button.setAttribute('aria-label', label);
    button.title = label;
    button.innerHTML = icon(playing ? 'pause' : 'play');
  }
}
function updatePractice(t) {
  checkBuffering(ytPlayer.getPlayerState?.(), t - syncOffset);
  const playing = ytPlayer.getPlayerState?.() === 1;
  const timed = (isSynced || estReady) && segments.length > 0;
  if (loopIndex >= 0 && segments[loopIndex] && playing && Date.now() > loopSeekAt) {
    const start = segments[loopIndex].start;
    const end = segments[loopIndex + 1]?.start ?? ytPlayer.getDuration() + syncOffset;
    if (t < start - 0.4 || t > end + 0.65 || end <= start) setLoop(-1);
    else if (t >= end - 0.08) {
      ytPlayer.seekTo(Math.max(0, start - syncOffset), true);
      loopSeekAt = Date.now() + 350;
    }
  }
  displayPlaying(playing);
  $('play-toggle').disabled = false;
  $('zen-play').disabled = false;
  $('repeat').disabled = !timed || lastSegIdx < 0;
  if (shareUpdateCounter % 5 === 0) {
    $('speed').disabled = usableSpeeds().length < 2;
    $('speed').textContent = (ytPlayer.getPlaybackRate?.() || 1) + '×';
    $('practice').querySelectorAll('.line-step').forEach(button => button.disabled = !timed);
  }
}

function toggleTools(expanded = !$('player-top').classList.contains('show-tools')) {
  $('player-top').classList.toggle('show-tools', expanded);
  $('tools-switch').setAttribute('aria-expanded', String(expanded));
  $('tools-switch').textContent = expanded ? 'Show video' : 'Instruments';
  $('player-top').scrollTop = 0;
  requestAnimationFrame(followLine);
}

let centerFrame;
function scheduleCenter() {
  cancelAnimationFrame(centerFrame);
  centerFrame = requestAnimationFrame(() => {
    if (currentScreen === 'player' && Date.now() > userScrollUntil) {
      centerLine($('lyrics').querySelector('.segment.active'), 'auto');
    }
  });
}
window.addEventListener('resize', scheduleCenter);

let bufferingSince = null;
function checkBuffering(state, time) {
  const waiting = state === 3 || state === -1;
  if (!waiting) {
    bufferingSince = null;
    $('buffering').classList.add('hidden');
    return;
  }
  bufferingSince ??= Date.now();
  if (Date.now() - bufferingSince > 8000 && $('buffering').classList.contains('hidden')) {
    $('buffering').querySelector('a').href = videoUrl(currentVideoId) + '&t=' + Math.floor(Math.max(0, time));
    $('buffering').classList.remove('hidden');
  }
}

function retryPlayback(at = pendingSeekTime || ytPlayer.getCurrentTime()) {
  checkBuffering(0);
  setLoop(-1);
  pendingSeekTime = at;
  ytPlayer.loadVideoById(currentVideoId);
}
