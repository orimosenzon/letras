# Letras — Project Knowledge

## Idea
A web app that turns any YouTube song into a synced lyrics experience:
1. User searches for a song (YouTube search)
2. App fetches synced lyrics (YouTube captions or LRClib)
3. Browser plays the YouTube video and highlights the current line/word in real time
4. User can translate lyrics to any language on demand

## Tech Stack
- Python + Flask (backend)
- YouTube Data API v3 for search when `YOUTUBE_API_KEY` is set (key lives in GCP project
  `letras-lyrics-2026` under orimosenzon@gmail.com, restricted to that API; default quota
  10,000 units/day ≈ 99 searches), yt-dlp as automatic fallback (quota, network, empty page)
- yt-dlp (YouTube search fallback + captions download)
- LRClib API (synced lyrics fallback)
- MusicBrainz API (song credits: lyricist, composer, arranger, performer)
- MyMemory API (free translation, no key required)
- YouTube IFrame API + JavaScript (synchronized frontend player)
- Deployed on Railway

## Key Design Decisions
- No audio download or Whisper — uses YouTube captions or LRClib for sync
- Lyrics + credits cached as JSON in `static/` (keyed by URL hash)
- sync offset (לכוונון עיתוי) saved per-song in `localStorage` (key: `letras_offset_<videoId>`)
- Language auto-detected from lyrics text (Unicode script ranges)
- Credits labels localized per language (he/en/ar/ru/fr/es/it/de/pt/ja/ko/zh)
- `credits_version: 2` — songs cached before the MusicBrainz search fix get re-fetched automatically
- Lyric lines and translations render with `dir="auto"` — Hebrew/Arabic right-aligned, Latin left,
  each translation in its own direction; the active-line accent uses `border-inline-start`
- Keyboard on the player: Space, arrows (line), `f` fullscreen (page, not just video), `m` mute,
  Esc leaves Zen. Translate + Share float bottom-left in Zen
- **Hebrew lyrics gap baseline (13/9/2026, `tools/measure_gap.py`, 40 songs via production):**
  82% synced, 2% plain, 15% none. LRClib delivered every hit; Genius and lyrics.ovh delivered 0.
  Of the 6 misses, 2 were our own title parsing (fixed same day), 1 a cover with a different
  artist, 3 true coverage gaps (new pop / one Poliker song). Decision: no new lyrics source yet

- **Lyrics from the video description (28/11/2026, `ytmeta.py`):** order is now LRClib synced →
  description lyrics aligned to caption timing (`description_synced`) → hand-made subtitles →
  description plain → auto captions → plain databases. Description comes from the Data API
  (search already returns it for free), else the watch page, else yt-dlp. An LRClib hit is
  dropped when the description has headed lyrics that are a different text, or when nothing
  matches the artist and the duration is off by >10s (same-name songs by someone else).
  40-song Hebrew sample after the change: 90% synced (was 82%)
- UI (28/11/2026): one header shared by search/results, real browser history
  (`/?q=`, `/song/<id>`, `route()` + `pushNav`), video starts before lyrics arrive,
  click a line to seek, auto-scroll pauses while the reader scrolls, recently played in
  localStorage, icons in `assets/` (served at `/assets/`, apart from the `static/` cache)

## File Structure
```
letras/
  app.py              # Flask server
  transcriber.py      # search + LRClib + MusicBrainz + translation; the lyrics pipeline
  ytmeta.py           # video description/captions: fetch, extract lyrics, align to caption timing
  assets/             # favicon + footer avatar, served at /assets/
  templates/
    index.html        # Player UI (search → results → player screens)
  static/             # Transcript/lyrics/translation cache (JSON per song)
  tools/measure_gap.py  # 40-song Hebrew sample through a server's full pipeline → synced/plain/none
  requirements.txt
  memory/
    project-knowledge.md
```

## API Routes
- POST /api/process        — accepts { url, title }, returns full song data
- POST /api/job_id         — returns job ID for polling
- GET  /api/status/<id>    — returns processing stage + elapsed time
- GET  /api/search?q=...   — YouTube search filtered to songs with LRClib lyrics
- POST /api/translate      — accepts { song_id, target_lang }, returns translated segments (cached)
- GET  /api/debug/credits  — debug endpoint for MusicBrainz credit fetch

## Song Data Format (cached JSON)
```json
{
  "id": "...", "title": "...", "url": "...", "source": "lrclib|youtube_captions|cached",
  "segments": [{ "text": "...", "start": 0.0, "end": 3.5, "words": [...] }],
  "lyricist": "...", "composer": "...", "arranger": "...", "performer": "...",
  "lang": "he|en|es|...",
  "credits_version": 2,
  "translations": { "en": ["line1", "line2", ...], "he": [...] }
}
```

## Status
- [x] Project scaffolded and deployed on Railway
- [x] YouTube search + LRClib lyrics (with YouTube captions fallback)
- [x] Word-level sync highlighting
- [x] YouTube IFrame video player with sync offset controls
- [x] Sync offset saved/restored per song (localStorage)
- [x] Song credits: lyricist, composer, arranger, performer (MusicBrainz)
- [x] Localized credit labels (12 languages)
- [x] Line-by-line translation via MyMemory API (free, cached per language in JSON)
- [x] Renamed from "karaoke" to "Letras"

## פרודקשן מול מקומי (28/11/2026)
- ברוילוויי יוטיוב לא מחזיר כתוביות בשום לקוח של yt-dlp (נבדק ב-`/api/debug/meta?v=<id>&clients=default,android_vr,...`), ואין שם `YOUTUBE_API_KEY`. התיאור מגיע רק מ-`_meta_from_next` (youtubei/v1/next).
- לכן מילים מהתיאור מגיעות בפרודקשן בלי תזמון. הפתרון: תזמון משוער בדפדפן (`applyEstimate` ב-index.html, לפי מספר מילים בשורה) ולחיצה על שורה מקבעת אותה לזמן הנוכחי (`anchorLine`, נשמר ב-localStorage וב-`/api/anchors`).
- דיוק שנמדד מול תזמון אמיתי בשלושה שירים: בלי לחיצות סטייה חציונית 5–13 שניות, עם ארבע לחיצות 1–2 שניות.
- לבדיקה מקומית של מצב פרודקשן: להריץ עם `transcriber.ytmeta.fetch_youtube_info = lambda u: None`.

## תוצאות חיפוש בגלילה (29/11/2026)
- `/api/search?q=&offset=` מחזיר `{results, next, capped}`. העמוד הראשון מה-Data API כשיש מפתח, עמודי ההמשך תמיד מ-yt-dlp (`ytsearchN` עם `playlist_items`), כדי שגלילה לא תשרוף מכסה (100 יחידות לעמוד API).
- עמוד עמוק עובר על כל העמודים שלפניו ולכן מאט (כ-5 שניות בעומק 120). התקרה `SEARCH_LIMIT = 120`, ואז `capped`.
- בדפדפן: `maybeLoadMore` / `loadMoreResults`, סינון כפילויות לפי url, `#results-end` מציג סוף רשימה, תקרה או כשל עם "Try again".

## טאבים לטינוויסל (1/12/2026)
- כפתור Tabs בנגן (מקש T, נשמר ב-localStorage `letras_tabs`). מתחת לכל שורת מילים מופיעה שורת אצבועים (שש נקודות, `+` לאוקטבה שנייה, חצי נקודה לחצי חור), והתו שמתנגן נדלק. בלי מילים מתוזמנות הטאבים מופיעים כבלוק משפטים בראש המילים.
- `whistle.py`: אודיו (yt-dlp + ffmpeg) → גובה הקול כל 10ms במודל RMVPE (ONNX, 360MB, יורד פעם אחת ל-`~/.cache/letras`, `LETRAS_MODELS` משנה מיקום) → תווים: כיוונון, זיהוי סולם מהליווי וממקומות שהזמר שוהה בהם, ויטרבי על חצאי טונים עם קנס לתו מחוץ לסולם, חיתוך להברות לפי צניחות בביטחון של המודל, סינון תווים שהמודל לא בטוח בהם → `fit_whistle` בוחר טרנספוזיציה לחליל רה.
- השרת מחזיר תווים `[start, dur, midi]` ו-`fit.shift`; האצבועים מחושבים בדפדפן (`FINGERINGS` ב-index.html), ולכן שינוי סולם (−/+ ליד "Key") מיידי ונשמר לכל שיר (`letras_tabshift_<id>`). תו מחוץ לשתי האוקטבות מוזז אוקטבה ושמו נצבע כתום.
- `/api/tabs/<video_id>`: GET מחזיר ready / working / missing / error, POST מתחיל חילוץ ברקע (שיר אחד בכל פעם). התוצאה נשמרת ב-`tabs/<id>.json`, **תיקייה שנכנסת לגיט**: פריסה שלא יכולה לחלץ בעצמה מגישה את מה שחולץ מקומית.
- מקומית: כ-30 שניות לשיר על 4 ליבות, התהליך מגיע ל-800MB זיכרון. בפרודקשן אין onnxruntime ואין ffmpeg (לא נוספו ל-requirements ול-Dockerfile), ולכן שם מוצגים רק טאבים שכבר ב-`tabs/`.
- הדיוק נבדק בעין מול Let It Be (רוב התווים נכונים, פה ושם תו שכן או קישוט מיותר). אין עדיין מדידה מול תווים אמיתיים.
- לא נעשה: חיפוש טאבים מוכנים ברשת (למשל ABC מ-thesession.org), ומקצב (אורך התו לא מוצג).
- **צליל החליל (1/12/2026):** כפתור ליד Key מחליף בין Song, Whistle only ו-Song + whistle. סינתיסייזר WebAudio ב-index.html (`buildWhistle`, `whistleFollow`): סינוס עם שני אוברטונים חלשים, רעש נשיפה דרך מסנן, ויברטו שגדל בתו ארוך. הוא עוקב אחרי שעון הסרטון, ולכן "חליל בלבד" הוא פשוט השתקת הסרטון. לבד נשמע חליל רה כפי שהטאבים מצוירים; יחד עם השיר נשמע החליל שבסולם השיר. הגוון לא נבדק באוזן אנושית לפני המסירה.

## אקורדים לגיטרה (3/12/2026)
- כפתור Chords בנגן (מקש C, נשמר ב-localStorage `letras_chords`). מעל כל שורת מילים מופיעה שורת אקורדים, מרווחת לפי התזמון ורחבה כמו הטקסט, כך שאקורד נוחת בערך מעל המילה שבה הוא מתחלף. האקורד שמתנגן נדלק. אקורדים בין שורות (פתיחה, מעברים) מקבלים שורה משלהם עם ♪. בלי מילים מתוזמנות מוצג דף אקורדים של כל השיר בראש המילים.
- מתחת לסרטון: פס דיאגרמות אצבוע (SVG, `SHAPES` ו-`shapeSvg` ב-index.html) של אקורדי השיר, הנפוץ ראשון; האקורד הנוכחי מודגש והבא מסומן.
- קאפו: −/+ ליד "No capo". האקורדים נשארים בסולם ההקלטה והצורות משתנות. ברירת המחדל היא ההצעה של `fit_capo` (הסריג שמשאיר הכי הרבה אקורדים פתוחים), נשמר לכל שיר (`letras_capo_<id>`), כוכבית כשסוטים מההצעה.
- `chords.py`, **numpy ו-ffmpeg בלבד, בלי מודל, כ-5 שניות לשיר**: ספקטרום בחלון ארוך מקופל לחצאי טונים (אחרי מדידת הכיוונון מול A=440) → מעקב פעמה (onsets, אוטוקורלציה, תכנות דינמי) → פרופיל 12 מחלקות צליל לכל חצי פעמה, לליווי ולבס → ויטרבי על מז'ור, מינור, 7 ו-m7 עם תבניות שכוללות אוברטונים, ומעבר שני שמושך לאקורדים של הסולם → אקורד קצר מ-0.3 שניות נבלע בקודמו.
- `/api/chords/<video_id>` זהה במבנה ל-`/api/tabs`. שניהם יושבים על `LISTENERS` ב-app.py. התוצאות ב-`chords/<id>.json`, **תיקייה שנכנסת לגיט**.
- בניגוד לטאבים, **החילוץ אמור לרוץ גם ברוילוויי**: נוספו ffmpeg ל-Dockerfile ו-numpy ל-requirements. **נבדק אחרי הפריסה (3/12/2026): יוטיוב חוסם את השרת שם ("Sign in to confirm you’re not a bot"), ולכן בפרודקשן מוצגים רק שירים שחולצו מקומית ונכנסו ל-`chords/`.** `LETRAS_CHORDS=0` מכבה חילוץ בשרת. הפתרון: העוזר, בסעיף הבא.
- נבדק מול אקורדים ידועים: Let It Be (C G Am F / C G F C, כולל F Em Dm C) ו-Knockin' on Heaven's Door (G D Am / G D C) יוצאים נכון, עם אקורד תועה פה ושם. "עטור מצחך" עשיר הרמונית ולא אומת מול מקור. הסולם שהמודול מזהה (`key`) לא מוצג בממשק כי בשיר מינורי הוא טעה (לה מינור במקום רה מינור). הטמפו לפעמים כפול מהאמיתי, וזה לא מזיק.

## העוזר: המחשב ששומע את ההקלטה (4/12/2026, מחליף את הגרסה של 3/12)
- **למה:** השרת ברוילוויי לא מקבל מיוטיוב אודיו וגם לא כתוביות, ואין בו מודלים. מחשב ביתי כן מקבל. כל מה שדורש את ההקלטה עצמה עובר לעוזר: אקורדים, טאבים, תזמון למילים שהגיעו בלי תזמון, ותמלול לפי שמיעה כשאין מילים בשום מאגר.
- **למה לא דחיפה לגיט על כל שיר (הגרסה של 3/12):** כל דחיפה פרסה מחדש את רוילוויי. בזמן ההחלפה האתר החזיר 502 במשך כדקה (נמדד: שתי שגיאות במדגם של 85 שירים), מטמון המילים נמחק והתור התרוקן. עכשיו התוצאה עולה ישירות לשרת בלי פריסה.
- **`helperq.py` (שרת):** תור בזיכרון, `(kind, id)` עם `urgent` (מישהו מחכה עכשיו) או רקע (שיר שנפתח ומכינים לו אקורדים וטאבים מראש). `ask`, `take` (long poll עד 25 שניות, ולכן בקשה מגיעה לעוזר תוך שנייה), `finish`, `status`. זוכר כישלון של העוזר 6 שעות, ומחשב זמן טיפוסי לכל סוג בשביל פס ההתקדמות. העוזר נחשב מחובר אם שאל ב-75 השניות האחרונות.
- **אימות בלי סוד בשרת:** העוזר חותם ב-Ed25519. המפתח הפרטי ב-`~/.config/letras/helper_key` (לא בגיט), הציבורי ב-`helper_key.pub` בריפו. אין צורך במשתנה סביבה ברוילוויי. נדרש `cryptography` (ב-requirements).
- **נקודות קצה:** `GET /api/helper/jobs?ts=&wait=` (חתום, מחזיר עבודה אחת ו-`boot`), `PUT /api/helper/result/<kind>/<id>` (חתום: תוצאה או `{"error": ...}`), `GET /api/helper/have` (מה יש בשרת), `GET /api/helper/state` (מצב התור והעוזר, ציבורי), `GET /api/lyrics_line/<id>` (האם משפרים עכשיו את המילים).
- **`tools/helper.py` (מחשב של אורי):** לולאה ארוכת חיים. קרון כל דקה (`tools/helper_cron.sh`) רק מוודא שהיא חיה (flock). כל עבודה רצה בתת-תהליך (`--job`), כדי שהזיכרון של המודלים ישתחרר. האודיו יורד פעם אחת לשיר ונשמר שעתיים ב-`~/.local/share/letras-helper/audio/`. עבודות רקע רצות ב-nice.
- **העוזר רץ מעותק נפרד של הריפו:** `~/.local/share/letras-helper/repo` (לא מתיקיית הפיתוח, שיכולה להיות באמצע עבודה). הוא מושך קוד חדש מ-origin כל רבע שעה ומפעיל את עצמו מחדש. אקורדים וטאבים מקומטים שם ונדחפים **פעם ביום, בין 3 ל-5 בבוקר** (או כשתוצאה מחכה יותר מ-26 שעות), כי דחיפה פורסת מחדש. אחרי שהשרת עולה מחדש (ה-`boot` משתנה) העוזר מעלה לו את מה שחסר.
- **מילים (`lyrics_ear.py`, רק בעוזר):** קודם מריץ את כל הצנרת מהמחשב הביתי, ששם יש כתוביות (`process_url(hold_auto=True)`: כתוביות אוטומטיות לא נלקחות כטקסט, רק נותנות תזמון לטקסט שאדם כתב). אם עדיין אין תזמון: Whisper (faster-whisper על ה-GTX 1060) נותן זמן לכל מילה, ו-`align_to_captions` מלביש אותו על המילים הכתובות (`timing: "ear"`). אם אין מילים בכלל: תמלול (`source: "ear"`), מסומן בממשק כתמלול אוטומטי עם טעויות.
- **מודלים:** עברית `ivrit-ai/whisper-large-v3-turbo-ct2`, שאר השפות `large-v3-turbo`. המודל האיטי (`ivrit-ai/whisper-large-v3-ct2`) נשאר רק למקרה שאין הפרדת שירה. בלי VAD: הוא מסנן שירה כ"לא דיבור". פרטים בסעיף "סבב שני" למטה.
- **תוצאות המילים של העוזר** נשמרות ב-`~/.local/share/letras-helper/lyrics/` ולא בגיט (טקסט של שירים בריפו ציבורי). אחרי פריסה השרת שואל שוב והעוזר עונה מיד ממה ששמר.
- **בממשק:** כרטיס התקדמות אחיד (`workCard` ב-index.html): אנימציה, כותרת, שורת הסבר, פס שמתמלא לפי הזמן הטיפוסי, וזמן משוער. משמש את טעינת המילים (לפי שלבי הצנרת), אקורדים, טאבים ושיפור המילים. כשהעוזר כבוי הכרטיס אומר זאת במפורש במקום להציג המתנה.
- **בדיקה מקומית של כל הזרימה:** שרת "כמו פרודקשן" (`LETRAS_CHORDS=0 LETRAS_TABS=0`, `YOUTUBE_API_KEY=` ריק, `transcriber.ytmeta.fetch_youtube_info = lambda u: None`, `CACHE_DIR` נפרד) ומולו `LETRAS_SITE=http://localhost:PORT LETRAS_HELPER_HOME=/tmp/... python3 tools/helper.py --no-git [--once]`.
- **השרת מנסה קודם בעצמו:** החסימה של יוטיוב לא קבועה. מיד אחרי פריסה ב-4/12 השרת כן קיבל אודיו וכתוביות לסרטון אחד (`/api/debug/meta` הראה `audio_bytes: 4096`), ודקה אחר כך נחסם בסרטון אחר. לכן אקורדים מנוסים קודם בשרת (יש לו ffmpeg ו-numpy), וכשנחסם העבודה עוברת לעוזר והשרת לא מנסה שוב 6 שעות (`_blocked_until`).
- **נמדד באתר החי (4/12):** אקורדים וטאבים לשיר חדש כ-20 שניות יחד; תזמון למילים שהעוזר כבר מכיר 2 שניות; תמלול לפי שמיעה לשיר עברי של 3 דקות כ-3 דקות. איכות התמלול בעברית משתנה בין הרצות (שיר עם ליווי כבד יוצא חלקי), ולכן הוא מסומן בממשק כתמלול אוטומטי.
- **משאבים במחשב של אורי:** תמלול בעברית תופס כ-4.9GB מתוך 6GB בכרטיס המסך למשך 2–3 דקות. אם הכרטיס תפוס, העוזר עובר למעבד עם המודל המהיר. כל אחד שפותח שיר באתר מפעיל חישוב במחשב הזה; התור מוגבל (80 ממתינים, 400 ברקע) ושיר אחד בכל פעם.
- **מגבלות:** עובד רק כשהמחשב של אורי דולק. התור בזיכרון, אז פריסה מרוקנת אותו (דף פתוח מבקש שוב לבד). `/api/debug/meta?v=<id>&clients=...` מדווח עכשיו גם אם השרת מצליח לקבל אודיו (`audio_bytes`), לבדיקה אם יום אחד יוטיוב יפסיק לחסום.

## חיפוש שמחזיר אפס (4/12/2026)
- יוטיוב עצמו מחזיר אפס תוצאות לשמות שירים מסוימים ("עכשיו מעונן", כנראה מתפרש כשאלת מזג אוויר), גם ב-yt-dlp וגם ב-youtubei. `search_songs` מנסה שוב עם " שיר" (או " song") ומחזיר `query`, והדפדפן ממשיך לדפדף עם השאילתה המורחבת.
- הדפדפן מנסה שוב לבד (`fetchJson`, `fetchSong`) כשהשרת עונה 502–504 או כשהחיבור נופל.

## סבב שני: מקורות מילים, הפרדת שירה, התאמה ואקורדים (4/12/2026)
- **Genius בלי מפתח (`_try_genius`):** החיפוש הציבורי של האתר (`genius.com/api/search/song`) ואז קריאת דף השיר (`_GeniusPage`). `lyricsgenius` והטוקן יצאו. שיר מתקבל רק אם שמו נמצא בכותרת הסרטון **וגם** שם האמן נמצא בכותרת או בשם הערוץ (`_genius_pick`), כי שם לבד משותף ליותר מדי שירים. מוגבל ל-12 שניות, ואחרי 401/403/429 לא שואלים שעה. מכסה כחצי מהשירים העבריים שחסרים ב-LRClib.
- **הבאג של "המסע לארץ ישראל":** המילים היו בתיאור הסרטון, אבל ההתאמה לכתוביות יצאה 44% מול סף 45%, והן נזרקו. הספים כוילו מחדש לפי מדידה (5 שירים עבריים, כל שיר מול כל שיר): מה שמכונה שומעת מתאים ל-13% לכל היותר ממילות שיר **אחר**, ול-35% לפחות ממילות השיר הנכון. הסף עכשיו 25% מילים ו-35% שורות (`align_to_captions`).
- **התאמה גלובלית (`ytmeta._match_words`):** במקום `difflib` (הגוש הארוך ביותר קודם), תכנון דינמי על כל המילים עם numpy: מילה זהה 1, מילה במרחק אות אחת 0.6 (`_close`), ובונוס לרצף. difflib הצמיד שורה שנשמעה לא טוב לתאומה שלה שני בתים אחר כך, והתזמון קפץ בדקה. באותו שיר: מ-44%/73% ל-63%/100%.
- **הפרדת שירה (`tools/separate.py`, Demucs htdemucs):** רצה בסביבה נפרדת, `~/.local/share/letras-helper/sep-venv` (torch 2.6 cu126, היחיד שעובד על ה-GTX 1060; כ-5GB). 15 עד 35 שניות לשיר, נשמר ליד האודיו כ-`vocals.flac` ו-`band.flac`. בלי הסביבה הכול עובד כמו קודם, מהמיקס המלא. הוראות ההתקנה בראש `tools/helper.py`.
- **מה ההפרדה נותנת (נמדד):** תמלול לפי שמיעה בעברית, אחוז ממילות השיר שנתפסו: מיקס עם המודל האיטי 62%, שירה מופרדת עם המודל המהיר ו-`sung_spans` (הקשבה רק לקטעים שבהם שרים, דרך `clip_timestamps`) 68%, ובשליש מהזמן. לכן העוזר עובד עכשיו עם המודל המהיר על השירה: כדקה לשיר במקום 2 עד 3 דקות. אקורדים מה-`band` (בלי זמר ובלי תופים, הקצב עדיין מהמיקס): 92.8% → 94.3%.
- **כשהשירה המופרדת נשמעת גרוע** (להקה ווקאלית, מקהלה): אם מילים כתובות לא מתיישרות עם מה שנשמע מהשירה, מקשיבים פעם נוספת למיקס המלא לפני שמוותרים.
- **מילים כתובות לא מוחלפות בתמלול** אלא אם הן בבירור של שיר אחר: פחות מ-12% התאמה ובאותו כתב. כל מקרה אחר משאיר את המילים הכתובות, גם בלי תזמון.
- **רמז למודל (`hotwords`)** רק שם השיר, ורק כשהוא קצר ונקי. שם האמן "נשמע" למודל בכל קטע בלי מילים. שורות של קול בלי מילים ("אההה", "ליי ליי") מסוננות (`_wordless`).
- **אקורדים, גרסה 2 (`CHORDS_VERSION`):** כשהקצב שזוהה מהיר מ-115 לדקה בערך (לרוב שיר איטי שנספר כפול) לא מחלקים פעימות לחצאים, ואקורד קצר משלושה רבעי פעימה נבלע בקודמו. אקורדים קצרים משנייה: 33% → 11%, בלי לאבד דיוק.
- **גרסאות תוצאה:** תוצאה ישנה (`version` נמוך) מוגשת כרגיל, ומתבקש לה חישוב חדש ברקע. `/api/helper/have` מדווח רק על תוצאות עדכניות, והעוזר לא מעלה תוצאה ישנה משלו. כדי לרענן הכול אחרי שיפור: להעלות את המספר ב-`chords.py` או ב-`whistle.py`.
- **גרסה גם למילים של העוזר (`helperq.LYRICS_VERSION`, נשמרת בתוצאה כ-`helper_version`):** מטמון המילים בשרת שורד פריסה (נצפה ב-4/12, בניגוד למה שנמדד יום קודם), ותוצאת עוזר נחשבה סופית. עכשיו תוצאה ישנה שנעשתה לפי שמיעה (`source` או `timing` שווים `ear`) מוצגת כרגיל, מתבקשת מחדש, והדף מחליף אותה כשהחדשה מגיעה ("Improving these lyrics…"). כשמשפרים את השמיעה: להעלות את המספר.
- **השרת מחשב אקורדים וטאבים בעצמו רק כשהעוזר כבוי.** כשהוא מחובר, העוזר עושה את זה טוב יותר.
- **כלי המדידה** (לא בגיט, נכתבו ב-scratchpad של הסשן): מדד אקורדים על 12 שירים שהאקורדים שלהם ידועים (אחוז הזמן על אקורד ששייך לשיר, אחוז האקורדים הקצרים משנייה), ומדד תמלול מול מילים מ-LRClib (5 שירים). אם ממשיכים לשפר את אחד מהם, כדאי לבנות אותם מחדש ב-`tools/`.
- **כרטיס מסך שנעלם (5/12/2026):** עדכון אוטומטי של אובונטו החליף את דרייבר NVIDIA (580.178 ← 580.196) בלי אתחול, ומאז CUDA לא זמין עד שמאתחלים את המחשב (`nvidia-smi` אומר "Driver/library version mismatch"). Demucs עבר למעבד (כ-6 דקות לשיר), כל משימה חיכתה עד 400 שניות, והתור נראה תקוע. התיקון: `separate.py` מסרב מיד בלי כרטיס (קוד יציאה 3, `--cpu` כופה), העוזר רושם `no-graphics-card` בתיקיית הבית שלו ושואל שוב רק אחרי 10 דקות, ושיר שההפרדה שלו נכשלה מסומן `no-stems` ולא מנוסה שוב. בלי כרטיס העוזר מקשיב למיקס המלא: אקורדים `chroma` במקום `chroma+stems`, ו-Whisper על המעבד עם המודל המהיר. **תור תקוע: קודם כול `nvidia-smi`.** שורות ה-`log` של תהליך המשימה נכנסות עכשיו ל-helper.log (קודם נבלעו).
- **העוזר מושך קוד חדש רק בין שירים**, לא מיד בעלייה: אם יש משימות בתור הוא עושה אותן קודם על הקוד הישן.
- **מה נשאר:** שירים עם שירה קשה לפענוח (משינה "רכבת לילה", זוהר ארגוב) נתפסים רק ב-35% עד 65%. הטאבים עדיין מהמיקס המלא (לא נבדק אם השירה המופרדת משפרת). חיפוש שלא מחזיר שיר בכלל ("רביד פלוטניק אל תיגע לי בפרפר").
