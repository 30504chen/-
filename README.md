# 逐字稿學習台（YouTube Transcript Studio）

把 YouTube 影片變成可點讀、可查詞、可匯出的外語學習逐字稿：帶時間碼瀏覽、卡拉 OK 單字高光、繁體中文對照、TOPIK／CEFR／JLPT 分級字卡與 TTS 發音、收錄重點句並匯出 `.md`。

[![⬇ 下載 Windows 完整安裝包](https://img.shields.io/badge/%E2%87%93_%E4%B8%8B%E8%BC%89_Windows_%E5%AE%8C%E6%95%B4%E5%AE%89%E8%A3%9D%E5%8C%85-1f7a67?style=for-the-badge&logo=windows&logoColor=white)](https://github.com/30504chen/-/releases/latest/download/YT-Transcript-Learning-Windows.zip)

或直接點擊：[⬇ 下載完整安裝包（YT-Transcript-Learning-Windows.zip）](https://github.com/30504chen/-/releases/latest/download/YT-Transcript-Learning-Windows.zip)

> 安裝包內含 `YT-Transcript-Learning.exe`（已打包前端頁面、字詞典與本機 Whisper 備援）、使用說明。解壓縮後雙擊 exe 即可啟動，不需另外安裝 Python 套件。首次使用本機語音備援時會從 HuggingFace 下載 Whisper `base` 模型，請耐心等候。

---

## 兩種使用方式

### A. 下載安裝包（推薦）
1. 點上方綠色按鈕下載 `YT-Transcript-Learning-Windows.zip`。
2. 解壓縮，雙擊 `YT-Transcript-Learning.exe`。
3. 在瀏覽器貼上 YouTube 連結、選擇字幕語言 →「抓取字幕」。
4. 若需要中文對照，再按「補中文翻譯」（刻意不自動翻譯，避免外部服務拖慢原文取得）。

### B. 從原始碼一鍵啟動（開發／修改用）
1. 安裝 Python 3.11 以上。
2. 雙擊 `一鍵啟動（推薦）.bat`：會自動建立 `backend\.venv`、安裝 `backend/requirements.txt`、啟動後端 `http://127.0.0.1:8000` 與前端 `http://127.0.0.1:5500`，並開啟瀏覽器。
3. 結束時執行 `停止.bat` 或關閉兩個CMD視窗。

## 字幕抓取三層備援

| 順序 | 來源 | 說明 |
| --- | --- | --- |
| 0 | 本機 JSON 快取 | `backend/cache/{video_id}_{lang}__{trans_lang}.json`，重看同一部影片秒開 |
| 1 | `youtube-transcript-api` | 優先使用 YouTube 字幕端點；被 IP 封鎖（429／`IpBlocked`）時繼續往下 |
| 2 | `yt-dlp` 字幕 | 解析 json3／srv3／vtt／srt／ttml 等字幕軌 |
| 3 | `yt-dlp` 原音訊 ＋ `faster-whisper` | 本機語音辨識（`source: local-whisper-asr`，無中文對照）；偏好原始語言音軌避免自動配音 |

本機預設啟用 ASR 備援；部署到 Render 時 `render.yaml` 設 `ASR_FALLBACK=0` 以避免雲端請求逾時。

## 主要 API

| 端點 | 用途 |
| --- | --- |
| `GET /api/health` | 健康檢查 |
| `GET /api/transcript?url=&lang=&trans_lang=zh-Hant` | 取得逐字稿（含 `source`、`cached`、`has_translation`、`items[]`） |
| `POST /api/translate` | 手動補中文翻譯（`src`、`tgt`、`texts`，上限 300 行） |
| `GET /api/word_detail` | TOPIK 單字詳情 |
| `GET /api/topik/analyze` | TOPIK 分級詞分析 |

## 選填環境變數

- `ASR_FALLBACK`：預設 `1`，設 `0` 關閉本機 Whisper 備援。
- `WHISPER_MODEL`（預設 `base`）、`WHISPER_BEAM_SIZE`（`1`）、`WHISPER_DEVICE`（`cpu`）、`WHISPER_COMPUTE_TYPE`（`int8`）、`WHISPER_THREADS`、`WHISPER_DOWNLOAD_ROOT`、`ASR_KEEP_AUDIO`（`0`）。
- `DEEPL_API_KEY`／`DEEPL_API_URL`：有設定時優先使用 DeepL，否則依序 MyMemory → Google gtx，並以 OpenCC 轉繁體。可複製 `backend/.env.example` 參考。

## 本機資料與隱私

無帳號、無資料庫、無分析追蹤。逐字稿快取放 `backend/cache/`，觀看紀錄（最多 12 筆）與顯示模式存在瀏覽器 `localStorage`（`yt_transcript_history_v1`、`yt_transcript_display_mode_v1`）；學習清單僅存在當次頁面狀態。使用「補中文翻譯」時，句子會由後端送至外部翻譯服務，其餘轉錄與查詞均在本機完成。
