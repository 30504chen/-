"""
YouTube 字幕抓取 API（MVP+）
- GET /api/transcript?url=<YouTube URL>&lang=<language code>&trans_lang=zh-Hant
  回傳逐字稿，並嘗試附上繁體中文（或指定語言）對照。
- GET /api/topik/analyze?text=...
  回傳文字中的 TOPIK 分級詞彙（以內建詞表比對，MVP 示範用，可擴充）。

備援擴充說明（未在 MVP 中實作）：
  若影片無字幕，可擴充為：
  1) 使用 yt-dlp 下載音訊（例如 m4a/webm）
  2) 使用 faster-whisper / openai-whisper 將音訊轉寫為逐字稿（可帶 word timestamps）
  3) 將轉寫結果轉成相同的 {start, duration, text, translation?, words?} 格式回傳
"""

from __future__ import annotations

import json
import re
import requests
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

app = FastAPI(title="YouTube Transcript Service", version="0.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

CACHE_DIR = Path(__file__).parent / "cache"
CACHE_DIR.mkdir(exist_ok=True)

TOPIK_VOCAB_PATH = Path(__file__).parent / "topik_vocab.json"
_TOPIK_VOCAB: dict[str, int] = {}


def load_topik_vocab() -> dict[str, Any]:
    global _TOPIK_VOCAB
    if _TOPIK_VOCAB:
        return _TOPIK_VOCAB
    if TOPIK_VOCAB_PATH.exists():
        try:
            data = json.loads(TOPIK_VOCAB_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # support {word: level} or {word: {level, zh}}
                out: dict[str, Any] = {}
                for k, v in data.items():
                    if isinstance(v, dict):
                        out[str(k)] = {
                            "level": int(v.get("level", 0) or 0),
                            "zh": str(v.get("zh", "") or ""),
                            "pos": str(v.get("pos", "") or ""),
                            "example_ko": str(v.get("example_ko", "") or ""),
                            "example_zh": str(v.get("example_zh", "") or ""),
                        }
                    else:
                        out[str(k)] = {"level": int(v), "zh": "", "pos": "", "example_ko": "", "example_zh": ""}
                _TOPIK_VOCAB = out
        except Exception:
            _TOPIK_VOCAB = {}
    return _TOPIK_VOCAB


def extract_video_id(url: str) -> str:
    """從各種 YouTube URL 格式萃取 video_id。"""
    url = (url or "").strip()
    if not url:
        raise ValueError("請提供 YouTube 網址")
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise ValueError("網址格式無效") from exc
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host in {"youtu.be", "www.youtu.be"}:
        vid = path.lstrip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return vid
    if host.endswith("youtube.com"):
        if path == "/watch":
            vid = parse_qs(parsed.query).get("v", [""])[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                return vid
        m = re.match(r"^/(shorts|embed|live|v)/([A-Za-z0-9_-]{11})", path)
        if m:
            return m.group(2)
    vid = parse_qs(parsed.query).get("v", [""])[0]
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return vid
    raise ValueError("無法從網址解析 YouTube 影片 ID，請確認連結是否正確")


def build_lang_prefs(lang: str) -> list[str]:
    lang = (lang or "en").strip() or "en"
    prefs: list[str] = [lang]
    lower = lang.lower().replace("_", "-")
    aliases: dict[str, list[str]] = {
        "zh-hant": ["zh-Hant", "zh-TW", "zh-Hant-TW", "zh"],
        "zh-tw": ["zh-Hant", "zh-TW", "zh-Hant-TW", "zh"],
        "zh-hans": ["zh-Hans", "zh-CN", "zh"],
        "zh-cn": ["zh-Hans", "zh-CN", "zh"],
        "zh": ["zh-Hant", "zh-Hans", "zh-TW", "zh-CN", "zh"],
        "en": ["en", "en-US", "en-GB"],
        "ko": ["ko", "ko-KR"],
        "ja": ["ja", "ja-JP"],
    }
    for key, vals in aliases.items():
        if lower == key:
            for v in vals:
                if v not in prefs:
                    prefs.append(v)
            break
    return prefs


def _normalize_items(raw_items: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for it in raw_items:
        if isinstance(it, dict):
            text = it.get("text", "")
            start = it.get("start", 0.0)
            duration = it.get("duration", 0.0)
        else:
            text = getattr(it, "text", "")
            start = getattr(it, "start", 0.0)
            duration = getattr(it, "duration", 0.0)
        text = str(text or "").replace("\n", " ").strip()
        if not text:
            continue
        try:
            start_f = float(start)
            duration_f = float(duration)
        except Exception:
            start_f, duration_f = 0.0, 0.0
        items.append({"start": start_f, "duration": duration_f, "text": text})
    return items


def _select_transcript_from_list(transcript_list: Any, lang_prefs: list[str]) -> Any:
    # manual first
    for lang in lang_prefs:
        try:
            return transcript_list.find_manually_created_transcript([lang])
        except Exception:
            pass
    # generated
    for lang in lang_prefs:
        try:
            return transcript_list.find_generated_transcript([lang])
        except Exception:
            pass
    # any translatable / first
    try:
        for t in transcript_list:
            return t
    except Exception:
        pass
    raise RuntimeError("此影片沒有可用字幕軌")


def _translate_items(transcript_obj: Any, trans_lang: str) -> list[dict[str, Any]]:
    """Try YouTube translate() with multiple language code candidates."""
    if not transcript_obj or not trans_lang:
        return []
    candidates: list[str] = []
    for code in build_lang_prefs(trans_lang):
        if code not in candidates:
            candidates.append(code)
    # also try plain 'zh' as fallback for Traditional Chinese requests
    low = trans_lang.lower()
    if low in ("zh-hant", "zh-tw") and "zh" not in candidates:
        candidates.append("zh")
    for code in candidates:
        try:
            translated = transcript_obj.translate(code).fetch()
            raw = translated.to_raw_data() if hasattr(translated, "to_raw_data") else list(translated)
            items = _normalize_items(raw)
            if items:
                return items
        except Exception:
            continue
    return []


def _fetch_direct_translation_track(transcript_list: Any, trans_lang: str) -> list[dict[str, Any]]:
    """Find an existing transcript track in the target language (no translate() call)."""
    prefs = build_lang_prefs(trans_lang)
    # manual then generated
    for finder_name in ("find_manually_created_transcript", "find_generated_transcript"):
        finder = getattr(transcript_list, finder_name, None)
        if not finder:
            continue
        for code in prefs:
            try:
                t = finder([code])
                fetched = t.fetch()
                raw = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else list(fetched)
                items = _normalize_items(raw)
                if items:
                    return items
            except Exception:
                continue
    # last resort: scan tracks by language_code
    try:
        for t in transcript_list:
            code = str(getattr(t, "language_code", "") or "")
            low = code.lower()
            if low in [p.lower() for p in prefs] or (trans_lang.lower().startswith("zh") and low.startswith("zh")):
                try:
                    fetched = t.fetch()
                    raw = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else list(fetched)
                    items = _normalize_items(raw)
                    if items:
                        return items
                except Exception:
                    continue
    except Exception:
        pass
    return []


def _align_translations(items: list[dict[str, Any]], trans_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not trans_items:
        for it in items:
            it["translation"] = ""
        return items

    # build lookup by rounded start
    trans_by_start = {}
    for t in trans_items:
        key = round(float(t.get("start", 0.0)), 1)
        trans_by_start.setdefault(key, t.get("text", ""))

    trans_starts = [float(t.get("start", 0.0)) for t in trans_items]
    for it in items:
        s = float(it.get("start", 0.0))
        key = round(s, 1)
        tr = trans_by_start.get(key)
        if tr is None and trans_starts:
            # nearest start
            nearest = min(trans_starts, key=lambda x: abs(x - s))
            if abs(nearest - s) <= 1.5:
                tr = trans_by_start.get(round(nearest, 1), "")
        it["translation"] = tr or ""
    return items


def _convert_zh_text(text: str, trans_lang: str) -> str:
    """Convert Chinese text to requested variant (e.g. zh-Hant)."""
    if not text:
        return text
    target = (trans_lang or "").lower()
    if target not in ("zh-hant", "zh-tw", "zh-hant-tw"):
        return text
    try:
        from opencc import OpenCC  # type: ignore
        cc = OpenCC('s2twp')  # Simplified -> Traditional (Taiwan) with phrases
        return cc.convert(text)
    except Exception:
        try:
            from opencc import OpenCC  # type: ignore
            cc = OpenCC('s2t')
            return cc.convert(text)
        except Exception:
            return text


def _get_translations(transcript_list: Any, transcript_obj: Any, trans_lang: str) -> list[dict[str, Any]]:
    """Best-effort translation: prefer direct track in target language, then translate()."""
    if not trans_lang:
        return []
    # 1) direct track (e.g. video already has Chinese subtitles)
    direct = _fetch_direct_translation_track(transcript_list, trans_lang)
    if direct:
        for it in direct:
            it["text"] = _convert_zh_text(it.get("text", ""), trans_lang)
        return direct
    # 2) YouTube translate() fallback
    items = _translate_items(transcript_obj, trans_lang)
    for it in items:
        it["text"] = _convert_zh_text(it.get("text", ""), trans_lang)
    return items


def fetch_transcript_bundle(video_id: str, lang: str, trans_lang: str) -> dict[str, Any]:
    """抓取原文字幕 + 嘗試翻譯字幕（對照）。"""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
    except Exception as exc:
        raise RuntimeError("找不到 youtube-transcript-api 套件。請先執行 pip install -r requirements.txt") from exc

    lang_prefs = build_lang_prefs(lang)
    last_err: Exception | None = None

    # v1.x instance API
    try:
        api = YouTubeTranscriptApi()
        if hasattr(api, "list"):
            tlist = api.list(video_id)
            transcript_obj = _select_transcript_from_list(tlist, lang_prefs)
            fetched = transcript_obj.fetch()
            raw = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else list(fetched)
            items = _normalize_items(raw)
            if items:
                trans_items: list[dict[str, Any]] = []
                if trans_lang and trans_lang.lower() != lang.lower():
                    trans_items = _get_translations(tlist, transcript_obj, trans_lang)
                _align_translations(items, trans_items)
                return {
                    "items": items,
                    "source": "youtube-transcript-api",
                    "trans_lang": trans_lang,
                    "has_translation": any(bool(i.get("translation")) for i in items),
                }
    except Exception as exc:
        last_err = exc

    # v0.6.x class API
    try:
        if hasattr(YouTubeTranscriptApi, "list_transcripts"):
            tlist = YouTubeTranscriptApi.list_transcripts(video_id)
            transcript_obj = _select_transcript_from_list(tlist, lang_prefs)
            raw = transcript_obj.fetch()
            items = _normalize_items(raw)
            if items:
                trans_items = []
                if trans_lang and trans_lang.lower() != lang.lower():
                    trans_items = _get_translations(tlist, transcript_obj, trans_lang)
                _align_translations(items, trans_items)
                return {
                    "items": items,
                    "source": "youtube-transcript-api",
                    "trans_lang": trans_lang,
                    "has_translation": any(bool(i.get("translation")) for i in items),
                }
    except Exception as exc:
        last_err = exc

    # fallback direct get_transcript (no translation object)
    try:
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            raw = YouTubeTranscriptApi.get_transcript(video_id, languages=lang_prefs)
            items = _normalize_items(raw)
            if items:
                for it in items:
                    it["translation"] = ""
                return {
                    "items": items,
                    "source": "youtube-transcript-api",
                    "trans_lang": trans_lang,
                    "has_translation": False,
                }
    except Exception as exc:
        last_err = exc

    if last_err is not None:
        name = type(last_err).__name__
        msg = str(last_err)
        if name in {"TranscriptsDisabled"}:
            raise RuntimeError("此影片已關閉字幕（TranscriptsDisabled）") from last_err
        if name in {"NoTranscriptFound", "NoTranscriptAvailable"}:
            raise RuntimeError(f"找不到指定語言的字幕（{lang}）。可嘗試其他語言。") from last_err
        if name in {"VideoUnavailable"}:
            raise RuntimeError("影片不存在、為私人影片或無法存取（VideoUnavailable）") from last_err
        if name in {"TooManyRequests"}:
            raise RuntimeError("YouTube 要求過於頻繁（TooManyRequests），請稍後再試。") from last_err
        if name in {"CouldNotRetrieveTranscript", "IpBlocked"}:
            raise RuntimeError(f"無法取得字幕：{name}: {msg}") from last_err
        raise RuntimeError(f"抓取字幕失敗：{name}: {msg}") from last_err
    raise RuntimeError("找不到可用字幕，且無詳細錯誤資訊。")


def cache_path(video_id: str, lang: str, trans_lang: str) -> Path:
    safe_lang = re.sub(r"[^A-Za-z0-9._-]", "_", lang)
    safe_trans = re.sub(r"[^A-Za-z0-9._-]", "_", trans_lang or "none")
    return CACHE_DIR / f"{video_id}_{safe_lang}__{safe_trans}.json"


def read_cache(video_id: str, lang: str, trans_lang: str) -> dict[str, Any] | None:
    p = cache_path(video_id, lang, trans_lang)
    if not p.exists():
        # backward compat: old cache name only when no translation was requested
        if not trans_lang:
            old = CACHE_DIR / f"{video_id}_{re.sub(r'[^A-Za-z0-9._-]', '_', lang)}.json"
            if old.exists():
                p = old
            else:
                return None
        else:
            return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    # If translation was requested but cached payload has no translation field, refetch.
    if trans_lang:
        if str(data.get("trans_lang", "")) != trans_lang:
            return None
        # allow empty translation? keep cache but it's still usable; don't force refetch
    return data


def write_cache(video_id: str, lang: str, trans_lang: str, payload: dict[str, Any]) -> None:
    p = cache_path(video_id, lang, trans_lang)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


WORD_DETAIL_CACHE = CACHE_DIR / "word_detail_cache.json"


def _load_word_detail_cache() -> dict[str, Any]:
    if WORD_DETAIL_CACHE.exists():
        try:
            data = json.loads(WORD_DETAIL_CACHE.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
    return {}


def _save_word_detail_cache(cache: dict[str, Any]) -> None:
    try:
        WORD_DETAIL_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception:
        pass


def _guess_pos(word: str) -> str:
    particles = {"에서","에게","도","하고","와","과","의","은","는","이","가","을","를","으로","까지","부터","처럼","만"}
    if word in particles: return "助詞"
    if word in {"그리고","그래서","그러나","그런데","하지만","그러면","왜냐하면","때문에","만약","따라서","반면에","그러므로"}: return "連接詞"
    if word in {"왜","어떻게","매우","아주","조금","정말","너무","자주","가끔","항상","보통","다시","먼저","바로","거의","특히","이미","아직","벌써","점점","계속","갑자기","드디어","마침내","실제로","결국"}: return "副詞"
    if word in {"네","아니요"}: return "感嘆詞"
    if word in {"나","너","우리","저","그","이","무엇","누구","어디","여기","저기","것"}: return "代名詞"
    if word.endswith(("하다","되다","오다","가다","지다")): return "動詞"
    if word.endswith("다") and len(word) > 1: return "動詞/形容詞"
    return "名詞"


_TOPIK_SUFFIXES = [
    "겠습니다", "했습니다", "였습니다", "습니다", "입니다", "합니다", "습니까",
    "겠어요", "했어요", "였어요", "었어요", "았어요", "겠어", "했어", "였어", "었어", "았어",
    "이에요", "해요", "해서", "하면", "하는", "하고", "해도", "해야", "하지",
    "아요", "어요", "여요", "에서", "에게", "으로", "까지", "부터", "처럼",
    "은", "는", "이", "가", "을", "를", "도", "의", "에", "만", "와", "과", "로", "해",
    "다", "요", "고", "면", "서", "지", "게", "네", "죠",
]


def _topik_candidates(token: str) -> list[str]:
    t = re.sub(r"[^\uac00-\ud7a3]", "", token or "")
    if not t:
        return []
    out: list[str] = []

    def add(c: str) -> None:
        if c and c not in out:
            out.append(c)

    add(t)
    for suf in _TOPIK_SUFFIXES:
        if not t.endswith(suf):
            continue
        stem = t[: -len(suf)]
        if not stem:
            continue
        verb_ending = bool(re.match(r"^(겠|했|였|었|았|습|입|합|해|하|아요|어요|여요|다|요|고|면|서|지|게|는|은)", suf))
        if verb_ending:
            add(stem + "다")
            if suf.startswith(("해", "하", "합")) or stem.endswith("하"):
                add(stem + "하다")
        add(stem)
        if stem.endswith("하"):
            add(stem + "다")
        if stem.endswith("해"):
            add(stem[:-1] + "하다")
        if len(stem) > 1 and (stem.endswith("아") or stem.endswith("어")):
            add(stem[:-1] + "다")
    return out


def _resolve_vocab_word(word: str, vocab: dict[str, Any] | None = None) -> str | None:
    vocab = vocab if vocab is not None else load_topik_vocab()
    for c in _topik_candidates(word):
        if c in vocab:
            return c
    return None


def _translate_word_online(word: str) -> str:
    """字典查不到時，用免費翻譯服務補中文釋義（失敗則回空字串）。"""
    try:
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": word[:80], "langpair": "ko|zh-TW"},
            timeout=5,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        text = str((data.get("responseData") or {}).get("translatedText") or "").strip()
        text = re.sub(r"\s+", " ", text).strip(" .。,，!！?？")
        if text and text != word:
            return text
    except Exception:
        pass
    return ""


def lookup_word_detail(word: str) -> dict[str, Any]:
    w = (word or "").strip()
    if not w:
        return {"word": "", "found": False}
    vocab = load_topik_vocab()
    resolved = _resolve_vocab_word(w, vocab) or w
    if resolved in vocab:
        v = vocab[resolved]
        if isinstance(v, dict):
            return {
                "word": resolved,
                "found": True,
                "level": int(v.get("level", 0) or 0),
                "zh": str(v.get("zh", "") or ""),
                "pos": str(v.get("pos", "") or _guess_pos(resolved)),
                "example_ko": str(v.get("example_ko", "") or ""),
                "example_zh": str(v.get("example_zh", "") or ""),
                "source": "local-dict",
            }
        return {"word": resolved, "found": True, "level": int(v), "zh": "", "pos": _guess_pos(resolved), "example_ko": "", "example_zh": "", "source": "local-dict"}

    cache = _load_word_detail_cache()
    cached = cache.get(w)
    if isinstance(cached, dict) and (cached.get("zh") or cached.get("example_ko")):
        item = dict(cached)
        item["source"] = item.get("source") or "cache"
        item["found"] = True
        item["note"] = ""
        return item

    # 字典沒有：改用線上翻譯補中文意思；即使失敗也會回傳可顯示的基本卡片資料
    translated = _translate_word_online(w)
    detail = {
        "word": w,
        "found": bool(translated),
        "level": 0,
        "zh": translated,
        "pos": _guess_pos(w),
        "example_ko": "",
        "example_zh": "",
        "source": "online-translate" if translated else "fallback",
        "note": "",
    }
    cache[w] = detail
    _save_word_detail_cache(cache)
    return detail


def analyze_topik_text(text: str) -> list[dict[str, Any]]:
    """Simple TOPIK word matching (MVP)."""
    vocab = load_topik_vocab()
    if not vocab or not text:
        return []
    tokens = re.findall(r"[\uac00-\ud7a3]+", text)
    seen = set()
    found: list[dict[str, Any]] = []
    for tok in tokens:
        matched = _resolve_vocab_word(tok, vocab)
        if matched and matched not in seen:
            seen.add(matched)
            detail = lookup_word_detail(matched)
            found.append({
                "word": matched,
                "level": int(detail.get("level", 0) or 0),
                "zh": detail.get("zh", ""),
                "pos": detail.get("pos", ""),
                "example_ko": detail.get("example_ko", ""),
                "example_zh": detail.get("example_zh", ""),
                "label": f"TOPIK {int(detail.get('level', 0) or 0)}",
            })
    found.sort(key=lambda x: (int(x["level"]), x["word"]))
    return found


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/transcript")
def get_transcript(
    url: str = Query(..., description="YouTube 影片網址或影片 ID"),
    lang: str = Query("en", description="字幕語言，例如 en, ko, zh-Hant"),
    trans_lang: str = Query("zh-Hant", description="對照翻譯語言，預設 zh-Hant；設為空字串可關閉"),
    nocache: bool = Query(False, description="設為 true 可略過快取重新抓取"),
) -> dict[str, Any]:
    try:
        video_id = extract_video_id(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    trans_lang = (trans_lang or "").strip()
    if not nocache:
        cached = read_cache(video_id, lang, trans_lang)
        if cached is not None:
            cached["cached"] = True
            return cached

    try:
        bundle = fetch_transcript_bundle(video_id, lang, trans_lang)
    except RuntimeError as exc:
        msg = str(exc)
        status = 404 if "找不到" in msg or "沒有可用字幕" in msg or "關閉字幕" in msg else 502
        raise HTTPException(status_code=status, detail=msg) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"伺服器處理字幕時發生未預期錯誤：{type(exc).__name__}: {exc}") from exc

    items = bundle["items"]
    payload: dict[str, Any] = {
        "video_id": video_id,
        "lang": lang,
        "trans_lang": trans_lang,
        "source": bundle.get("source", "youtube-transcript-api"),
        "cached": False,
        "count": len(items),
        "has_translation": bool(bundle.get("has_translation")),
        "items": items,
    }
    try:
        write_cache(video_id, lang, trans_lang, payload)
    except Exception:
        pass
    return payload


@app.get("/api/topik/analyze")
def topik_analyze(text: str = Query("", description="要分析的文字")) -> dict[str, Any]:
    words = analyze_topik_text(text)
    return {"count": len(words), "words": words}


@app.get("/api/word_detail")
def word_detail(word: str = Query("", description="要查詢的韓文單字")) -> dict[str, Any]:
    return lookup_word_detail(word)


# =========================
# Static frontend (for Render / single-link deploy)
# =========================
FRONTEND_DIR = (Path(sys._MEIPASS) / "frontend") if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS") else (BACKEND_DIR.parent / "frontend")
INDEX_FILE = FRONTEND_DIR / "index.html"

if FRONTEND_DIR.exists():
    @app.get("/", include_in_schema=False)
    def serve_index():
        return FileResponse(str(INDEX_FILE))

    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")


if __name__ == "__main__":
    import os
    import threading
    import webbrowser
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))

    def _open():
        webbrowser.open(f"http://{host}:{port}/")

    if os.environ.get("NO_BROWSER") != "1":
        threading.Timer(1.2, _open).start()

    uvicorn.run(app, host=host, port=port)
