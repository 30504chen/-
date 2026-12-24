"""
YouTube 字幕抓取 API（MVP+）
- GET /api/transcript?url=<YouTube URL>&lang=<language code>&trans_lang=zh-Hant
  回傳逐字稿，並嘗試附上繁體中文（或指定語言）對照。
- GET /api/topik/analyze?text=...
  回傳文字中的 TOPIK 分級詞彙（以內建詞表比對，MVP 示範用，可擴充）。

字幕抓取備援：
  1) youtube-transcript-api（主要）
  2) yt-dlp 字幕軌（手動/自動/翻譯字幕）
  3) yt-dlp 下載原音訊 + faster-whisper 本機轉錄（不依賴 YouTube 字幕端點）
     可用環境變數調整：ASR_FALLBACK=0 停用、WHISPER_MODEL=base、WHISPER_THREADS=8
"""

from __future__ import annotations

import html
import json
import re
import sys
import os
import threading
import requests
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

BACKEND_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "backend" if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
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


def _load_env_file() -> None:
    # Minimal .env loader (no extra dependency)
    env_path = BACKEND_DIR / ".env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass

_load_env_file()


def _translate_text_deepl(text: str, src: str, tgt: str) -> str:
    api_key = os.environ.get("DEEPL_API_KEY", "").strip()
    if not api_key:
        return ""
    # DeepL target lang codes
    tgt_map = {
        "zh-tw": "ZH-HANT",
        "zh-hant": "ZH-HANT",
        "zh": "ZH",
        "en": "EN",
        "ja": "JA",
        "ko": "KO",
    }
    src_map = {"en": "EN", "ja": "JA", "ko": "KO", "zh": "ZH"}
    deepl_tgt = tgt_map.get((tgt or "").lower(), "ZH-HANT")
    deepl_src = src_map.get((src or "").lower(), "")
    endpoint = os.environ.get("DEEPL_API_URL", "").strip()
    if not endpoint:
        endpoint = "https://api-free.deepl.com/v2/translate" if api_key.endswith(":fx") else "https://api.deepl.com/v2/translate"
    try:
        data = {"text": text[:4500], "target_lang": deepl_tgt}
        if deepl_src:
            data["source_lang"] = deepl_src
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"DeepL-Auth-Key {api_key}"},
            data=data,
            timeout=10,
        )
        if resp.status_code != 200:
            return ""
        j = resp.json()
        trs = j.get("translations") or []
        if trs and isinstance(trs, list):
            return str((trs[0] or {}).get("text") or "").strip()
        return ""
    except Exception:
        return ""


def _translate_text_google_unofficial(text: str, src: str, tgt: str) -> str:
    try:
        resp = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": src, "tl": tgt, "dt": "t", "q": text[:4500]},
            timeout=8,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        parts = data[0] if isinstance(data, list) and data else []
        out = "".join(str(p[0]) for p in parts if isinstance(p, list) and p and p[0])
        return out.strip()
    except Exception:
        return ""


def _translate_text_mymemory(text: str, src: str, tgt: str) -> str:
    try:
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text[:4500], "langpair": f"{src}|{tgt}"},
            timeout=8,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        return str((data.get("responseData") or {}).get("translatedText") or "").strip()
    except Exception:
        return ""


def _translate_text_libretranslate(text: str, src: str, tgt: str) -> str:
    # Public instance; may be rate-limited/unavailable. Best-effort only.
    try:
        resp = requests.post(
            "https://libretranslate.com/translate",
            json={"q": text[:3000], "source": src, "target": "zh" if tgt.lower().startswith("zh") else tgt, "format": "text"},
            timeout=8,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        return str(data.get("translatedText") or "").strip()
    except Exception:
        return ""


def _translate_text_online(text: str, src_lang: str, trans_lang: str) -> str:
    if not text or not text.strip():
        return ""
    src = (src_lang or "en").split("-")[0]
    tgt = "zh-TW" if (trans_lang or "").lower().startswith("zh") else (trans_lang or "zh-TW")
    # 主要：MyMemory；備援：Google 翻譯端點（gtx）
    fns = [_translate_text_mymemory, _translate_text_google_unofficial]
    # 若有設定 DeepL key，優先使用 DeepL（更穩）
    if os.environ.get("DEEPL_API_KEY", "").strip():
        fns = [_translate_text_deepl] + fns
    for fn in fns:
        t = (fn(text, src, tgt) or "").strip()
        if t and (t != text or not tgt.lower().startswith("zh")):
            return t
    return ""


def _online_translate_lines(lines: list[str], src_lang: str, trans_lang: str) -> list[str]:
    # Best-effort online translation fallback with multiple free endpoints.
    if not lines:
        return []
    out: list[str] = []
    # small batches to reduce request count / rate-limit risk
    batch_size = 8
    for i in range(0, len(lines), batch_size):
        batch = lines[i:i+batch_size]
        joined = "\n".join([t.replace("\n", " ").strip() for t in batch])
        translated_joined = _translate_text_online(joined, src_lang, trans_lang)
        parts = translated_joined.split("\n") if translated_joined else []
        if len(parts) == len(batch):
            out.extend([_convert_zh_text(p.strip(), trans_lang) for p in parts])
            continue
        # fallback: line by line
        for line in batch:
            t = _translate_text_online(line, src_lang, trans_lang)
            out.append(_convert_zh_text(t, trans_lang))
    return out


def _fill_missing_translations(items: list[dict[str, Any]], src_lang: str, trans_lang: str) -> None:
    if not items or not trans_lang:
        return
    missing_idx = [i for i, it in enumerate(items) if not str(it.get("translation") or "").strip() and str(it.get("text") or "").strip()]
    if not missing_idx:
        return
    # limit to avoid very long waits
    missing_idx = missing_idx[:200]
    lines = [str(items[i].get("text") or "") for i in missing_idx]
    translated = _online_translate_lines(lines, src_lang, trans_lang)
    for i, tr in zip(missing_idx, translated):
        if tr:
            items[i]["translation"] = tr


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


# =========================
# Fallback: yt-dlp subtitles + local Whisper ASR
# =========================

_YTDLP_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
_AUDIO_CACHE_DIR = CACHE_DIR / "audio"

_WHISPER_MODELS: dict[str, Any] = {}
_WHISPER_LOAD_LOCK = threading.Lock()
_WHISPER_RUN_LOCK = threading.Lock()


def _asr_fallback_enabled() -> bool:
    value = os.environ.get("ASR_FALLBACK", "1").strip().lower()
    return value not in {"0", "false", "no", "off", "disabled"}


def _lang_matches(candidate: str, pref: str) -> bool:
    c = str(candidate or "").strip().lower().replace("_", "-")
    p = str(pref or "").strip().lower().replace("_", "-")
    if not c or not p:
        return False
    return c == p or c.startswith(p + "-")


def _strip_caption_markup(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    text = html.unescape(text).replace("\u200b", "")
    return re.sub(r"\s+", " ", text).strip()


def _ts_to_seconds(ts: str) -> float:
    parts = str(ts or "").strip().replace(",", ".").split(":")
    try:
        nums = [float(p) for p in parts]
    except Exception:
        return 0.0
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] if nums else 0.0


def _parse_caption_payload(payload: str, ext: str = "") -> list[dict[str, Any]]:
    """Parse YouTube json3/vtt/srt caption content into normalized items."""
    text = str(payload or "").lstrip("\ufeff")
    if not text.strip():
        return []
    ext = (ext or "").lower()
    # yt-dlp 的 json3 是結構化事件，優先解析
    if ext == "json3" or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
            items: list[dict[str, Any]] = []
            for ev in (data.get("events") or []):
                if not isinstance(ev, dict):
                    continue
                segs = ev.get("segs") or []
                line = "".join(str(s.get("utf8", "") or "") for s in segs if isinstance(s, dict))
                line = _strip_caption_markup(line.replace("\n", " "))
                if not line:
                    continue
                try:
                    start = float(ev.get("tStartMs") or 0) / 1000.0
                    dur = float(ev.get("dDurationMs") or 0) / 1000.0
                except Exception:
                    start, dur = 0.0, 0.0
                items.append({"start": start, "duration": max(0.0, dur), "text": line})
            if items:
                return items
        except Exception:
            pass

    # VTT / SRT 簡易解析
    items = []
    for block in re.split(r"\r?\n\s*\r?\n", text):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        for i, ln in enumerate(lines):
            m = re.search(
                r"((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})",
                ln,
            )
            if not m:
                continue
            start = _ts_to_seconds(m.group(1))
            end = _ts_to_seconds(m.group(2))
            body = _strip_caption_markup(" ".join(lines[i + 1:]))
            if body:
                items.append({"start": start, "duration": max(0.0, end - start), "text": body})
            break
    return items


def _ytdlp_pick_caption_group(captions: Any, lang_prefs: list[str]) -> tuple[str, Any]:
    if not isinstance(captions, dict):
        return "", []
    for pref in lang_prefs:
        for key, entries in captions.items():
            if _lang_matches(key, pref) and entries:
                return str(key), entries
    return "", []


def _ytdlp_fetch_caption_items(entries: Any) -> list[dict[str, Any]]:
    if not isinstance(entries, list):
        return []
    ext_rank = {"json3": 0, "srv3": 1, "vtt": 2, "srt": 3}
    ordered = sorted(
        [e for e in entries if isinstance(e, dict) and e.get("url")],
        key=lambda e: ext_rank.get(str(e.get("ext") or "").lower(), 9),
    )
    for entry in ordered:
        ext = str(entry.get("ext") or "").lower()
        try:
            resp = requests.get(str(entry["url"]), headers=_YTDLP_BROWSER_HEADERS, timeout=20)
            if resp.status_code in {401, 403, 429}:
                break
            if resp.status_code != 200:
                continue
            ctype = str(resp.headers.get("content-type") or "").lower()
            body = resp.text
            if "html" in ctype or body.lstrip().lower().startswith("<html"):
                continue
            items = _parse_caption_payload(body, ext)
            if items:
                return items
        except Exception:
            continue
    return []


def _ytdlp_find_caption_items(info: dict[str, Any], lang_prefs: list[str]) -> tuple[str, list[dict[str, Any]]]:
    # 手動字幕優先，其次自動字幕（含 YouTube 提供的翻譯軌）
    for field in ("subtitles", "automatic_captions"):
        key, entries = _ytdlp_pick_caption_group(info.get(field) or {}, lang_prefs)
        if not entries:
            continue
        items = _ytdlp_fetch_caption_items(entries)
        if items:
            return key, items
    return "", []


def _ytdlp_extract_info(video_id: str) -> dict[str, Any]:
    import yt_dlp  # type: ignore

    opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    return info if isinstance(info, dict) else {}


def _fetch_ytdlp_subtitles(info: dict[str, Any], lang: str, lang_prefs: list[str], trans_lang: str) -> dict[str, Any] | None:
    _source_key, items = _ytdlp_find_caption_items(info, lang_prefs)
    if not items:
        return None
    trans_items: list[dict[str, Any]] = []
    if trans_lang and trans_lang.lower() != lang.lower():
        _tkey, t_items = _ytdlp_find_caption_items(info, build_lang_prefs(trans_lang))
        if t_items:
            for it in t_items:
                it["text"] = _convert_zh_text(str(it.get("text") or ""), trans_lang)
            trans_items = t_items
    _align_translations(items, trans_items)
    return {
        "items": items,
        "source": "yt-dlp-captions",
        "lang": lang,
        "trans_lang": trans_lang,
        "has_translation": any(bool(i.get("translation")) for i in items),
    }


def _pick_asr_audio_format(info: dict[str, Any], lang: str) -> dict[str, Any] | None:
    formats = info.get("formats") or []
    audio: list[dict[str, Any]] = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        if f.get("vcodec") != "none":
            continue
        acodec = str(f.get("acodec") or "")
        if not acodec or acodec == "none":
            continue
        if not f.get("format_id") or not f.get("url"):
            continue
        audio.append(f)
    if not audio:
        return None

    def base_code(value: Any) -> str:
        return str(value or "").strip().lower().replace("_", "-").split("-")[0]

    target = base_code(lang)
    video_lang = base_code(info.get("language"))

    # 優先：與使用者要求語言相同的音軌；其次：影片原文音軌（避免抓到 YouTube 自動配音）
    pool = [f for f in audio if target and base_code(f.get("language")) == target]
    if not pool:
        original = [f for f in audio if video_lang and base_code(f.get("language")) == video_lang]
        if original:
            pool = original
        else:
            max_pref = max(float(f.get("language_preference") or 0) for f in audio)
            pool = [f for f in audio if float(f.get("language_preference") or 0) == max_pref]

    def rank(f: dict[str, Any]) -> tuple[Any, ...]:
        ext = str(f.get("ext") or "").lower()
        abr = float(f.get("abr") or 999.0)
        size = float(f.get("filesize") or f.get("filesize_approx") or 1e18)
        pref = -float(f.get("language_preference") or 0)
        within = 0 if 32 <= abr <= 96 else 1
        ext_rank = 0 if ext == "m4a" else (1 if ext == "webm" else 2)
        return (within, ext_rank, pref, abr, size)

    pool.sort(key=rank)
    return pool[0]


def _download_ytdlp_audio(video_id: str, fmt: dict[str, Any]) -> Path:
    import yt_dlp  # type: ignore

    _AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fid = re.sub(r"[^A-Za-z0-9._-]", "_", str(fmt.get("format_id") or "audio"))
    stem = f"{video_id}_{fid}"
    for p in sorted(_AUDIO_CACHE_DIR.glob(f"{stem}.*")):
        if p.is_file() and p.stat().st_size > 0:
            return p

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": str(fmt.get("format_id")),
        "outtmpl": str(_AUDIO_CACHE_DIR / f"{stem}.%(ext)s"),
        "socket_timeout": 30,
        "retries": 2,
        "fragment_retries": 2,
        "n_threads": 4,
        "overwrites": False,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        dl_info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        path = Path(ydl.prepare_filename(dl_info))
    if path.exists() and path.stat().st_size > 0:
        return path
    for p in sorted(_AUDIO_CACHE_DIR.glob(f"{stem}.*")):
        if p.is_file() and p.stat().st_size > 0:
            return p
    raise RuntimeError("音訊下載完成但找不到檔案")


def _decode_audio_16k(path: Path) -> Any:
    import av  # type: ignore
    import numpy as np  # type: ignore

    sr = 16000
    container = av.open(str(path))
    chunks: list[Any] = []
    try:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
        for frame in container.decode(stream):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        try:
            for rf in resampler.resample(None):
                chunks.append(rf.to_ndarray().reshape(-1))
        except Exception:
            pass
    finally:
        container.close()
    if not chunks:
        raise RuntimeError("音訊解碼結果為空")
    return np.concatenate(chunks).astype(np.float32, copy=False)


def _get_whisper_model(model_name: str) -> Any:
    model = _WHISPER_MODELS.get(model_name)
    if model is not None:
        return model
    with _WHISPER_LOAD_LOCK:
        model = _WHISPER_MODELS.get(model_name)
        if model is not None:
            return model
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except Exception as exc:
            raise RuntimeError("faster-whisper 未安裝，請執行 pip install -r backend/requirements.txt") from exc
        device = os.environ.get("WHISPER_DEVICE", "cpu").strip() or "cpu"
        compute_type = os.environ.get("WHISPER_COMPUTE_TYPE", "int8").strip() or "int8"
        threads_env = os.environ.get("WHISPER_THREADS", "").strip()
        cpu_threads = int(threads_env) if threads_env.isdigit() and int(threads_env) > 0 else min(8, os.cpu_count() or 4)
        kwargs: dict[str, Any] = {"device": device, "compute_type": compute_type, "cpu_threads": cpu_threads}
        download_root = os.environ.get("WHISPER_DOWNLOAD_ROOT", "").strip()
        if download_root:
            kwargs["download_root"] = download_root
        model = WhisperModel(model_name, **kwargs)
        _WHISPER_MODELS[model_name] = model
        return model


def _transcribe_with_whisper(audio_path: Path, lang: str) -> tuple[list[dict[str, Any]], str]:
    model_name = os.environ.get("WHISPER_MODEL", "base").strip() or "base"
    model = _get_whisper_model(model_name)
    audio = _decode_audio_16k(audio_path)

    hint = str(lang or "").strip().lower().replace("_", "-").split("-")[0]
    supported = {
        "en", "zh", "ko", "ja", "es", "fr", "de", "it", "pt", "ru", "ar",
        "hi", "vi", "th", "tr", "id", "nl", "pl", "uk", "sv", "da", "fi", "no",
    }
    if hint not in supported:
        hint = ""
    beam_env = os.environ.get("WHISPER_BEAM_SIZE", "1").strip()
    try:
        beam_size = max(1, int(beam_env))
    except Exception:
        beam_size = 1

    kwargs: dict[str, Any] = {"vad_filter": True, "beam_size": beam_size}
    if hint:
        kwargs["language"] = hint

    with _WHISPER_RUN_LOCK:
        try:
            segments, info = model.transcribe(audio, **kwargs)
        except ValueError as exc:
            if hint and "language" in str(exc).lower():
                kwargs.pop("language", None)
                segments, info = model.transcribe(audio, **kwargs)
            else:
                raise
        items: list[dict[str, Any]] = []
        for seg in segments:
            text = re.sub(r"\s+", " ", str(getattr(seg, "text", "") or "")).strip()
            if not text:
                continue
            try:
                start = float(seg.start)
                end = float(seg.end)
            except Exception:
                start, end = 0.0, 0.0
            items.append({"start": round(start, 3), "duration": round(max(0.2, end - start), 3), "text": text})
        detected = str(getattr(info, "language", "") or hint or lang or "")
    if not items:
        raise RuntimeError("Whisper 沒有產生任何文字")
    return items, detected


def _transcribe_video_audio(video_id: str, info: dict[str, Any], lang: str) -> tuple[list[dict[str, Any]], str]:
    fmt = _pick_asr_audio_format(info, lang)
    if not fmt:
        raise RuntimeError("找不到可下載的音訊格式")
    audio_path = _download_ytdlp_audio(video_id, fmt)
    print(f"[fallback] ASR video={video_id} format={fmt.get('format_id')} ext={fmt.get('ext')} lang={lang}", flush=True)
    try:
        return _transcribe_with_whisper(audio_path, lang)
    finally:
        if os.environ.get("ASR_KEEP_AUDIO", "0").strip() != "1":
            try:
                audio_path.unlink(missing_ok=True)
            except Exception:
                pass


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
                # 翻譯改由前端「補中文翻譯」手動觸發，避免抓取逐字稿時被外部 API 卡住
                # if trans_lang and not any(bool(i.get("translation")) for i in items):
                #     _fill_missing_translations(items, lang, trans_lang)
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
                # 翻譯改由前端「補中文翻譯」手動觸發，避免抓取逐字稿時被外部 API 卡住
                # if trans_lang and not any(bool(i.get("translation")) for i in items):
                #     _fill_missing_translations(items, lang, trans_lang)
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
                # 翻譯改由前端「補中文翻譯」手動觸發，避免抓取逐字稿時被外部 API 卡住
                # if trans_lang and trans_lang.lower() != lang.lower():
                #     _fill_missing_translations(items, lang, trans_lang)
                return {
                    "items": items,
                    "source": "youtube-transcript-api",
                    "trans_lang": trans_lang,
                    "has_translation": any(bool(i.get("translation")) for i in items),
                }
    except Exception as exc:
        last_err = exc

    # ---- Fallback 1: yt-dlp 字幕；Fallback 2: 下載原音訊 + 本機 Whisper 轉錄 ----
    fallback_notes: list[str] = []
    info: dict[str, Any] | None = None
    try:
        info = _ytdlp_extract_info(video_id)
    except ImportError:
        fallback_notes.append("yt-dlp 未安裝")
    except Exception as exc:
        fallback_notes.append(f"yt-dlp 解析影片失敗（{type(exc).__name__}）")

    if info:
        try:
            sub_bundle = _fetch_ytdlp_subtitles(info, lang, lang_prefs, trans_lang)
        except Exception as exc:
            sub_bundle = None
            fallback_notes.append(f"yt-dlp 字幕解析失敗（{type(exc).__name__}）")
        if sub_bundle is not None:
            return sub_bundle
        fallback_notes.append("yt-dlp 字幕端點無法取得（可能同受 IP 限制）")

        if _asr_fallback_enabled():
            try:
                items, detected = _transcribe_video_audio(video_id, info, lang)
                if items:
                    for it in items:
                        it["translation"] = ""
                    return {
                        "items": items,
                        "source": "local-whisper-asr",
                        "lang": lang,
                        "trans_lang": trans_lang,
                        "has_translation": False,
                        "detected_lang": detected,
                    }
            except ImportError as exc:
                fallback_notes.append(f"本機轉錄套件未安裝（{type(exc).__name__}: {exc}）")
            except Exception as exc:
                fallback_notes.append(f"本機語音轉錄失敗（{type(exc).__name__}: {str(exc)[:160]}）")
        else:
            fallback_notes.append("本機語音轉錄已停用（ASR_FALLBACK=0）")

    detail = "；".join(fallback_notes) if fallback_notes else "沒有可用備援"
    if last_err is not None:
        name = type(last_err).__name__
        if name == "VideoUnavailable":
            raise RuntimeError("影片不存在、為私人影片或無法存取（VideoUnavailable）") from last_err
        if name in {"IpBlocked", "RequestBlocked", "TooManyRequests", "CouldNotRetrieveTranscript"}:
            raise RuntimeError(f"YouTube 字幕端點暫時限制此 IP（{name}），且備援無法完成：{detail}") from last_err
        if name in {"TranscriptsDisabled", "NoTranscriptFound", "NoTranscriptAvailable"}:
            raise RuntimeError(f"此影片沒有可用字幕（{name}），且備援無法完成：{detail}") from last_err
        raise RuntimeError(f"抓取字幕失敗（{name}），且備援無法完成：{detail}") from last_err
    raise RuntimeError(f"找不到可用字幕，且備援無法完成：{detail}")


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

@app.post("/api/translate")
def translate_texts(payload: dict[str, Any]) -> dict[str, Any]:
    texts = payload.get("texts") or []
    src = str(payload.get("src") or payload.get("lang") or "en")
    tgt = str(payload.get("tgt") or payload.get("trans_lang") or "zh-Hant")
    if not isinstance(texts, list):
        raise HTTPException(status_code=400, detail="texts must be a list")
    lines = [str(t or "") for t in texts][:300]
    translated = _online_translate_lines(lines, src, tgt)
    return {"count": len(translated), "translations": translated, "trans_lang": tgt}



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
