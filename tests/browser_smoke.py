"""Offline browser checks. Run from the project root with Playwright and Chromium installed."""
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app

ORIGIN = "http://localhost:5001"
VIDEO = "yKNxeF4KMsY"
SONG = {"title": "שיר בדיקה", "url": f"https://www.youtube.com/watch?v={VIDEO}",
        "thumbnail": "/assets/vinyl.webp", "duration": 152, "lrc_status": "pending"}
LINES = [{"text": f"שורה {i}", "start": 4 * i} for i in range(32)]
CATALOG_URLS = {"apple": "https://music.apple.com/il/song/1571283704",
                "spotify": "https://open.spotify.com/track/1ypKRIPxUO01d6dQ6v6KrG"}
# Local clock for testing app controls without playing any actual media.
PLAYER = """
window.YT = {Player: class {
  constructor(id, opts) {
    this.events = opts.events;
    this.video = opts.videoId;
    this.t = 0;
    this.rate = 1;
    setTimeout(() => opts.events.onReady({target:this}), 0);
  }
  stopVideo() { this.state = 0; }
  getPlayerState() { return this.state; }
  getVideoData() { return {video_id:this.video}; }
  getCurrentTime() { return this.t; }
  getDuration() { return 152; }
  seekTo(t) { this.t = t; }
  playVideo() { this.state = 1; this.events.onStateChange({data:1,target:this}); }
  pauseVideo() { this.state = 2; }
  loadVideoById(v) { this.video = v; this.t = 0; this.playVideo(); }
  getAvailablePlaybackRates() { return [.5,.75,1]; }
  getPlaybackRate() { return this.rate; }
  setPlaybackRate(rate) { this.rate = rate; }
}};
window.onYouTubeIframeAPIReady();
"""


def serve(route):
    url = urlparse(route.request.url)
    path, query = url.path, parse_qs(url.query)
    if path == '/iframe_api':
        return route.fulfill(content_type="application/javascript", body=PLAYER)
    if not route.request.url.startswith(ORIGIN + "/"):
        return route.abort()
    if path == '/' or path.startswith('/assets/'):
        with app.test_client() as client:
            response = client.get(path)
            route.fulfill(body=response.data, content_type=response.content_type)
            response.close()
        return
    if path == '/api/search':
        if query['q'] == ['error']:
            return route.fulfill(status=503, json={"error": "Offline"})
        if query['q'] == ['empty']:
            return route.fulfill(json={"results": []})
        if 'source' in query:
            track = dict(title="עוף גוזל", artist="Arik Einstein", album="Album <b>1</b>",
                         duration=262, url=CATALOG_URLS[query['source'][0]])
            return route.fulfill(json={"results": [track], "next": None})
        other = dict(SONG, url="https://youtu.be/Ab_c01-ef12", lrc_status="plain")
        return route.fulfill(json={"results": [SONG, other], "next": None, "query": "בדיקה"})
    if path == '/api/lrc_check':
        return route.fulfill(json={"status": "synced"})
    if path == '/api/suggest':
        return route.fulfill(json={"suggestions": ["בדיקה", "שיר"]})
    if path == '/api/job_id':
        return route.fulfill(json={"id": "demo"})
    if path == '/api/process':
        return route.fulfill(json={**SONG, "segments": LINES, "synced": True,
                                   "translations": {"en": ["Line"] * len(LINES)}, "id": "demo"})
    if path == '/api/translate':
        return route.fulfill(json={"translations": ["Late"] * len(LINES)})
    raise AssertionError(path)


def check_catalog(page):
    search = page.locator("#searchInput")
    track = page.locator(".catalog-track")
    page.click('[data-source=spotify]')
    search.fill('עוף & גוזל')
    search.press('Enter')
    expect(track).to_have_attribute("href", CATALOG_URLS["spotify"])
    expect(track).to_contain_text("Album <b>1</b>")
    expect(page.locator("#filters")).to_be_hidden()
    assert "%26" in page.locator("#catalog-link").get_attribute("href")
    assert page.evaluate('document.body.scrollWidth <= innerWidth')
    page.click('[data-source=apple]')
    expect(track).to_have_attribute("href", CATALOG_URLS["apple"])
    expect(search).to_have_value("עוף & גוזל")
    page.reload()
    expect(track).to_have_attribute("href", CATALOG_URLS["apple"])
    page.go_back()
    expect(track).to_have_attribute("href", CATALOG_URLS["spotify"])
    page.click(".catalog-lyrics")
    expect(search).to_have_value("Arik Einstein עוף גוזל")
    expect(page.locator("#filters")).to_be_visible()
    expect(page.locator("#catalog-link")).to_be_hidden()
    expect(track).to_have_count(0)
    page.go_back()
    expect(track).to_have_attribute("href", CATALOG_URLS["spotify"])
    for term, message in [("empty", "No matches"), ("error", "Offline")]:
        search.fill(term)
        search.press('Enter')
        expect(page.locator('#search-status')).to_contain_text(message)
        expect(page.locator("#catalog-link")).to_be_visible()
        expect(track).to_have_count(0)
    expect(page.locator("#retry-search")).to_be_visible()
    page.click("#brand")
    expect(page.locator('[data-source=youtube]')).to_have_attribute("aria-pressed", "true")


def check(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", serve)
    page.set_default_timeout(3500)
    page.goto(ORIGIN)
    check_catalog(page)
    expect(page.locator("#pick-list .record")).to_have_count(12)
    page.click("#next-picks")
    expect(page.locator("#prev-picks")).to_be_enabled()
    page.locator("#pick-list .heart").nth(6).click()
    page.click("nav [data-view=favorites]")
    page.reload()
    expect(page.locator("#recent-list .record")).to_have_count(1)
    page.click("#recent-list .heart")
    expect(page.locator("#recent-list .record")).to_have_count(0)
    page.click("nav [data-view=discover]")
    search = page.locator("#searchInput")
    search.fill('test')
    page.wait_for_selector('.suggest-item')
    search.press('ArrowDown')
    search.press('Enter')
    expect(page.locator('#related')).to_contain_text('בדיקה')
    expect(page.locator('.song-card-badge').first).to_have_text('Synced lyrics')
    page.click('[data-match=lyrics]')
    expect(page.locator('.result-item:visible')).to_have_count(2)
    page.click('[data-match=synced]')
    expect(page.locator('.result-item:visible')).to_have_count(1)
    page.click('.song-card')
    expect(page.locator("#seg-0")).to_be_visible()
    page.click("#seg-2")
    page.wait_for_function('lastSegIdx===2')
    page.click('#repeat')
    page.evaluate('ytPlayer.t = 12')
    page.wait_for_function('ytPlayer.t === 8')
    page.click('#speed')
    expect(page.locator('#speed')).to_have_text('0.75×')
    page.click('#larger')
    page.click('#zen-btn')
    page.keyboard.press('Escape')
    expect(page.locator('#player-back')).to_be_visible()
    # A late answer from the previous translation must not replace the chosen language.
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = (...args) => args[0] === '/api/translate'
          ? new Promise(resolve => {window.finish = () => resolve(original(...args));}) : original(...args);
    }""")
    page.select_option('#translate-select', 'es')
    page.select_option('#translate-select', 'en')
    with page.expect_response("**/api/translate"):
        page.evaluate('finish()')
    page.wait_for_timeout(150)
    expect(page.locator("#tr-2")).to_have_text('Line')
    page.click("#player-save")
    page.click("#player-back")
    expect(page.locator(".result-item .heart").first).to_have_attribute("aria-pressed", "true")
    for term, expected in [('error', 'Offline'), ('empty', 'No matches'), ('https://youtube.com/watch', 'Paste a link')]:
        search.fill(term)
        search.press('Enter')
        expect(page.locator('#search-status')).to_contain_text(expected)
    search.fill(f'https://youtu.be/{VIDEO}?t=1m10s')
    search.press('Enter')
    page.wait_for_function('lastSegIdx===17 && ytPlayer.t===70')
    page.evaluate('ytPlayer.state=3; bufferingSince=Date.now()-9000')
    expect(page.locator('#buffering')).to_be_visible()
    page.click('#buffering button:last-of-type')
    expect(page.locator('#buffering')).to_be_hidden()
    assert page.evaluate('document.body.scrollWidth <= innerWidth')
    page.click('#player-back')
    page.click("nav [data-view=history]")
    expect(page.locator("#recent-list .record")).to_have_count(1)
    assert not errors, errors
    page.close()
    print(f"OK {width}px")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which('google-chrome') or shutil.which('chromium'))
        for size in (1280, 390, 320):
            check(browser, size)
        browser.close()
