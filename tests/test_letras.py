"""Run with python3 -m unittest discover -s tests. Never contacts external services."""
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import app
import transcriber as t


VIDEO = 'Ab_c01-ef12'
URL = t.video_url(VIDEO)


class LyricsTests(unittest.TestCase):
    def test_chorus_and_order(self):
        result = t._parse_lrc('[ar:Artist]\n[0:08][01:05.125]chorus\n[00:02,45]verse\n[00:11.00]')
        self.assertEqual([s['start'] for s in result], [2.45, 8, 65.125])
        self.assertEqual(result[0]['end'], 8)
        self.assertEqual(result[2]['text'], 'chorus')

    def test_inline_word_timing(self):
        result = t._parse_lrc('[00:02][00:12]<00:02>שלום <00:03.5>עולם<00:04>')
        self.assertEqual(result[1]['text'], 'שלום עולם')
        self.assertEqual(result[1]['words'][-1], {'word': 'עולם', 'start': 13.5, 'end': 14})
        bad = t._parse_lrc('[00:05]<00:01>early')
        self.assertEqual(bad[0]['text'], 'early')
        self.assertFalse(bad[0]['words'])

    def test_script_detection(self):
        self.assertEqual(t._detect_language('春天的歌声'), 'zh')
        self.assertEqual(t._detect_language('春の歌を歌う'), 'ja')
        self.assertEqual(t._detect_language('יום חדש'), 'he')


class ApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for module in (app, t):
            override = patch.object(module, 'STATIC_DIR', tmp.name)
            override.start()
            self.addCleanup(override.stop)
        self.client = app.app.test_client()
        self.song_id = t.url_id(URL)
        self.path = Path(tmp.name, self.song_id + '.json')
        self.data = dict(id=self.song_id, url=URL, title='שיר לבדיקה', lang='he',
                         synced=True, source='lrclib', credits_version=6,
                         segments=[{'start': 1, 'text': 'שלום'}, {'start': 3, 'text': 'עולם'}])
        t.write_song(self.path, self.data)

    @patch('app.helperq.ask')
    def test_links_share_one_job_and_song(self, ask):
        for link in [URL, URL + '&list=PL123', 'youtu.be/' + VIDEO + '?t=1m',
                     'https://m.youtube.com/shorts/' + VIDEO,
                     'https://www.youtube-nocookie.com/embed/' + VIDEO,
                     'https://music.youtube.com/watch?v=' + VIDEO]:
            job = self.client.post('/api/job_id', json={'url': link})
            self.assertEqual(job.json['id'], self.song_id)
            r = self.client.post('/api/process', json={'url': link})
            self.assertEqual(r.json['url'], URL)
            self.assertEqual(r.json['id'], self.song_id)
        self.assertEqual(self.client.get('/api/status/' + self.song_id).json['stage'], 'done')

    def test_bad_requests(self):
        for value in [None, [], {}, {'url': 42}, {'url': 'https://example.org/watch?v=' + VIDEO},
                      {'url': URL + 'x'}, {'url': 'https://youtu.be/short'}]:
            self.assertEqual(self.client.post('/api/process', json=value).status_code, 400)
        self.assertEqual(self.client.get('/song/invalid').status_code, 302)
        self.assertIsNone(app._load_song('not-a-song')[0])
        self.assertEqual(self.client.get('/static/' + self.path.name).status_code, 404)
        for endpoint in ('translate', 'translate/save', 'wikipedia', 'translate_text', 'anchors'):
            self.assertIn(self.client.post('/api/' + endpoint, json=[]).status_code, [400, 404])

    def test_preview_and_cache_badge(self):
        self.assertIn('שיר לבדיקה', self.client.get('/song/' + VIDEO).text)
        with patch('app._check_lrclib') as check:
            badge = self.client.get('/api/lrc_check', query_string={'title': 'test', 'v': VIDEO})
            self.assertEqual(badge.json['status'], 'synced')
            check.assert_not_called()

    def test_export_and_translation_merge(self):
        def translate(segments, lang, source):
            # A second request finishes while this one is out of process.
            app._save_translation(self.data, self.path, 'es', ['Hola', 'Mundo'])
            return ['Hello', 'World']

        with patch('app.translate_segments', side_effect=translate) as call:
            response = self.client.post('/api/translate', json={'song_id': self.song_id, 'target_lang': 'en'})
            self.assertEqual(response.json['translations'][0], 'Hello')
            doc = self.client.get('/api/export/docx/' + self.song_id + '?lang=en')
            call.assert_called_once()
        self.assertEqual(set(t.read_song(self.path)['translations']), {'es', 'en'})
        with zipfile.ZipFile(io.BytesIO(doc.data)) as z:
            xml = z.read('word/document.xml').decode()
            for part in ('שלום', 'Hello', 'w:rtl'):
                self.assertIn(part, xml)

    def test_new_lyrics_invalidate_stale_translation(self):
        t.write_song(self.path, dict(self.data, segments=[{'text': 'א'}, {'text': 'ב'}]))
        app._save_translation(self.data, self.path, 'es', ['Hola', 'Mundo'])
        r = self.client.post('/api/translate/save', json={
            'song_id': self.song_id, 'target_lang': 'en', 'translations': ['Hello', 'World'],
            'originals': ['שלום', 'עולם']})
        self.assertEqual(r.status_code, 409)
        self.assertNotIn('translations', t.read_song(self.path))

    def test_anchors_and_bad_cache(self):
        t.write_song(self.path, dict(self.data, synced=False))
        for anchors, expected in [([[0, 1], [1, 3]], 200), ([[1, 3], [0, 4]], 400), ([[True, 1]], 400)]:
            r = self.client.post('/api/anchors', json={'song_id': self.song_id, 'anchors': anchors})
            self.assertEqual(r.status_code, expected)
        self.assertEqual(t.read_song(self.path)['anchors'], [[0, 1], [1, 3]])
        self.path.write_text('{')
        self.assertIsNone(t.read_song(self.path))

    def test_credits_retry_does_not_erase_old_metadata(self):
        old = dict(self.data, performer="Artist", credits_version=5)
        t.write_song(self.path, old)
        with patch('transcriber._fetch_credits', return_value={"retry": True}) as lookup:
            first = t.process_url(URL)
            self.assertEqual(t.process_url(URL)['performer'], 'Artist')
            lookup.assert_called_once()
        self.assertEqual(first['credits_version'], 5)
        with patch('transcriber.time.time', return_value=first['credits_retry_at'] + 1), \
                patch('transcriber._fetch_credits', return_value={"composer": "Composer"}):
            refreshed = t.process_url(URL)
        self.assertEqual(refreshed['composer'], 'Composer')
        self.assertNotIn('credits_retry_at', refreshed)

    def test_offline_helper_does_not_block_local_instruments(self):
        with patch.dict(app.LISTENERS['chords'], jobs={}, can=lambda: True), \
                patch('app.helperq.status', return_value={'status': 'queued'}), \
                patch('app.helperq.helper_online', return_value=False), \
                patch('app.helperq.forget') as forget, patch('app.threading.Thread') as thread:
            r = self.client.post('/api/chords/' + VIDEO)
            self.assertEqual(r.json['status'], 'working')
            forget.assert_called_once_with('chords', VIDEO)
            thread.return_value.start.assert_called_once()

    @patch.object(t, 'YOUTUBE_API_KEY', None)
    @patch.object(t, '_search_youtube_ytdlp')
    def test_rephrase_and_cache(self, search):
        search.side_effect = [[], [], [{'id': VIDEO, 'title': 'Example'}]]
        q = 'רביד פלוטניק אל תיגע לי בפרפר'
        result = t.search_songs(q)
        self.assertEqual(result['query'], 'רביד פלוטניק בפרפר')
        self.assertEqual(result['results'][0]['url'], URL)
        self.assertEqual(t.search_songs(q), result)
        self.assertEqual(search.call_count, 3)

    @patch.object(t, 'YOUTUBE_API_KEY', None)
    @patch.object(t, '_search_youtube_ytdlp')
    def test_search_outage_is_not_an_empty_page(self, search):
        search.side_effect = [None, [], []]
        url = '/api/search?q=availability'
        self.assertEqual(self.client.get(url).status_code, 503)
        retry = self.client.get(url)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json['results'], [])
