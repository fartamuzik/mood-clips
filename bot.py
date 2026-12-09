#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot.py — Telegram-бот, который собирает клипы в GitHub Actions.

Пишешь боту:
  • трек (mp3/m4a) с текстом припева в подписи  → получаешь клип
  • видео                                     → добавляется в фоны
  • первая строка подписи «3»                 → три клипа с разными фонами
  • в подписи только таймкод «1:05»          → клип без текста
  • фраза в кавычках «…» + эффект             → фраза красивым шрифтом поверх клипа
  • /bg — сколько фонов, /clearbg — удалить фоны, /help — подсказка
  • автопилот: каждый трек попадает в библиотеку (library.py) и выходит каждый день сам —
    сначала новинки, потом по кругу с новыми фонами. Instagram выходит сам (Zernio),
    для TikTok вечером приходят готовые видео с подписями. Аккаунтов несколько —
    после трека бот спрашивает кнопками, чей он.
  • «отмена» в ответ на трек — убрать из библиотеки; /plan — что выйдет

Запуск (делает workflow):
  python bot.py poll   лёгкие сообщения + проверка, есть ли треки
  python bot.py run    собрать клипы и ответить

Секреты: TG_TOKEN (обязательно), TG_ALLOWED (твой ник в Telegram),
GROQ_API_KEY (необязательно; без него распознаёт локальный Whisper).
"""

import os
import sys
import re
import json
import time
import random
import shutil
import hashlib
import traceback
import urllib.request
import urllib.error
import uuid
import datetime as dt
from collections import OrderedDict
from types import SimpleNamespace
from pathlib import Path

import clip
import insights
import library
import lyrics as lyr
import plan
import pinbg
import publish
import radar
import vk
import storage

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("TG_TOKEN", "").strip()
API = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")
ALLOWED = [x.strip().lstrip("@").lower()
           for x in os.environ.get("TG_ALLOWED", "").split(",") if x.strip()]
BG_PATH = os.path.join(HERE, "backgrounds.json")
SETTINGS_PATH = os.path.join(HERE, "settings.json")
JOBS = os.path.join(HERE, "jobs")
DEFER_SEC = 300            # ждём текст к треку без подписи (и трек к тексту)
PAIR_SEC = 600             # трек и отдельный текст считаем парой в этом окне
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024
TG_UPLOAD_LIMIT = 49 * 1024 * 1024
MAX_VARIANTS = 5

HELP = (
    "Привет! Я сам каждый день выкладываю клипы на твои треки.\n\n"
    "1) Присылай треки (mp3), в подписи — текст припева. Я спрошу кнопками, для какого аккаунта. "
    "Трек попадёт в библиотеку аккаунта (до 8 треков, девятый вытесняет самый старый). "
    "Каждый день выходят 3 клипа с разных треков по очереди, новинки — первыми, фоны каждый раз новые. "
    "Дней без клипов не будет.\n"
    "2) Instagram выходит сам. Для TikTok вечером пришлю видео с готовыми подписями и временем — "
    "поставь их в TikTok Studio через «Запланировать» на завтра и нажми ✅ под подборкой (или напиши «готово»). "
    "Пока не отметишь — напоминаю каждый час, ночью молчу.\n"
    "3) Видео (не трек) — это фон. У каждого аккаунта свои фоны, до 20, идут по кругу. "
    "Подпись к видео — аккаунт (валгари); несколько подряд можно без подписи — бот спросит один раз. /bg — сколько фонов.\n"
    "4) Удобнее всего так: трек, а следом одно сообщение — весь текст песни (можно прямо из Suno, "
    "с [Chorus: …] и т.п.), пустая строка, артист (валгари), пустая строка, где начинаются части: "
    "«куплет 0:13, припев 0:34, куплет 2 1:20». Припев и куплеты я вырежу сам, пометки уберу; "
    "в клипах в основном припев, иногда куплеты. Без времени куплета — только припев.\n"
    "Или пришли только текст — покажу кнопки «Припев», «Куплет 1»… и верну чистую часть.\n\n"
    "• Аккаунт можно указать сразу: первая строка подписи — его название (например: валгари)\n"
    "• Перенести трек к другому аккаунту — ответь на трек названием аккаунта\n"
    "• Убрать трек из библиотеки — ответь на него словом: отмена\n"
    "• Новинку нужно пораньше — добавь в подпись строку: сразу (встанет первой в очередь)\n"
    "• Припев я нахожу сам. Взял не тот — первой строкой подписи таймкод: 1:05 (или 1:05-1:25)\n"
    "• Фраза поверх клипа — в кавычках «», рядом эффект: глитч, мерцание, пульс, печать, плавно\n\n"
    "📌 Фон из Pinterest: пришли ссылку на пин с видео (можно несколько, можно с подписью «валгари») — "
    "бот скачает и добавит в фоны сам.\n\n"
    "📡 Радар: пришли ссылки на чужие профили TikTok/Instagram — бот следит, что у них заходит, "
    "пишет о взлётах и по воскресеньям присылает отчёт. /radar — список и отчёт.\n\n"
    "/plan — что выйдет сегодня и завтра, /library — библиотека треков, /stats — статистика Instagram, "
    "/bg — сколько фонов, /clearbg валгари — удалить фоны аккаунта, /vk — подключить ВКонтакте"
)


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------- Telegram API

class TgError(Exception):
    pass


def _multipart(fields, files):
    boundary = "----bot" + uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        if v is None:
            continue
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (boundary, k, v)).encode("utf-8"))
    for k, path in files.items():
        with open(path, "rb") as f:
            data = f.read()
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                    "Content-Type: application/octet-stream\r\n\r\n"
                    % (boundary, k, os.path.basename(path))).encode("utf-8"))
        out.append(data)
        out.append(b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return boundary, b"".join(out)


def tg(method, params=None, files=None, timeout=60):
    url = "%s/bot%s/%s" % (API, TOKEN, method)
    if files:
        boundary, body = _multipart(params or {}, files)
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
    else:
        body = json.dumps(params or {}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise TgError("HTTP %s" % e.code)
    except Exception as e:
        raise TgError(str(e))
    if not res.get("ok"):
        raise TgError(res.get("description", "ошибка Telegram"))
    return res["result"]


def say(chat_id, text, html=False):
    p = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if html:
        p["parse_mode"] = "HTML"
    try:
        tg("sendMessage", p)
    except TgError as e:
        log("! sendMessage: %s" % e)


def download(file_id, dest):
    info = tg("getFile", {"file_id": file_id})
    url = "%s/file/bot%s/%s" % (API, TOKEN, info["file_path"])
    with urllib.request.urlopen(url, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def confirm(update_id):
    """Telegram больше не пришлёт это и все более ранние обновления."""
    try:
        tg("getUpdates", {"offset": update_id + 1, "limit": 1, "timeout": 0})
    except TgError as e:
        log("! confirm: %s" % e)


# ------------------------------------------------------------- state

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_backgrounds(bgs):
    with open(BG_PATH, "w", encoding="utf-8") as f:
        json.dump(bgs, f, ensure_ascii=False, indent=1)


def bg_store():
    """Фоны по аккаунтам: {проект: [фон, …]}. Старый общий список (до разделения) удаляется."""
    data = load_json(BG_PATH, {})
    if isinstance(data, list):
        data = {"_reset": True} if data else {}
        save_backgrounds(data)
    return data


def bgs_of(project):
    return [b for b in (bg_store().get(project) or []) if isinstance(b, dict)]


def all_bgs():
    return [b for k, v in bg_store().items() if isinstance(v, list) for b in v]


def settings():
    cfg = dict(clip.DEFAULTS)
    cfg["video_bitrate"] = "5M"      # чтобы клип влез в лимит Telegram (50 МБ)
    cfg["whisper_model"] = "large-v3-turbo"
    cfg["max_len"] = 30              # по умолчанию: один припев, не больше 30 с
    cfg["bg_pool"] = 4               # сколько разных фонов чередовать в одном клипе
    cfg.update(load_json(SETTINGS_PATH, {}))
    ps = cfg.get("projects") or {}
    plan.DEFAULT_PROJECT = cfg.get("default_project") or (next(iter(ps)) if ps else "main")
    if os.environ.get("GROQ_API_KEY"):
        cfg["groq_api_key"] = os.environ["GROQ_API_KEY"]
    return cfg


# ------------------------------------------------------------- messages

class Item:
    def __init__(self, u):
        self.uid = u["update_id"]
        cq = u.get("callback_query")
        m = (cq or {}).get("message") or u.get("message") or u.get("edited_message") or {}
        self.msg = m
        self.cb = cq
        self.chat = (m.get("chat") or {}).get("id")
        frm = (cq or {}).get("from") or m.get("from") or {}
        self.user = (frm.get("username") or "").lower()
        self.user_id = str(frm.get("id", ""))
        self.date = m.get("date", 0)
        if cq:
            self.kind, self.file, self.text, self.caption = "pick", None, "", ""
            self.post, self.reply_id = None, None
            return
        self.text = m.get("text") or ""
        self.caption = m.get("caption") or ""
        self.kind, self.file = self._classify(m)
        self.post = None            # (сети, подпись) для команды «пост»
        self.reply_id = (m.get("reply_to_message") or {}).get("message_id")
        if self.kind == "text" and CANCEL_RE.match(self.text):
            self.kind = "cancel"
        elif self.kind == "text" and PLAN_RE.match(self.text):
            self.kind, self.text = "cmd", "/plan"
        own = message_video(m)
        cmd = parse_post(self.caption if own else self.text)
        if cmd is not None:
            reply = m.get("reply_to_message") or {}
            src = own or message_video(reply)
            only, text = cmd
            if own:
                self.kind, self.file = "post", own
                self.post = (only, text)
            elif src or "\n" not in (self.text or "").strip():
                # ответ на клип; без ответа файла нет — бот подскажет, как надо.
                # Многострочный текст без ответа — это текст песни со строкой «пост», его заберёт трек.
                self.kind, self.file = "post", src
                self.post = (only, text or stored_hook(reply.get("caption")))

    @staticmethod
    def _classify(m):
        if not m:
            return "skip", None
        doc = m.get("document")
        if m.get("audio"):
            return "audio", m["audio"]
        if m.get("voice"):
            return "audio", m["voice"]
        if m.get("video"):
            return "video", m["video"]
        if doc:
            name = (doc.get("file_name") or "").lower()
            mime = (doc.get("mime_type") or "").lower()
            if mime.startswith("audio/") or name.endswith(clip.AUDIO_EXT):
                return "audio", doc
            if mime.startswith("video/") or name.endswith(clip.VIDEO_EXT):
                return "video", doc
        if m.get("text", "").startswith("/"):
            return "cmd", None
        if m.get("text"):
            return "text", None
        return "other", None

    def allowed(self):
        return not ALLOWED or self.user in ALLOWED or self.user_id in ALLOWED


POST_RE = re.compile(r"^\s*/?(пост|выложи|опубликуй|post)(?![\w])[\s:,.!—-]*(.*)$", re.I | re.S)
NET_RE = re.compile(r"^(тт|тикток|тик-ток|tiktok|tt|инст|инста|инстаграм|instagram|ig|reels|рилс)(?![\w])[\s:,.!—-]*(.*)$",
                    re.I | re.S)
HOOK_MARK = "📝 "
CANCEL_RE = re.compile(r"^\s*/?(отмена|отменить|отмени|убрать|убери|не надо|не выкладывай|cancel)\s*[.!]*\s*$", re.I)
PLAN_RE = re.compile(r"^\s*(план|расписание)\s*[?.!]*\s*$", re.I)


def message_video(m):
    """Видео из сообщения (обычное или файлом) либо None."""
    if not m:
        return None
    if m.get("video"):
        return m["video"]
    doc = m.get("document")
    if doc:
        name = (doc.get("file_name") or "").lower()
        mime = (doc.get("mime_type") or "").lower()
        if mime.startswith("video/") or name.endswith(clip.VIDEO_EXT):
            return doc
    return None


def parse_post(text):
    """«пост инст моя подпись» → (["instagram"], "моя подпись"); не команда → None."""
    m = POST_RE.match(text or "")
    if not m:
        return None
    rest = m.group(2).strip()
    only = None
    n = NET_RE.match(rest)
    if n:
        word = n.group(1).lower()
        only = ["tiktok"] if word in ("тт", "тикток", "тик-ток", "tiktok", "tt") else ["instagram"]
        rest = n.group(2).strip()
    return only, rest


FLAG_RE = re.compile(r"^\s*/?(пост|выложи|опубликуй|post)(?:\s+(тт|тикток|тик-ток|tiktok|tt|инст|инста|инстаграм|"
                     r"instagram|ig|reels|рилс))?\s*[.!]*\s*$", re.I)


def split_post_flag(text):
    """Ищет в подписи к треку отдельную строку «пост» (или «пост тт» / «пост инст»).
    -> (нужна ли публикация, сети или None, подпись без этой строки)"""
    lines = (text or "").replace("\r", "\n").split("\n")
    for i, l in enumerate(lines):
        m = FLAG_RE.match(l)
        if m:
            only = None
            if m.group(2):
                word = m.group(2).lower()
                only = ["tiktok"] if word in ("тт", "тикток", "тик-ток", "tiktok", "tt") else ["instagram"]
            return True, only, "\n".join(lines[:i] + lines[i + 1:])
    return False, None, text or ""


NOW_RE = re.compile(r"^\s*(сразу|сейчас|срочно|now)\s*[.!]*\s*$", re.I)


def split_now_flag(text):
    """Строка «сразу» в подписи к треку: собрать клипы сейчас, а не по недельному плану."""
    lines = (text or "").replace("\r", "\n").split("\n")
    for i, l in enumerate(lines):
        if NOW_RE.match(l):
            return True, "\n".join(lines[:i] + lines[i + 1:])
    return False, text or ""


def track_title(lyrics, phrase, file):
    for line in (lyrics or "").split("\n"):
        line = re.sub(r"\[[^\]]*\]", "", line)
        line = re.sub(r"^\s*\d{1,2}:\d{2}(\s*[-–]\s*\d{1,2}:\d{2})?\s*", "", line).strip()
        if re.search(r"[A-Za-zА-Яа-яЁё]", line):
            return line[:40]
    if phrase and phrase.get("text"):
        return phrase["text"][:40]
    return os.path.splitext((file or {}).get("file_name") or "трек")[0][:40]


def stored_hook(caption):
    """Подпись, которую бот сам приписал к клипу строкой «📝 …»."""
    for line in (caption or "").split("\n"):
        if line.startswith(HOOK_MARK):
            return line[len(HOOK_MARK):].strip()
    return ""


COUNT_RE = re.compile(r"^\s*[xх×]?\s*([1-9])\s*[xх×]?\s*(клип\w*)?\s*$", re.I)


def parse_count(caption):
    """«3\\nтекст» → (3, «текст»). Число может стоять в первой или второй строке
    (например, после строки со временем «1:05»)."""
    lines = (caption or "").replace("\r", "\n").split("\n")
    seen = 0
    for i, l in enumerate(lines):
        if not l.strip():
            continue
        m = COUNT_RE.match(l)
        if m:
            return min(int(m.group(1)), MAX_VARIANTS), "\n".join(lines[:i] + lines[i + 1:])
        seen += 1
        if seen >= 2:
            break
    return 1, caption or ""


def parse_caption(text):
    """-> (сколько клипов, фраза «…» или None, текст/таймкод)"""
    phrase, rest = clip.split_phrase(text or "")
    count, rest = parse_count(rest)
    return count, phrase, rest


def nearby(items, i, kind, consumed):
    """Ближайшее сообщение нужного типа из того же чата: сначала после, потом до."""
    it = items[i]
    order = list(range(i + 1, len(items))) + list(range(i - 1, -1, -1))
    for j in order:
        o = items[j]
        if o.uid in consumed or o.chat != it.chat or o.kind != kind:
            continue
        if abs(o.date - it.date) <= PAIR_SEC:
            return o
    return None


# ------------------------------------------------------------- speech

_MODEL = None


def load_audio_16k(path):
    """16 кГц моно float32 — ровно то, что ждёт Whisper."""
    import numpy as np
    raw = path + ".f32"
    clip.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
              "-i", path, "-ac", "1", "-ar", "16000", "-f", "f32le", raw])
    if not os.path.exists(raw):
        return None
    try:
        return np.fromfile(raw, dtype="<f4")
    finally:
        os.remove(raw)


def local_whisper(audio_path, cfg, prompt):
    """Распознавание прямо на сервере GitHub (faster-whisper), без ключей."""
    global _MODEL
    try:
        from faster_whisper import WhisperModel
        if _MODEL is None:
            name = cfg.get("whisper_model") or "large-v3-turbo"
            log("  загружаю модель Whisper %s…" % name)
            try:
                _MODEL = WhisperModel(name, device="cpu", compute_type="int8")
            except Exception as e:
                log("  ! %s — беру medium" % e)
                _MODEL = WhisperModel("medium", device="cpu", compute_type="int8")
        # звук раскодируем сами (ffmpeg -> numpy): чтение файла внутри faster-whisper
        # ломается на новых версиях PyAV (TypeError: ... 'metadata_errors')
        audio = load_audio_16k(audio_path)
        if audio is None or len(audio) < 1600:
            raise RuntimeError("ffmpeg не смог прочитать звук для распознавания")

        def run_once(vad):
            segments, _info = _MODEL.transcribe(
                audio, language=cfg.get("language") or None, beam_size=5,
                word_timestamps=True, initial_prompt=prompt or None,
                condition_on_previous_text=False, vad_filter=vad,
                vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200} if vad else None)
            out = []
            for seg in segments:
                for w in (seg.words or []):
                    out.append((w.word, float(w.start), float(w.end)))
            return out

        # фильтр тишины только для выделенного голоса; если он «съел» пение — пробуем без него
        words = run_once(bool(cfg.get("_vad")))
        if cfg.get("_vad") and len(words) < 3:
            log("  мало слов с фильтром тишины — пробую без него")
            words = run_once(False)
        return words
    except Exception as e:
        raise clip.Fail("Whisper: %s: %s" % (type(e).__name__, str(e)[:200]))


def make_stt(cfg):
    base = clip.transcribe if cfg.get("groq_api_key") else local_whisper
    memo = {}

    def stt(audio_path, c, prompt):
        with open(audio_path, "rb") as f:
            key = (hashlib.md5(f.read()).hexdigest(), prompt, bool(c.get("_vad")))
        if key not in memo:
            memo[key] = base(audio_path, c, prompt)
        return memo[key]
    return stt


# ------------------------------------------------------------- vocals

_SEP = None
_SEP_FAILED = False


def separate_vocals(audio_path, out_path):
    """Выделяет голос из музыки (Demucs). Если не получилось — None, и всё работает по миксу."""
    global _SEP, _SEP_FAILED
    if _SEP_FAILED:
        return None
    try:
        import torch
        torch.set_num_threads(max(1, os.cpu_count() or 2))
        from demucs.api import Separator
        from demucs.audio import save_audio
        if _SEP is None:
            log("  загружаю модель выделения голоса…")
            _SEP = Separator(model="htdemucs", device="cpu", progress=False)
        t0 = time.time()
        _, stems = _SEP.separate_audio_file(Path(audio_path))
        save_audio(stems["vocals"], out_path, samplerate=_SEP.samplerate)
        log("  голос выделен за %.0f c" % (time.time() - t0))
        return out_path
    except Exception as e:
        _SEP_FAILED = True
        clip.note("выделение голоса не сработало: %s: %s" % (type(e).__name__, str(e)[:200]))
        return None


# ------------------------------------------------------------- jobs

def gradient_bg(path):
    clip.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
              "-f", "lavfi", "-i",
              "gradients=s=1080x1920:c0=0x1a1033:c1=0x5b2a86:c2=0x0f3d5c:speed=0.015:d=20:r=30",
              "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "20", path])
    if not os.path.exists(path):
        clip.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                  "-f", "lavfi", "-i", "color=c=0x24123d:s=1080x1920:d=20:r=30",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", path])
    return path


def phrase_variants(phrase, count, cfg):
    """Фраза для каждого клипа: эффект из подписи, иначе из настроек; «случайно» — разные."""
    if not phrase:
        return [None] * count
    eff = clip.norm_effect(phrase.get("effect")) or clip.norm_effect(cfg.get("phrase_effect")) or "glitch"
    font = phrase.get("font") or clip.norm_font(cfg.get("phrase_font"))
    if eff == "random":
        pool = list(clip.FX_ALL)
        random.shuffle(pool)
        effs = [pool[k % len(pool)] for k in range(count)]
    else:
        effs = [eff] * count
    return [dict(phrase, effect=e, font=font, seed=k) for k, e in enumerate(effs)]


def do_job(it, lyrics, count, cfg, stt, phrase=None, autopost=None, slot=None):
    """Собирает клипы. slot = {day, index, tracks, clips, project} — место трека в недельном плане.
    Возвращает True, если клипы получились."""
    chat = it.chat
    f = it.file
    made = []
    if phrase:
        hint, rest = clip.split_window_hint(lyrics)
        if not hint and not clip.parse_lyrics(rest):
            say(chat, "Фразу вижу, но не знаю, откуда резать трек. Пришли трек ещё раз и добавь "
                      "в подпись таймкод, например:\n1:05\n«%s»" % phrase["text"])
            return False
    if (f.get("file_size") or 0) > TG_DOWNLOAD_LIMIT:
        say(chat, "Трек больше 20 МБ — Telegram не даёт боту его скачать. Пришли mp3 поменьше.")
        return False
    jdir = os.path.join(JOBS, str(it.uid))
    shutil.rmtree(jdir, ignore_errors=True)
    os.makedirs(jdir)
    try:
        tg("sendChatAction", {"chat_id": chat, "action": "upload_video"})
    except TgError:
        pass
    say(chat, "🎬 Собираю %s…" % ("клип" if count == 1 else "%d клипа" % count
                                  if count < 5 else "%d клипов" % count))
    try:
        name = f.get("file_name") or ("track" + (".ogg" if it.msg.get("voice") else ".mp3"))
        ext = os.path.splitext(name)[1].lower() or ".mp3"
        audio = download(f["file_id"], os.path.join(jdir, "audio" + ext))
        t0 = time.time()
        timing = clip.analyze(audio, lyrics, cfg, stt=stt, separate=separate_vocals)
        log("тайминг за %.0f c: %s" % (time.time() - t0, timing["mode"]))
        where = "%s–%s" % (clip.fmt_time(timing["start"]), clip.fmt_time(timing["end"]))

        # несколько фонов на клип: кадры меняются под бит, чередуя ролики
        bgs = all_bgs()
        random.shuffle(bgs)
        want = max(1, int(cfg.get("bg_pool", 4)))
        pool, failed = [], 0
        for b in bgs:
            if len(pool) >= max(want, count):
                break
            p = os.path.join(jdir, "bg%d%s" % (len(pool), b.get("ext", ".mp4")))
            try:
                pool.append(download(b["file_id"], p))
            except TgError as e:
                failed += 1
                log("! фон не скачался: %s" % e)
        if failed:
            say(chat, "Не смог скачать %d фон(а) — использую остальные." % failed)
        if not pool:
            pool = [gradient_bg(os.path.join(jdir, "grad.mp4"))]
        hook = None
        phrases = phrase_variants(phrase, count, cfg)
        for k in range(count):
            first = pool[k % len(pool)]                  # каждый вариант начинается с другого фона
            rest = [v for v in pool if v != first]
            random.shuffle(rest)
            videos = [first] + rest[:want - 1]
            out = os.path.join(jdir, "clip%d.mp4" % (k + 1))
            res = clip.make_clip(cfg, audio, videos, lyrics, out, timing=timing, phrase=phrases[k])
            hook = res["hook"]
            if os.path.getsize(out) > TG_UPLOAD_LIMIT:
                say(chat, "Клип вышел больше 50 МБ — уменьши max_len или video_bitrate в settings.json.")
                continue
            cap = "Отрывок %s · %s · смена кадров %s" % (where, timing["mode"], res.get("cuts", ""))
            if res.get("phrase_fx"):
                cap += " · фраза: %s" % res["phrase_fx"]
            if count > 1:
                cap = "Клип %d/%d · %s" % (k + 1, count, cap)
            if hook:
                cap += "\n" + HOOK_MARK + hook
            sent = tg("sendVideo", {"chat_id": chat, "caption": cap, "supports_streaming": "true",
                                    "width": cfg["width"], "height": cfg["height"]},
                      files={"video": out}, timeout=300)
            made.append({"n": k + 1, "path": out, "hook": hook, "msg_id": (sent or {}).get("message_id"),
                         "file_id": sent_file_id(sent), "file_size": sent_file_size(sent)})
        if made and (cfg.get("auto_schedule", True) or autopost is not None or slot):
            schedule_clips(chat, it.uid, made, cfg, only=autopost or None, total=count, slot=slot)
        elif hook:
            say(chat, "Подпись для TikTok (нажми, чтобы скопировать):\n<code>%s</code>"
                % esc(plan.caption(hook, cfg, "tiktok")), html=True)
        if not bgs:
            say(chat, "Фонов пока нет, поэтому фон — градиент. Пришли мне несколько видео.")
        weak = timing["mode"].startswith("равномерно") or timing["mode"].startswith("строки по паузам")
        if timing["mode"].startswith("равномерно"):
            say(chat, "⚠️ Не смог найти этот текст в треке, поэтому строки стоят примерно. "
                      "Проверь, что текст совпадает с тем, что поётся, или пришли трек ещё раз "
                      "и первой строкой подписи напиши, где начинается припев, например: 0:45")
        if weak and timing.get("notes"):
            say(chat, "🔧 Подробности (перешли их в чат с Claude, если клип не тот):\n"
                + "\n".join("• " + n for n in timing["notes"])[:3500])
    except clip.Fail as e:
        say(chat, "Не получилось: %s" % e)
        return False
    except Exception as e:
        traceback.print_exc()
        say(chat, "Ошибка: %s" % str(e)[:300])
        return False
    finally:
        shutil.rmtree(jdir, ignore_errors=True)
    return bool(made)


def esc(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def sent_file_size(msg):
    msg = msg or {}
    for k in ("video", "document", "animation"):
        if isinstance(msg.get(k), dict):
            return msg[k].get("file_size")
    return None


def sent_file_id(msg):
    msg = msg or {}
    for k in ("video", "document", "animation"):
        if isinstance(msg.get(k), dict) and msg[k].get("file_id"):
            return msg[k]["file_id"]
    return None


def schedule_clips(chat, uid, made, cfg, only=None, total=1, slot=None, project=None):
    """Ставит готовые клипы в расписание и пишет, когда что выйдет.
    slot = {day, index, tracks, clips, project}: клипы недельного трека встают в слоты своего дня
    (клипы треков дня чередуются: 1-й клип каждого трека, потом 2-й…)."""
    q = plan.load()
    now = utcnow()
    key = (slot or {}).get("project") or project or plan.DEFAULT_PROJECT
    pc = plan.project_cfg(cfg, key)
    route = route_for(cfg, key)
    lines, problems, placed = [], [], []
    for c in made:
        label = ("Клип %d" % c["n"]) if total > 1 else "Клип"
        if not c["hook"]:
            lines.append("%s — без подписи, в план не поставил. Ответь на него: пост текст подписи" % label)
            continue
        cid = "%s-%d" % (uid, c["n"])
        day = slot["day"] if slot else None
        idx = (c["n"] - 1) * slot["tracks"] + slot["index"] if slot else None
        item, probs = plan.add_clip(q, cfg, now, cid=cid, hook=c["hook"], path=c["path"],
                                    file_id=c["file_id"], msg_id=c["msg_id"], chat=chat, only=only,
                                    day=day, slot=idx,
                                    total=slot["tracks"] * slot["clips"] if slot else 0,
                                    tracks=slot["tracks"] if slot else 0,
                                    project=key, route=route, file_size=c.get("file_size"))
        problems += [p for p in probs if p not in problems]
        lines.append("%s: %s" % (label, plan.describe(item, cfg)))
        if item in q["items"]:
            placed.append(item)
    name = pc.get("name") if cfg.get("projects") else ""
    if slot:
        head = "🗓 %s %s — в расписании:\n" % (("«%s» · клипы на" % name) if name else "Клипы на",
                                               plan.day_label(slot["day"]))
    else:
        head = "🗓 %sВ расписании:\n" % (("«%s» · " % name) if name else "")
    text = esc(head) + esc("\n".join(lines))
    if problems:
        text += "\n\n⚠️ " + esc("\n⚠️ ".join(problems))
    hooks = [c["hook"] for c in made if c["hook"]]
    if hooks:
        text += "\n\nПодпись для TikTok:\n<code>%s</code>" % esc(plan.caption(hooks[0], pc, "tiktok"))
    text += "\n\nУбрать клип — ответь на него словом: отмена. Всё расписание — /plan"
    try:
        msg = tg("sendMessage", {"chat_id": chat, "text": text,
                                 "parse_mode": "HTML", "disable_web_page_preview": True})
        for item in placed:
            item["plan_msg_id"] = msg.get("message_id")
    except TgError as e:
        log("! план: %s" % e)
    plan.save(q, now)


def do_post(it):
    """«пост» в ответ на клип (или видео с подписью «пост …») — ставит его в расписание."""
    chat = it.chat
    f = it.file
    only, caption = it.post
    if not f:
        say(chat, "Не вижу, какой клип поставить в план — я понимаю это только по ответу на сообщение.\n\n"
                  "Смахни сообщение с клипом влево (или нажми на него → «Ответить») и напиши: пост")
        return
    own = message_video(it.msg)
    msg_id = it.msg.get("message_id") if own else it.reply_id
    q = plan.load()
    if any(x.get("msg_id") == msg_id for x in q["items"]):
        say(chat, "Этот клип уже в расписании. Посмотреть — /plan")
        return
    cfg = settings()
    key, caption = split_project_word(cfg, caption)
    if not key and len(plan.projects(cfg)) == 1:
        key = next(iter(plan.projects(cfg)))
    if not key:
        say(chat, "Для какого аккаунта? Напиши так: пост %s текст подписи (аккаунты: %s)" % (
            first_alias(cfg, plan.DEFAULT_PROJECT), ", ".join(
                first_alias(cfg, k) for k in plan.projects(cfg))))
        return
    if not caption:
        say(chat, "У этого видео нет подписи. Ответь на него так: пост текст подписи")
        return
    if (f.get("file_size") or 0) > TG_DOWNLOAD_LIMIT:
        say(chat, "Видео больше 20 МБ — Telegram не даёт боту его скачать. Пришли ролик поменьше.")
        return
    jdir = os.path.join(JOBS, "post%s" % it.uid)
    shutil.rmtree(jdir, ignore_errors=True)
    os.makedirs(jdir)
    try:
        path = download(f["file_id"], os.path.join(jdir, "clip.mp4"))
        made = [{"n": 1, "path": path, "hook": caption, "msg_id": msg_id, "file_id": f["file_id"]}]
        schedule_clips(chat, "p%s" % it.uid, made, cfg, only=only, project=key)
    except TgError as e:
        say(chat, "Не смог скачать видео из Telegram: %s" % e)
    except Exception as e:
        traceback.print_exc()
        say(chat, "Ошибка при постановке в план: %s" % str(e)[:300])
    finally:
        shutil.rmtree(jdir, ignore_errors=True)


def do_cancel(it):
    if not it.reply_id:
        say(it.chat, "Чтобы убрать клип из расписания, ответь словом «отмена» прямо на сообщение с клипом "
                     "(смахни его влево). Всё расписание — /plan")
        return
    if lib_cancel(it):
        return
    q = plan.load()
    t = plan.cancel_track(q, it.reply_id)
    if t:
        plan.save(q)
        where = (" (%s)" % plan.day_label(dt.date.fromisoformat(t["day"]))) if t.get("day") else ""
        say(it.chat, "Убрал из очереди трек «%s»%s." % (t["title"], where))
        return
    n, notes = plan.cancel(q, it.reply_id, on_remove=drop_asset)
    plan.save(q)
    if n:
        text = "Убрал из расписания: %d %s." % (n, plural(n, "клип", "клипа", "клипов"))
    else:
        text = "Этого клипа нет в расписании. Всё расписание — /plan"
    if notes:
        text += "\n" + "\n".join(notes)
    say(it.chat, text)


# ------------------------------------------------------------- проекты (аккаунты)

def project_buttons(cfg, tid):
    row = [{"text": pc.get("name") or key, "callback_data": "pj|%s|%s" % (tid, key)}
           for key, pc in plan.projects(cfg).items()]
    return [row[i:i + 3] for i in range(0, len(row), 3)]


def _norm(text):
    return re.sub(r"[^\w ]+", " ", (text or "").lower().replace("ё", "е")).split()


def aliases(cfg, key):
    pc = plan.project_cfg(cfg, key)
    out = [key, pc.get("name") or ""] + list(pc.get("aliases") or [])
    return [" ".join(_norm(a)) for a in out if _norm(a)]


def first_alias(cfg, key):
    al = list(plan.project_cfg(cfg, key).get("aliases") or [])
    return al[0] if al else (plan.pname(cfg, key) or key).lower()


def project_alias(cfg, text):
    """Название аккаунта целиком («валгари», «все подряд») -> ключ проекта или None."""
    if not cfg.get("projects"):
        return None
    words = " ".join(_norm(text))
    for key in plan.projects(cfg):
        if words and words in aliases(cfg, key):
            return key
    return None


def split_project_word(cfg, text):
    """«валгари моя подпись» -> ("wvlgari", "моя подпись"); без названия -> (None, text)."""
    if not cfg.get("projects"):
        return None, text
    raw = (text or "").strip()
    low = raw.lower().replace("ё", "е")
    best = None
    for key in plan.projects(cfg):
        for a in aliases(cfg, key):
            if low == a or low.startswith(a + " ") or low.startswith(a + ",") or low.startswith(a + ":") \
                    or low.startswith(a + "\n"):
                if not best or len(a) > len(best[1]):
                    best = (key, a)
    if not best:
        return None, text
    return best[0], raw[len(best[1]):].lstrip(" ,:—-\n")


def project_line(cfg, text):
    """Строка, где написан только артист («валгари»), — в любом месте текста. -> (ключ, текст без неё)."""
    rows = (text or "").replace("\r", "\n").split("\n")
    for i, r in enumerate(rows):
        if r.strip() and len(r) <= 40:
            key = project_alias(cfg, r)
            if key:
                return key, "\n".join(rows[:i] + rows[i + 1:])
    return None, text


def pname(cfg, key):
    return plan.pname(cfg, key) or key


# ------------------------------------------------------------- аккаунты в Zernio

_IG = {}


def ig_account(cfg, key):
    """Instagram проекта в Zernio -> (id или None, состояние: ok | missing | unknown).
    Аккаунт ищется по id, по нику, а если в настройках ничего нет — берётся единственный
    Instagram в Zernio, который не занят другим проектом."""
    if key in _IG:
        return _IG[key]
    pc = plan.project_cfg(cfg, key)
    igc = pc.get("instagram") or {}
    res = (None, "missing")
    if igc.get("off") or not plan._times(pc):
        res = (None, "off")
    elif not publish.enabled():
        res = (None, "nokey")
    else:
        try:
            accs = [a for a in publish.list_accounts() if (a.get("platform") or "").lower() == "instagram"]
        except publish.PublishError as e:
            log("! Zernio: %s" % e)
            res = (igc.get("zernio_account"), "unknown") if igc.get("zernio_account") else (None, "unknown")
            accs = None
        if accs is not None:
            def aid(a):
                return str(a.get("_id") or a.get("id") or a.get("accountId") or "")

            def names(a):
                return {str(a.get(k) or "").lower().lstrip("@") for k in
                        ("username", "handle", "displayName", "name", "platformUsername")}

            def claims(c, a):
                want = (c.get("zernio_username") or "").lower().lstrip("@")
                return (c.get("zernio_account") and aid(a) == str(c["zernio_account"])) or (want and want in names(a))

            mine = [a for a in accs if claims(igc, a)]
            if not mine and not igc.get("zernio_account") and not igc.get("zernio_username"):
                others = [(plan.project_cfg(cfg, k).get("instagram") or {}) for k in plan.projects(cfg) if k != key]
                mine = [a for a in accs if not any(claims(c, a) for c in others)]
                if len(mine) > 1:
                    mine = []
            res = (aid(mine[0]), "ok") if mine else (None, "missing")
            if mine:
                h = publish.health().get(aid(mine[0])) or {}
                if h.get("needsReconnect") or h.get("canPost") is False or h.get("status") == "error" \
                        or mine[0].get("isActive") is False:
                    res = (aid(mine[0]), "broken")         # подключён, но Instagram сбросил доступ
    _IG[key] = res
    return res


def route_for(cfg, key):
    """Как выкладывать клипы проекта: Instagram — Zernio (если аккаунт подключён), TikTok — видео в Telegram."""
    if not cfg.get("projects"):
        return plan.legacy_route(cfg)
    aid, state = ig_account(cfg, key)
    tt = "telegram" if (plan.project_cfg(cfg, key).get("tiktok") or {}).get("via", "telegram") != "off" else None
    return {"ig": "zernio" if aid else None, "ig_account": aid, "tt": tt}


# ------------------------------------------------------------- тревоги (одна на проблему)

def alert(q, key, text, every_hours=None, now=None):
    """Пишет о проблеме один раз (или раз в every_hours), пока её не снимут clear_alert."""
    now = now or utcnow()
    al = q.setdefault("alerts", {})
    last = al.get(key)
    if last and (not every_hours or now - dt.datetime.fromisoformat(last) < dt.timedelta(hours=every_hours)):
        return False
    al[key] = now.isoformat()
    if q.get("chat"):
        say(q["chat"], text)
    return True


def clear_alert(q, key):
    return q.setdefault("alerts", {}).pop(key, None) is not None


# ------------------------------------------------------------- автопилот: план на день

def autopilot(cfg):
    return bool(cfg.get("autopilot", True)) and bool(cfg.get("projects"))


def per_day(pc):
    return max(1, int(pc.get("clips_per_day", 3)))


def get_slot(q, project, day_iso):
    for s in q.setdefault("slots", []):
        if s["project"] == project and s["day"] == day_iso:
            return s
    return None


def slot_tracks(s):
    """Треки дня (старые записи плана хранили один трек в поле track)."""
    return list(s.get("tracks") or ([s["track"]] if s.get("track") else []))


def planned_ids(q, project, from_day, skip=None):
    return {tid for s in q.setdefault("slots", []) if s is not skip and s["project"] == project
            and s["day"] >= from_day for tid in slot_tracks(s)}


def drop_from_slots(q, tid, from_day):
    """Убирает трек из ещё не собранных дней (выберется другой)."""
    for s in q.get("slots", []):
        if s["day"] >= from_day and s.get("status") != "built" and tid in slot_tracks(s):
            s["tracks"] = [x for x in slot_tracks(s) if x != tid]
            s.pop("track", None)


def days_to_build(q, cfg, now):
    """Какие дни пора собрать: завтра (после build_time), а сегодня — если бот только начал
    или пропустил день и до вечера ещё есть время."""
    today = plan.today_local(cfg, now)
    out = []
    if now < plan.remind_at(cfg, today) - dt.timedelta(minutes=40):
        out.append(today)
    tomorrow = today + dt.timedelta(days=1)
    if now >= plan.build_at(cfg, tomorrow):
        out.append(tomorrow)
    return out


def build_queue(q, lib, cfg, now):
    """[(проект, день)] — что собрать прямо сейчас."""
    out = []
    today = plan.today_local(cfg, now).isoformat()
    for day in days_to_build(q, cfg, now):
        d = day.isoformat()
        for key in plan.projects(cfg):
            if not library.active(lib, key):
                continue
            s = get_slot(q, key, d)
            if s is None:
                out.append((key, d))
            elif s.get("status") in ("planned", "retry") and \
                    (not s.get("next_try") or dt.datetime.fromisoformat(s["next_try"]) <= now):
                out.append((key, d))
    return out


def ensure_slot(q, lib, cfg, key, day_iso):
    """План на день: per_day разных треков. Сначала новинки, потом по очереди те,
    что дольше всех не выходили (6 треков и 3 клипа в день — чередуются через день)."""
    s = get_slot(q, key, day_iso)
    if s is None:
        s = {"project": key, "day": day_iso, "tracks": [], "status": "planned", "attempts": 0, "tried": []}
        q.setdefault("slots", []).append(s)
    n = per_day(plan.project_cfg(cfg, key))
    chosen = [tid for tid in slot_tracks(s)
              if library.find(lib, tid) and library.find(lib, tid).get("status") == "active"]
    others = planned_ids(q, key, day_iso, skip=s)
    avoid = set(s.get("tried") or [])
    def norm(x):
        return " ".join(_norm(re.sub(r"\(версия \d+\)", "", x.get("title") or "")))
    w = insights.weights(lib, key)
    while len(chosen) < n:
        # одна и та же песня (другая версия) в один день — только если иначе никак
        same = {x["id"] for x in library.active(lib, key)
                if any(norm(x) == norm(library.find(lib, c)) for c in chosen)}
        t = library.pick(lib, key, planned=others | set(chosen), avoid=avoid | same, day=day_iso, weights=w)
        if t is None or t["id"] in same:
            t = library.pick(lib, key, planned=others | set(chosen), avoid=avoid, day=day_iso, weights=w) or t
        if t is None and avoid:
            t = library.pick(lib, key, planned=others | set(chosen))
        if t is None:
            break
        chosen.append(t["id"])
    s["tracks"] = chosen
    s.pop("track", None)
    return s if chosen else None


def track_timing(t, audio, cfg, stt):
    """Тайминг припева: из библиотеки, если трек уже разбирали, иначе разбор и запоминание."""
    if t.get("timing") and t.get("timing_v") == 1:
        return t["timing"]
    timing = clip.analyze(audio, t.get("lyrics") or "", cfg, stt=stt, separate=separate_vocals)
    try:
        json.dumps(timing)
        t["timing"], t["timing_v"] = timing, 1
    except (TypeError, ValueError):
        pass
    return timing


def pick_part(t):
    """Каждое третье появление трека — клип с куплета, но только если указано, где он начинается
    («куплет 0:12» в подписи к треку). Без времени — всегда припев: искать куплет вслепую ненадёжно."""
    parts = [p for p in (t.get("parts") or []) if p.get("at") and (p.get("text") or "").count("\n") >= 1]
    if not parts or len(t.get("uses") or []) % 3 != 2:
        return None
    return parts[(len(t["uses"]) // 3) % len(parts)]


def part_text(part, cfg):
    """«0:12» + первые строки части (весь куплет в 30 секунд обычно не влезает)."""
    n = max(2, int(cfg.get("part_lines", 4)))
    lines = [x for x in (part.get("text") or "").split("\n") if x.strip()][:n]
    return "%s\n%s" % (part["at"], "\n".join(lines))


def part_timing_of(t, part, audio, cfg, stt):
    cache = t.setdefault("timing_parts", {})
    ck = "%s@%s" % (part["name"], part["at"])
    if ck in cache:
        return cache[ck]
    timing = clip.analyze(audio, part_text(part, cfg), cfg, stt=stt, separate=separate_vocals)
    try:
        json.dumps(timing)
        cache[ck] = timing
    except (TypeError, ValueError):
        pass
    return timing


def pick_opening(pc, day, k):
    """Начало клипа: «сразу» — строка с первого кадра, вокал без вступления, текст крупнее;
    «как раньше» — 0,6 с музыки и плавное появление. opening: test (по очереди) / new / old."""
    mode = str(pc.get("opening", "test")).lower()
    if mode in ("new", "сразу"):
        return "сразу"
    if mode in ("old", "как раньше"):
        return "как раньше"
    return ("сразу", "как раньше")[(day.toordinal() + k) % 2]


def first_span(timing):
    for sp in timing.get("spans") or []:
        if sp:
            return sp
    return None


def opening_setup(cfg, timing, opening):
    """-> (настройки клипа, тайминг) для варианта начала."""
    if opening != "сразу":
        return cfg, timing
    sp = first_span(timing)
    c = dict(cfg, instant_start=True, pre_roll=0.0)
    c["font_size"] = int(cfg.get("open_font_size") or max(int(cfg.get("font_size", 46)), 60))
    if not sp or "равномерно" in (timing.get("mode") or ""):
        return c, timing
    start = float(timing["start"])
    new = max(start, float(sp[0]) - 0.05)          # с самого вокала (по-старому было 0,6 с вступления)
    if float(timing["end"]) - new < 6:
        return c, timing
    return c, dict(timing, start=round(new, 2))


def cover_ms(timing):
    """Обложка — кадр, где первая строка уже видна целиком."""
    sp = first_span(timing)
    if not sp:
        return None
    rel = float(sp[0]) - float(timing["start"])
    length = float(timing["end"]) - float(timing["start"])
    return int(round(1000 * max(0.0, min(rel + 0.4, length - 0.5))))


def pick_cta(pc, day, k):
    """Призыв в подписи по очереди (для сравнения в отчёте); пустой — контрольная группа."""
    ctas = pc.get("ctas")
    if not isinstance(ctas, list) or not ctas:
        return ""
    return ctas[(day.toordinal() * 2 + k) % len(ctas)]


def build_slot(q, lib, cfg, s, stt, now):
    """Собирает клипы дня одного аккаунта: по клипу с каждого трека дня, Instagram в Zernio
    на время дня, ролики для TikTok — в хранилище до вечера. Если всё хорошо — молчит."""
    key, day = s["project"], dt.date.fromisoformat(s["day"])
    tids = slot_tracks(s)
    pc = plan.project_cfg(cfg, key)
    n = per_day(pc)
    route = route_for(cfg, key)
    lead = dt.timedelta(minutes=int(pc.get("min_lead_minutes", 60)))
    jdir = os.path.join(JOBS, "auto-%s-%s" % (key, s["day"]))
    shutil.rmtree(jdir, ignore_errors=True)
    os.makedirs(jdir)
    log("автопилот: %s %s — %s" % (key, s["day"], ", ".join("«%s»" % library.find(lib, x)["title"] for x in tids)))
    t = None
    try:
        bgs = bgs_of(key)
        want = max(1, int(cfg.get("bg_pool", 4)))
        pool, picked = [], []
        for b in pick_backgrounds(bgs, len(bgs)):
            if len(pool) >= max(want, n):
                break
            try:
                pool.append(download(b["file_id"], os.path.join(jdir, "bg%d%s" % (len(pool), b.get("ext", ".mp4")))))
                picked.append(b.get("file_unique_id"))
            except TgError as e:
                log("! фон не скачался: %s" % e)
        if picked:
            mark_bgs_used(key, picked)
        if not pool:
            pool = [gradient_bg(os.path.join(jdir, "grad.mp4"))]
            alert(q, "no-bg-%s" % key, "⚠️ У %s нет фонов — клипы идут на градиенте. Пришли видео для фона "
                                       "с подписью «%s»." % (pname(cfg, key), first_alias(cfg, key)),
                  every_hours=24, now=now)
        grid = plan.ig_grid(pc, day, n)
        audios, timings, used = {}, {}, set()
        for k in range(n):
            cid = "a-%s-%s-%d" % (key, s["day"], k + 1)
            done = plan.find(q, cid)
            if done:
                used.add(done.get("track"))
                continue
            t = library.find(lib, tids[k % len(tids)])
            if t["id"] not in audios:
                if (t.get("file_size") or 0) > TG_DOWNLOAD_LIMIT:
                    raise clip.Fail("трек больше 20 МБ — Telegram не даёт его скачать")
                name = t.get("file_name") or ("track" + (".ogg" if t.get("voice") else ".mp3"))
                audios[t["id"]] = download(t["file_id"], os.path.join(
                    jdir, "audio-%s%s" % (t["id"], os.path.splitext(name)[1].lower() or ".mp3")))
                timings[t["id"]] = track_timing(t, audios[t["id"]], cfg, stt)
                log("тайминг «%s»: %s" % (t["title"], timings[t["id"]]["mode"]))
            part_name, part_lyrics, part_timing = "Припев", t.get("lyrics") or "", timings[t["id"]]
            alt = pick_part(t)
            if alt:
                try:
                    pt = part_timing_of(t, alt, audios[t["id"]], cfg, stt)
                    if "равномерно" not in pt["mode"]:
                        part_name, part_lyrics, part_timing = alt["name"], part_text(alt, cfg), pt
                    else:
                        # с указанного места слова не расслышал — криво не режем, берём припев
                        log("часть «%s» с %s не подтвердилась — беру припев" % (alt["name"], alt["at"]))
                except Exception as e:
                    log("! часть «%s»: %s" % (alt["name"], e))
            first = pool[k % len(pool)]
            rest = [v for v in pool if v != first]
            random.shuffle(rest)
            out = os.path.join(jdir, "clip%d.mp4" % (k + 1))
            phrase = phrase_variants(t.get("phrase"), n, cfg)[k]
            opening = pick_opening(pc, day, k)
            ccfg, ctiming = opening_setup(dict(cfg, grayscale=bool(pc.get("grayscale"))), part_timing, opening)
            res = clip.make_clip(ccfg, audios[t["id"]], [first] + rest[:want - 1], part_lyrics, out,
                                 timing=ctiming, phrase=phrase)
            hook = res.get("hook") or t["title"]
            asset = storage.put(out, "%s.mp4" % cid)
            r = dict(route)
            if r.get("ig") and (k >= len(grid) or grid[k] < now + lead):
                r["ig"] = None                       # время этого поста уже прошло
            item, probs = plan.add_clip(q, cfg, now, cid=cid, hook=hook, path=out, file_id=None, msg_id=None,
                                        chat=q.get("chat"), day=day, slot=k, total=n, project=key, route=r,
                                        cta=pick_cta(pc, day, k), part=part_name, opening=opening,
                                        cover_ms=cover_ms(ctiming))
            item["asset"] = asset
            item["track"] = t["id"]
            insights.record(lib, item, key, s["day"])
            used.add(t["id"])
            if r.get("ig") == "zernio" and plan.ig_via(item) != "zernio":
                # Zernio не принял — попробуем ещё раз позже, вручную выкладывать не нужно
                item.pop("ig_day", None)
                item["ig_via"] = None
                item["ig_pending"] = grid[k].isoformat()
                log("! Instagram не встал в план: %s" % "; ".join(probs))
            if timings[t["id"]]["mode"].startswith("равномерно") and not t.get("weak_said"):
                t["weak_said"] = True
                say(q.get("chat"), "⚠️ «%s» (%s): не нашёл текст припева в треке, строки стоят примерно. "
                                   "Если клипы выглядят не так — ответь на трек словом «отмена» и пришли его заново "
                                   "с таймкодом начала припева первой строкой (например 0:45)." % (t["title"], pname(cfg, key)))
        s["status"] = "built"
        s["built_at"] = now.isoformat()
        s.pop("error", None)
        for tid in used:
            if tid and library.find(lib, tid):
                library.mark_used(library.find(lib, tid), s["day"])
        clear_alert(q, "build-%s" % key)
        return True
    except Exception as e:
        traceback.print_exc()
        s["attempts"] = s.get("attempts", 0) + 1
        s["status"] = "retry"
        s["error"] = str(e)[:200]
        s["next_try"] = (now + dt.timedelta(minutes=15)).isoformat()
        if t is not None and s["attempts"] % 2 == 0:  # этот трек дважды не собрался — берём другой
            s.setdefault("tried", []).append(t["id"])
            s["tracks"] = [x for x in slot_tracks(s) if x != t["id"]]
        if s["attempts"] >= 4:
            alert(q, "build-%s" % key, "⚠️ %s: не получается собрать клипы на %s (%s). Пробую другие треки — "
                                       "если не пройдёт до вечера, пришли свежий трек."
                  % (pname(cfg, key), plan.day_label(day), s["error"]), every_hours=12, now=now)
        return False
    finally:
        shutil.rmtree(jdir, ignore_errors=True)


def build_due(deadline):
    """Тяжёлый запуск: собрать всё, что пора (завтрашний день, пропущенный сегодняшний)."""
    cfg = settings()
    if not autopilot(cfg):
        return
    stt = None
    while time.time() < deadline:
        now = utcnow()
        q, lib = plan.load(), library.load()
        q.setdefault("started", plan.today_local(cfg, now).isoformat())
        if enforce_caps(q, lib, cfg):
            library.save(lib)
        todo = build_queue(q, lib, cfg, now)
        if not todo:
            plan.save(q, now)
            library.save(lib)
            return
        key, d = todo[0]
        s = ensure_slot(q, lib, cfg, key, d)
        if not s:
            plan.save(q, now)
            library.save(lib)
            return
        if stt is None:
            stt = make_stt(cfg)
        build_slot(q, lib, cfg, s, stt, now)
        plan.save(q, now)
        library.save(lib)
        if s.get("status") == "retry" and s.get("next_try") and dt.datetime.fromisoformat(s["next_try"]) > utcnow() \
                and all(x == (key, d) for x in todo):
            return


def need_build(cfg, now=None):
    if not autopilot(cfg):
        return False
    q, lib = plan.load(), library.load()
    return bool(build_queue(q, lib, cfg, now or utcnow()))


# ------------------------------------------------------------- треки: приём, кнопки, перенос

def expected_day(q, lib, cfg, t, now):
    """Когда трек выйдет впервые: день из плана или по очереди новинок."""
    for s in q.get("slots", []):
        if t["id"] in slot_tracks(s) and s["day"] >= plan.today_local(cfg, now).isoformat():
            return dt.date.fromisoformat(s["day"])
    if not library.is_fresh(t) or not t.get("project"):
        return None
    key = t["project"]
    queue = library.fresh_queue(lib, key, planned_ids(q, key, plan.today_local(cfg, now).isoformat()))
    pos = next((i for i, x in enumerate(queue) if x["id"] == t["id"]), 0) // per_day(plan.project_cfg(cfg, key))
    days = days_to_build(q, cfg, now)
    day = days[0] if days and days[0] == plan.today_local(cfg, now) else plan.today_local(cfg, now) + dt.timedelta(days=1)
    free = []
    while len(free) <= pos:
        s = get_slot(q, key, day.isoformat())
        if not s or s.get("status") != "built":
            free.append(day)
        day += dt.timedelta(days=1)
    return free[pos]


def lib_max(pc):
    return max(1, int(pc.get("library_max", 8)))


def trim_library(q, lib, cfg, key, keep=None):
    """Не больше library_max треков у аккаунта: лишние — самые старые по дате добавления."""
    removed = library.trim(lib, key, lib_max(plan.project_cfg(cfg, key)), keep=keep)
    today = plan.today_local(cfg, utcnow()).isoformat()
    for t in removed:
        drop_from_slots(q, t["id"], today)
    return removed


def enforce_caps(q, lib, cfg):
    """Лимит библиотеки у каждого аккаунта; о вытесненных треках — одно сообщение."""
    any_removed = False
    for key, pc in plan.projects(cfg).items():
        removed = trim_library(q, lib, cfg, key)
        if removed:
            any_removed = True
            say(q.get("chat"), "📚 %s: в библиотеке больше %d треков — убрал самые старые: %s."
                % (pc.get("name") or key, lib_max(pc), ", ".join("«%s»" % t["title"] for t in removed)))
    return any_removed


def trimmed_text(removed):
    if not removed:
        return ""
    return "\nВ библиотеке уже 8 треков — убрал самый старый: %s." % ", ".join("«%s»" % t["title"] for t in removed)


def lib_note(t, cfg, now, q=None, lib=None):
    q = q or plan.load()
    lib = lib or library.load()
    pc = plan.project_cfg(cfg, t["project"])
    n = per_day(pc)
    when = expected_day(q, lib, cfg, t, now)
    text = "🎵 «%s» → %s. " % (t["title"], pc.get("name") or t["project"])
    if when:
        text += "Первый клип выйдет %s — Instagram сам, TikTok пришлю вечером." % plan.day_label(when)
    else:
        text += "Он в библиотеке."
    text += "\nПотом он будет выходить по очереди с остальными треками, с новыми фонами. Убрать из библиотеки — ответь на трек словом: отмена"
    timed = [p for p in t.get("parts") or [] if p.get("at")]
    if timed:
        text += "\nИногда вместо припева: %s." % ", ".join("%s с %s" % (p["name"].lower(), p["at"]) for p in timed)
    return text


def lib_track(it, lyrics, phrase, cfg, now_flag=False, project=None):
    """Трек — в библиотеку. Аккаунт не назван в подписи — спрашиваем кнопками."""
    q, lib = plan.load(), library.load()
    now = utcnow()
    lyrics, times = split_part_times(lyrics)
    chorus_at = [at for kind, num, at in times if kind == "припев"]
    times = [x for x in times if x[0] != "припев"]
    if chorus_at and not split_hint_line(lyrics)[0]:
        lyrics = chorus_at[0] + "\n" + lyrics.strip()
    lyrics, parts = resolve_lyrics(q, lyrics)
    missed = apply_part_times(parts, times) if times else []
    title = track_title(lyrics, phrase, it.file)
    key = None
    ps = plan.projects(cfg)
    if len(ps) == 1:
        key = next(iter(ps))
    t = library.add(lib, tid="t%s" % it.uid, file=it.file, voice=bool(it.msg.get("voice")), lyrics=lyrics,
                    phrase=phrase, title=title, msg_id=it.msg.get("message_id"),
                    added=now.isoformat(), project=key or project)
    if now_flag:
        t["priority"] = True
    if parts:
        t["parts"] = parts
    removed = trim_library(q, lib, cfg, t["project"], keep=t) if t.get("project") else []
    if t.get("status") == "choose":
        params = {"chat_id": it.chat, "text": "🎵 «%s» — для какого аккаунта?" % title,
                  "reply_to_message_id": it.msg.get("message_id"),
                  "reply_markup": {"inline_keyboard": project_buttons(cfg, t["id"])}}
    else:
        params = {"chat_id": it.chat, "text": lib_note(t, cfg, now, q, lib) + trimmed_text(removed)}
    if missed:
        params["text"] += ("\n⚠️ Время для «%s» есть, а текста этой части я не знаю — с неё клипов не будет. "
                           "Чтобы были: сначала пришли весь текст песни, нажми «Припев», потом трек."
                           % "», «".join(missed))
    q["chat"] = it.chat
    try:
        t["note_id"] = tg("sendMessage", dict(params, disable_web_page_preview=True)).get("message_id")
    except TgError as e:
        log("! трек: %s" % e)
        params.pop("reply_to_message_id", None)
        try:
            t["note_id"] = tg("sendMessage", params).get("message_id")
        except TgError:
            pass
    library.save(lib)
    plan.save(q, now)


def do_pick(it):
    """Нажата кнопка: «чей трек», «для кого фоны» или часть текста песни."""
    data = (it.cb.get("data") or "").split("|")
    if data[0] == "bg":
        return pick_bg(it, data)
    if data[0] == "pin":
        return pick_pin(it, data)
    if data[0] == "ly":
        return pick_lyrics(it, data)
    if data[0] == "tt":
        return tt_pick(it, data)
    lib = library.load()
    cfg = settings()
    now = utcnow()
    answer = ""
    if len(data) == 3 and data[0] == "pj":
        t = library.find(lib, data[1])
        key = data[2] if data[2] in plan.projects(cfg) else None
        if not t or not key:
            answer = "Этого трека уже нет в библиотеке"
        else:
            library.assign(t, key)
            q = plan.load()
            removed = trim_library(q, lib, cfg, key, keep=t)
            library.save(lib)
            plan.save(q, now)
            answer = "%s ✓" % pname(cfg, key)
            note = lib_note(t, cfg, now, q, lib) + trimmed_text(removed)
            try:
                tg("editMessageText", {"chat_id": it.chat, "message_id": it.msg.get("message_id"),
                                       "text": note, "disable_web_page_preview": True})
            except TgError as e:
                log("! кнопка: %s" % e)
                say(it.chat, note)
    try:
        tg("answerCallbackQuery", {"callback_query_id": it.cb.get("id"), "text": answer[:190]})
    except TgError:
        pass


def answer_cb(it, text=""):
    try:
        tg("answerCallbackQuery", {"callback_query_id": it.cb.get("id"), "text": text[:190]})
    except TgError:
        pass


def pick_bg(it, data):
    """Кнопка «фоны для …»: все ждущие видео — этому аккаунту, следующие 15 минут — тоже."""
    cfg = settings()
    key = data[1] if len(data) > 1 and data[1] in plan.projects(cfg) else None
    q = plan.load()
    pend = q.pop("bg_pending", [])
    q.pop("bg_prompt", None)
    if not key or not pend:
        answer_cb(it, "Эти видео уже разобраны")
        plan.save(q)
        return
    q["bg_mode"] = {"project": key, "until": (utcnow() + dt.timedelta(minutes=15)).isoformat()}
    plan.save(q)
    text = store_backgrounds(cfg, key, pend)
    answer_cb(it, "%s ✓" % pname(cfg, key))
    try:
        tg("editMessageText", {"chat_id": it.chat, "message_id": it.msg.get("message_id"),
                               "text": text + "\nСледующие видео в ближайшие 15 минут тоже пойдут сюда."})
    except TgError:
        say(it.chat, text)


def lyrics_menu(it):
    """Прислан весь текст песни — кнопки по частям: что оставить."""
    secs = lyr.sections(it.text)
    if not secs:
        say(it.chat, "Не разобрал текст. Пришли трек (mp3), а текст припева — в подписи к нему. /help")
        return
    q = plan.load()
    drafts = q.setdefault("lyrics_drafts", {})
    did = str(it.msg.get("message_id"))
    drafts[did] = {"sections": secs, "at": utcnow().isoformat()}
    for old in sorted(drafts, key=lambda k: drafts[k]["at"])[:-5]:
        drafts.pop(old, None)
    plan.save(q)
    rows, row = [], []
    for i, sec in enumerate(secs[:12]):
        row.append({"text": sec["name"], "callback_data": "ly|%s|%d" % (did, i)})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    names = ", ".join(sec["name"] for sec in secs[:12])
    try:
        tg("sendMessage", {"chat_id": it.chat, "reply_to_message_id": it.msg.get("message_id"),
                           "text": "📝 Нашёл части: %s. Что оставить для клипов?" % names,
                           "reply_markup": {"inline_keyboard": rows}})
    except TgError as e:
        log("! текст: %s" % e)


def pick_lyrics(it, data):
    """Кнопка части текста: чистая часть (строка в строку, без запятых), её подставлю к следующему треку."""
    q = plan.load()
    d = (q.get("lyrics_drafts") or {}).get(data[1]) if len(data) == 3 else None
    try:
        sec = d["sections"][int(data[2])] if d else None
    except (IndexError, ValueError):
        sec = None
    if not sec:
        answer_cb(it, "Этот текст уже устарел — пришли его ещё раз")
        return
    q["lyrics_active"] = {"draft": data[1], "idx": int(data[2]), "at": utcnow().isoformat()}
    plan.save(q)
    answer_cb(it, sec["name"] + " ✓")
    body = "\n".join(sec["lines"])
    cfg = settings()
    ex = first_alias(cfg, next(iter(plan.projects(cfg))))
    text = ("<code>%s</code>\n\nНажми на текст — скопируется. Допиши сверху аккаунт и где начинается эта часть, "
            "и отправь подписью к треку:\n<code>%s\n0:45</code>\n…текст…\n\n"
            "Или проще: пришли трек с подписью только «%s 0:45» — текст подставлю сам "
            "(в течение 2 часов).\n\nХочешь, чтобы иногда выходил клип с куплета — допиши, где он начинается: "
            "«%s 0:45 куплет 0:12» (второй куплет — «куплет 2 1:30»). Без времени куплета будет только припев."
            % (esc(body), esc(ex), esc(ex), esc(ex)))
    try:
        tg("sendMessage", {"chat_id": it.chat, "text": text, "parse_mode": "HTML"})
    except TgError as e:
        log("! текст: %s" % e)
        say(it.chat, body)


def active_lyrics(q):
    """Часть текста, выбранная кнопкой за последние 2 часа: (секция, все секции) или (None, None)."""
    a = q.get("lyrics_active") or {}
    d = (q.get("lyrics_drafts") or {}).get(a.get("draft") or "")
    if not d or not a.get("at") or utcnow() - dt.datetime.fromisoformat(a["at"]) > dt.timedelta(hours=2):
        return None, None
    try:
        return d["sections"][a["idx"]], d["sections"]
    except (IndexError, KeyError):
        return None, None


def split_hint_line(text):
    """«0:45\nтекст» -> ("0:45", "текст")."""
    rows = (text or "").replace("\r", "\n").split("\n")
    for i, r in enumerate(rows):
        if not r.strip():
            continue
        if clip.WINDOW_RE.match(r):
            return r.strip(), "\n".join(rows[i + 1:]).strip()
        break
    return "", (text or "").strip()


PART_AT_RE = re.compile(
    r"(?i)(?:(?<![\d:])(?P<n0>\d)[ \t]*(?:-?[йиы]й?)?[ \t]+)?"
    r"(?P<kind>куплет|verse|бридж|bridge|пред-?припев|pre-?chorus|припев|chorus|хук|hook)"
    r"[ \t]*(?:(?P<n>\d)[ \t]*(?:[-–—:]|[ \t]))?[ \t]*[-–—:]?[ \t]*(?:с[ \t]*|from[ \t]*)?"
    r"(?P<at>\d{1,2}:\d{2}(?:[ \t]*[-–—][ \t]*\d{1,2}:\d{2})?)")
KIND = {"verse": "куплет", "bridge": "бридж", "pre-chorus": "предприпев", "prechorus": "предприпев",
        "пред-припев": "предприпев", "chorus": "припев", "хук": "припев", "hook": "припев"}


def split_part_times(text):
    """«0:45 куплет 0:12» -> ("0:45", [("куплет", None, "0:12")]); «припев 0:34» — тоже здесь."""
    found = []

    def cut(m):
        kind = m.group("kind").lower()
        kind = KIND.get(kind, kind)
        at = re.sub(r"[ \t]*[-–—][ \t]*", "-", m.group("at"))
        found.append((kind, m.group("n") or m.group("n0"), at))
        return m.group(0)[:m.start("at") - m.start()].rstrip(" \t-–—:с") if keep else ""
    rows = []
    for r in (text or "").replace("\r", "\n").split("\n"):
        keep = r.lstrip().startswith("[")       # «[Припев 0:34]» — время забрать, заголовок оставить
        r2 = PART_AT_RE.sub(cut, r)
        if r2 != r:
            r2 = r2.strip(" ,;.")
            r2 = re.sub(r"^(?:и\s*т\.?\s*д\.?|и\s*тд|etc\.?)$", "", r2, flags=re.I).strip()
            if not r2:
                continue
        rows.append(r2)
    return "\n".join(rows), found


def apply_part_times(parts, times):
    """Ставит время начала частям. -> что не нашлось (подписи «куплет 2»)."""
    missed = []
    for kind, num, at in times:
        cands = [p for p in parts or [] if p["name"].lower().startswith(kind)]
        if num:
            cands = [p for p in cands if p["name"].split()[-1] == num] or ([] if len(cands) != 1 else cands)
        else:                                  # «куплет 0:13, куплет 1:20» — по порядку
            cands = [p for p in cands if not p.get("at")] or cands[:1]
        if cands:
            cands[0]["at"] = at
        else:
            missed.append(("%s %s" % (kind, num or "")).strip())
    return missed


def other_parts(secs, chosen):
    return [{"name": x["name"], "text": "\n".join(x["lines"])} for x in secs
            if x is not chosen and x["name"].split()[0] in ("Куплет", "Бридж", "Предприпев", "Часть")
            and len(x["lines"]) >= 2]


def resolve_lyrics(q, lyrics_text):
    """Текст к треку: весь текст песни → только припев (+ остальные части запоминаются);
    пустой (только аккаунт/время) → часть, выбранная кнопкой. -> (текст, части|None)"""
    hint, body = split_hint_line(lyrics_text)
    head = (hint + "\n") if hint else ""
    secs = lyr.sections(body) if body else []
    ch = lyr.chorus_of(secs) if len(secs) >= 2 else None
    if ch:
        return head + "\n".join(ch["lines"]), other_parts(secs, ch)
    if len(secs) == 1 and re.search(r"[\[(*]", body):
        # один припев, но с пометками Suno ([Chorus: …], (эхо), *шёпот*) — пометки убрать
        return head + "\n".join(secs[0]["lines"]), None
    sec, all_secs = active_lyrics(q)
    if sec and not body:
        q.pop("lyrics_active", None)
        return head + "\n".join(sec["lines"]), other_parts(all_secs, sec)
    if sec and lyr.same_text(body, "\n".join(sec["lines"])):
        q.pop("lyrics_active", None)
        return lyrics_text, other_parts(all_secs, sec)
    return lyrics_text, None


def do_reproject(it, key, cfg):
    """Ответ названием аккаунта на трек — трек переезжает к этому аккаунту."""
    lib = library.load()
    t = library.by_msg(lib, it.reply_id)
    if not t:
        say(it.chat, "Это не трек из библиотеки. Чтобы перенести трек к другому аккаунту, ответь его названием "
                     "прямо на сообщение с треком.")
        return
    q = plan.load()
    today = plan.today_local(cfg, utcnow()).isoformat()
    drop_from_slots(q, t["id"], today)
    library.assign(t, key)
    removed = trim_library(q, lib, cfg, key, keep=t)
    library.save(lib)
    plan.save(q)
    say(it.chat, lib_note(t, cfg, utcnow(), q, lib) + trimmed_text(removed))


def lib_cancel(it):
    """«отмена» в ответ на трек — убрать его из библиотеки. -> True, если это был трек."""
    lib = library.load()
    t = library.by_msg(lib, it.reply_id)
    if not t:
        return False
    q = plan.load()
    today = plan.today_local(settings(), utcnow()).isoformat()
    built = [s for s in q.get("slots", []) if t["id"] in slot_tracks(s) and s["day"] >= today
             and s.get("status") == "built"]
    drop_from_slots(q, t["id"], today)
    library.remove(lib, t)
    library.save(lib)
    plan.save(q)
    text = "Убрал «%s» из библиотеки — больше выходить не будет." % t["title"]
    if built:
        text += " Клипы на %s уже собраны и выйдут по плану; убрать их — /clearday %s" % (
            ", ".join(plan.day_label(dt.date.fromisoformat(s["day"])) for s in built), built[0]["day"])
    say(it.chat, text)
    return True


# ------------------------------------------------------------- Instagram: проверка и повтор

def drop_asset(item):
    a = item.get("asset") or {}
    if a.get("id"):
        storage.drop(a["id"])
        item.pop("asset", None)


def _reschedule_ig(q, cfg, item, at):
    """Ставит пост Instagram заново (видео — из Zernio или из хранилища)."""
    key = plan._pk(item)
    pc = plan.project_cfg(cfg, key)
    aid, _ = ig_account(cfg, key)
    if not aid:
        return False
    media = item.get("media_url")
    if not media and item.get("asset"):
        jdir = os.path.join(JOBS, "re-%s" % item["id"])
        os.makedirs(jdir, exist_ok=True)
        try:
            media = publish.upload(storage.get(item["asset"], os.path.join(jdir, "clip.mp4")))
            item["media_url"] = media
        finally:
            shutil.rmtree(jdir, ignore_errors=True)
    if not media:
        return False
    try:
        item["instagram_post"] = publish.schedule("instagram", media, plan.caption(item.get("hook"), pc, "instagram",
                                                                                   item["id"], item.get("cta")), at, pc,
                                                  key="ig-%s-r%d-%s" % (item["id"], item.get("ig_tries", 0),
                                                                        at.strftime("%H%M")), account_id=aid,
                                                  cover_ms=item.get("cover_ms"))
    except publish.PublishError:
        item.pop("media_url", None)             # в следующий раз загрузим ролик заново
        raise
    item["instagram_at"] = at.isoformat()
    item["ig_via"] = "zernio"
    lib = library.load()
    insights.record(lib, item, key, (item.get("tiktok_day") or at.date().isoformat()))
    library.save(lib)
    return True


def check_instagram(now=None):
    """Проверяет, вышли ли посты Instagram; упавший ставит заново (один раз), и только если
    повтор тоже не прошёл — пишет."""
    if not publish.enabled():
        return
    cfg = settings()
    q = plan.load()
    now = now or utcnow()
    changed = False
    for item in q["items"]:
        key = plan._pk(item)
        if item.get("ig_pending"):                        # не встал в план при сборке
            want = dt.datetime.fromisoformat(item["ig_pending"])
            at = max(want, now + dt.timedelta(minutes=15))
            if at.astimezone(plan.ig_tz(cfg)).date() != want.astimezone(plan.ig_tz(cfg)).date():
                item.pop("ig_pending")
                item["ig_failed"] = True
                stat(q, item, "ig_fail")
                changed = True
                continue
            item.pop("media_url", None)                  # ролик в Zernio мог устареть — загрузим заново
            try:
                if _reschedule_ig(q, cfg, item, at):
                    item.pop("ig_pending")
                    changed = True
            except (publish.PublishError, storage.StorageError) as e:
                log("! Instagram повтор: %s" % e)
            continue
        if not item.get("instagram_post") or item.get("ig_checked"):
            continue
        at = dt.datetime.fromisoformat(item["instagram_at"])
        if not (now - dt.timedelta(days=2) < at <= now - dt.timedelta(minutes=15)):
            continue
        st = publish.status(item["instagram_post"])
        if st == "published":
            item["ig_checked"] = changed = True
            stat(q, item, "ig_ok")
        elif st == "deleted":                             # пост убрали из Zernio — не повторяем
            item["ig_checked"] = changed = True
        elif st in ("failed", "partial") or (at <= now - dt.timedelta(hours=3) and st):
            changed = True
            stuck = st not in ("failed", "partial")     # висит — повтор дал бы дубль
            if not stuck and item.get("ig_tries", 0) < 1 and now - at < dt.timedelta(hours=6):
                item["ig_tries"] = item.get("ig_tries", 0) + 1
                item.pop("media_url", None)
                try:
                    if _reschedule_ig(q, cfg, item, now + dt.timedelta(minutes=10)):
                        continue
                except (publish.PublishError, storage.StorageError) as e:
                    log("! Instagram повтор: %s" % e)
            item["ig_checked"] = item["ig_failed"] = True
            stat(q, item, "ig_fail")
            why = ("завис в Zernio больше 3 часов (статус «%s»)" % st) if stuck else "не вышел и со второй попытки"
            alert(q, "ig-fail-%s" % key, "⚠️ Instagram %s: пост «%s» %s. Обычно это значит, что Zernio потерял "
                                         "доступ к аккаунту — открой zernio.com → Accounts и переподключи Instagram."
                  % (pname(cfg, key), nice(item.get("hook")), why), every_hours=24, now=now)
    if changed:
        plan.save(q, now)


def nice(hook):
    h = " ".join((hook or "").split()).rstrip(" ,.")
    return h[:1].upper() + h[1:]


def stat(q, item, field):
    day = item.get("tiktok_day") or (item.get("instagram_at") or "")[:10] or "?"
    st = q.setdefault("stats", {}).setdefault(day, {}).setdefault(plan._pk(item), {})
    st[field] = st.get(field, 0) + 1


def accounts_check(now=None):
    """Раз в час: подключён ли Instagram каждого аккаунта и есть ли треки. Пишет только при изменениях."""
    cfg = settings()
    if not autopilot(cfg):
        return
    q, lib = plan.load(), library.load()
    now = now or utcnow()
    try:
        last = dt.datetime.fromisoformat(q.get("accounts_checked"))
    except Exception:
        last = None
    if last and now - last < dt.timedelta(hours=1):
        return
    q["accounts_checked"] = now.isoformat()
    try:
        last_sync = dt.datetime.fromisoformat(lib.get("stats_synced"))
    except Exception:
        last_sync = None
    if not last_sync or now - last_sync > dt.timedelta(hours=20):
        if insights.sync(lib, now) is not None:
            for key in plan.projects(cfg):
                insights.score(lib, key, now)
            library.save(lib)
    if bg_store().get("_reset"):
        data = bg_store()
        data.pop("_reset", None)
        save_backgrounds(data)
        say(q.get("chat"), "🗑 Старые общие фоны удалены — теперь у каждого аккаунта свои, до %d. Присылай видео "
                           "с подписью «%s» или «%s» (несколько подряд можно без подписи — бот спросит один раз). "
                           "Успей до %02d:%02d — тогда клипы на завтра соберутся уже с новыми фонами."
            % (bg_max(cfg), first_alias(cfg, next(iter(plan.projects(cfg)))),
               first_alias(cfg, list(plan.projects(cfg))[-1]), *plan.hm(cfg.get("build_time"), "12:00")))
    for key, pc in plan.projects(cfg).items():
        name = pc.get("name") or key
        aid, state = ig_account(cfg, key)
        if state == "missing":
            alert(q, "ig-missing-%s" % key,
                  "ℹ️ Instagram %s не подключён в Zernio — клипы этого аккаунта пока идут только в TikTok. "
                  "Как подключишь (zernio.com → Accounts → Instagram, аккаунт должен быть профессиональным), "
                  "бот подхватит его сам." % name, now=now)
        elif state == "ok" and clear_alert(q, "ig-missing-%s" % key):
            say(q.get("chat"), "✅ Instagram %s подключён — дальше клипы выходят туда сами." % name)
        if state == "broken":
            alert(q, "ig-broken-%s" % key,
                  "⚠️ Instagram %s отвалился в Zernio: Instagram сбросил доступ (так бывает после смены пароля "
                  "или проверки безопасности). Пока не переподключишь, посты Instagram не выходят — бот держит их "
                  "и выложит, как только доступ вернётся. Напиши в чат Claude «переподключи инсту», "
                  "он пришлёт ссылку." % name, every_hours=12, now=now)
        elif state == "ok" and clear_alert(q, "ig-broken-%s" % key):
            say(q.get("chat"), "✅ Instagram %s снова работает — отложенные посты выйдут сегодня." % name)
        elif state == "nokey":
            alert(q, "zernio-key", "⚠️ Нет ключа Zernio (секрет ZERNIO_API_KEY) — Instagram не выходит.", now=now)
        if enforce_caps(q, lib, cfg):
            library.save(lib)
        if not library.active(lib, key):
            alert(q, "lib-empty-%s" % key, "ℹ️ Для %s в библиотеке нет треков. Пришли хотя бы один (mp3, текст "
                                           "припева в подписи) и выбери %s — дальше бот будет выкладывать каждый день "
                                           "сам." % (name, name), every_hours=72, now=now)
        else:
            clear_alert(q, "lib-empty-%s" % key)
    pend = library.pending(lib)
    if pend:
        alert(q, "pending", "❔ %d трек(а) ждут выбора аккаунта — нажми кнопку под треком, иначе они не выйдут."
              % len(pend), every_hours=24, now=now)
    else:
        clear_alert(q, "pending")
    plan.save(q, now)


# ------------------------------------------------------------- вечер: TikTok + отчёт

def remind(now=None):
    """Вечером одно сообщение: видео для TikTok каждого аккаунта с готовыми подписями.
    По воскресеньям — короткий отчёт за неделю. Нечего выкладывать — молчит."""
    cfg = settings()
    q = plan.load()
    now = now or utcnow()
    res = plan.due(q, cfg, now)
    if res is None:
        return
    today, items = res
    today_d = dt.date.fromisoformat(today)
    target = tt_target(cfg, today_d)                  # на какой день ставить видео в TikTok
    chat = q.get("chat")
    ps = plan.projects(cfg)
    multi = bool(cfg.get("projects")) and len(ps) > 1
    todo, stale = [], []
    for x in items:
        if x.get("tiktok_day") and not x.get("tiktok_done"):
            (todo if x["tiktok_day"] == today else stale).append(x)
        elif plan.ig_via(x) == "telegram" and not x.get("ig_done"):
            todo.append(x)
    for x in stale:                                   # вчерашние не копим: они уже вышли в Instagram
        x["tiktok_done"] = True
        drop_asset(x) if (x.get("ig_checked") or not x.get("instagram_post")) else None
    lines, videos = [], []
    for key, pc in ps.items():
        mine = [x for x in todo if plan._pk(x) == key or not multi]
        tt = [x for x in mine if x.get("tiktok_day") == today and not x.get("tiktok_done")]
        ig_manual = [x for x in mine if plan.ig_via(x) == "telegram" and not x.get("ig_done")]
        name = pc.get("name") or key
        if tt:
            lines.append("▪️ %s — %d %s для TikTok" % (esc(name), len(tt), plural(len(tt), "видео", "видео", "видео")))
        if ig_manual:
            lines.append("▪️ %s — ещё %d для Instagram (сам он не принял)" % (esc(name), len(ig_manual)))
        hints = tiktok_hints(cfg, len(tt), target, today_d)
        for k, x in enumerate(tt):
            videos.append((name, "TikTok", x, plan.caption(x.get("hook"), pc, "tiktok", x["id"], x.get("cta")),
                           hints[k] if k < len(hints) else "", key))
        for x in ig_manual:
            videos.append((name, "Instagram", x, plan.caption(x.get("hook"), pc, "instagram", x["id"], x.get("cta")),
                           "", key))
    weekly = plan.today_local(cfg, now).weekday() == int(cfg.get("report_weekday", 6))
    tt_sent = []                                      # аккаунты, чьи видео для TikTok дошли
    if chat and (videos or weekly):
        parts = ["🌙 %s" % plan.day_label(dt.date.fromisoformat(today))]
        if videos:
            parts.append("\n".join(lines))
            if tiktok_hints(cfg, 1):
                parts.append("Загрузи в TikTok Studio (или tiktok.com → Загрузить) → вставь подпись (нажми на неё — "
                             "скопируется) → «Запланировать» на %sвремя под видео. Так ролики выйдут сами, по одному. "
                             "Поставишь — нажми ✅ внизу (или напиши «готово»), иначе буду напоминать."
                             % (("%s, " % tt_when(target, today_d)) if target != today_d else ""))
            else:
                parts.append("Сохрани видео → TikTok «+» → вставь подпись (нажми на неё — скопируется) → «Опубликовать».")
        old = tt_pending_line(cfg, q, now)
        if old:
            parts.append(old)
        if stale:
            parts.append("(Ещё %d видео для TikTok за прошлые дни не дошли — бот не запускался. Их не присылаю, "
                         "чтобы не копилось; в Instagram они вышли.)" % len(stale))
        if weekly:
            parts.append(week_report(q, cfg, now))
        text = "\n\n".join(parts)
        head = None
        try:
            head = tg("sendMessage", {"chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
                                      "disable_web_page_preview": True}).get("message_id")
        except TgError as e:
            log("! сводка: %s" % e)
            say(chat, re.sub(r"</?(code|b)>", "", text)[:4000])
        if weekly:
            radar_weekly(chat, cfg, now)
        for name, net, x, cap_text, hint, key in videos:
            cap = "%s<code>%s</code>%s" % (("<b>%s · %s</b>\n" % (esc(name), net)) if multi else "", esc(cap_text),
                                           ("\n⏰ " + hint) if hint else "")
            if send_clip(chat, x, cap[:1024]):
                if net == "TikTok":
                    x["tiktok_done"] = True
                    stat(q, x, "tt")
                    if key not in tt_sent:
                        tt_sent.append(key)
                else:
                    x["ig_done"] = True
                if x.get("ig_checked") or not x.get("instagram_post") or x.get("ig_failed"):
                    if not x.get("ig_pending"):
                        drop_asset(x)
        if tt_sent and tiktok_hints(cfg, 1):
            tt_open(cfg, q, chat, today, target, tt_sent, head, now)
    for x in todo:
        if x.get("tiktok_day") == today:
            x["tiktok_done"] = True
        if plan.ig_via(x) == "telegram":
            x["ig_done"] = True
    q["reminded"] = today
    q["reminded_at"] = now.isoformat()
    plan.save(q, now)


def tiktok_hints(cfg, n, target=None, today=None):
    """Во сколько ставить видео в TikTok (отложенная публикация): «поставь на завтра, 10.12 в 17:00 МСК»."""
    times = [t for t in (cfg.get("tiktok_post_times") or []) if t]
    if not times or n <= 0:
        return []
    label = plan.tz_label(cfg)
    when = ""
    if target is not None and target != today:
        when = "%s в " % tt_when(target, today)
    return ["поставь на %s%s %s" % (when, times[k % len(times)], label) for k in range(n)]


# ------------------------------------------------------------- TikTok: напоминать, пока не отметит

TT_DONE_RE = re.compile(r"^\s*(готово|готов[ао]?|поставил[аи]?|запланировал[аи]?|выложил[аи]?|сделал[аи]?|done)"
                        r"\s*[.!✅👍]*\s*$", re.I)


def tt_target(cfg, today):
    """На какой день ставить видео: по умолчанию на завтра — тогда на это есть целые сутки."""
    return today + dt.timedelta(days=1) if str(cfg.get("tiktok_post_day", "next")).lower() != "same" else today


def tt_when(target, today=None):
    if today is not None and target == today:
        return "сегодня"
    if today is not None and target == today + dt.timedelta(days=1):
        return "завтра, %s" % target.strftime("%d.%m")
    return target.strftime("%d.%m")


def tt_slots(cfg, target):
    """Времена публикаций TikTok на день target (в часовом поясе подсказок, МСК)."""
    tz = plan.ig_tz(cfg)
    out = []
    for t in (cfg.get("tiktok_post_times") or []):
        if t:
            h, m = plan.hm(t, "17:00")
            out.append(dt.datetime(target.year, target.month, target.day, h, m, tzinfo=tz))
    return sorted(out) or [dt.datetime(target.year, target.month, target.day, 21, 0, tzinfo=tz)]


def tt_deadline(cfg, target):
    """После этого напоминать бессмысленно: день публикаций прошёл."""
    return max(tt_slots(cfg, target)[-1] + dt.timedelta(hours=1),
               dt.datetime(target.year, target.month, target.day, 23, 30, tzinfo=plan.ig_tz(cfg)))


def tt_nag_every(cfg):
    try:
        return dt.timedelta(minutes=max(15, int(cfg.get("tiktok_nag_minutes", 60))))
    except Exception:
        return dt.timedelta(minutes=60)


def tt_snooze(cfg):
    try:
        return dt.timedelta(hours=max(1, float(cfg.get("tiktok_snooze_hours", 3))))
    except Exception:
        return dt.timedelta(hours=3)


def tt_quiet_end(cfg, at):
    """Если момент at попадает в «тихие часы» (по умолчанию 23:00–09:00 по твоему времени) — их конец, иначе None."""
    spec = str(cfg.get("tiktok_quiet", "23:00-09:00") or "")
    if "-" not in spec:
        return None
    a, b = [dt.time(*plan.hm(s.strip(), "00:00")) for s in spec.split("-", 1)]
    loc = at.astimezone(plan.my_tz(cfg))
    t = loc.time()
    inside = (a <= t or t < b) if a > b else (a <= t < b)
    if not inside:
        return None
    end = loc.replace(hour=b.hour, minute=b.minute, second=0, microsecond=0)
    if end <= loc:
        end += dt.timedelta(days=1)
    return end.astimezone(dt.timezone.utc)


def tt_keyboard(cfg, w):
    rows = [[{"text": "✅ %s" % pname(cfg, k), "callback_data": ("tt|%s|%s" % (w["id"], k))[:64]}
             for k in w["projects"]]]
    rows.append([{"text": "⏰ Напомни через %d ч" % round(tt_snooze(cfg).total_seconds() / 3600),
                  "callback_data": "tt|%s|snooze" % w["id"]}])
    return {"inline_keyboard": rows}


def tt_names(cfg, w):
    return ", ".join(pname(cfg, k) for k in w["projects"])


def tt_first_left(cfg, w, now):
    """«первое — в 17:00 МСК, через 5 ч» или «время 17:00 МСК уже прошло — …»."""
    target = dt.date.fromisoformat(w["day"])
    slots = tt_slots(cfg, target)
    label = plan.tz_label(cfg)
    ahead = [s for s in slots if s > now + dt.timedelta(minutes=15)]
    if not ahead:
        return "все времена на этот день уже прошли — поставь на ближайшее свободное время"
    first = ahead[0]
    hours = (first - now).total_seconds() / 3600
    left = ("через %d ч" % round(hours)) if hours >= 1 else ("через %d мин" % max(15, round(hours * 60)))
    if first == slots[0]:
        return "первое — в %s %s, %s" % (first.strftime("%H:%M"), label, left)
    return "%s %s уже прошло — ставь начиная с %s %s (%s)" % (slots[0].strftime("%H:%M"), label,
                                                             first.strftime("%H:%M"), label, left)


def tt_open(cfg, q, chat, src_day, target, keys, head, now):
    """После подборки: кнопки «✅ поставил» и ожидание отметки."""
    w = {"id": src_day, "day": target.isoformat(), "projects": list(keys), "head": head, "btn": None,
         "nag_msg": None, "nags": 0, "next": (now + tt_nag_every(cfg)).isoformat()}
    waits = [x for x in q.get("tt_wait") or [] if x["id"] != src_day]
    text = ("👆 Поставь эти видео в TikTok Studio на %s (время — под каждым видео) и отметь здесь. "
            "Пока не отметишь — буду напоминать." % tt_when(target, dt.date.fromisoformat(src_day)))
    try:
        w["btn"] = tg("sendMessage", {"chat_id": chat, "text": text, "reply_markup": tt_keyboard(cfg, w)}).get("message_id")
    except TgError as e:
        log("! кнопки TikTok: %s" % e)
    waits.append(w)
    q["tt_wait"] = waits


def upfirst(text):
    return text[:1].upper() + text[1:]


def tt_pending_line(cfg, q, now):
    """Строка в вечернюю подборку: прошлые видео ещё не отмечены."""
    out = []
    today = plan.today_local(cfg, now)
    for w in q.get("tt_wait") or []:
        if w["projects"]:
            out.append("⚠️ Ещё не отмечены видео на %s: %s — %s." % (
                tt_when(dt.date.fromisoformat(w["day"]), today), esc(tt_names(cfg, w)), tt_first_left(cfg, w, now)))
    return "\n".join(out)


def tt_mark(q, src_day, key, field):
    st = q.setdefault("stats", {}).setdefault(src_day, {}).setdefault(key, {})
    st[field] = 1


def tt_edit(chat, mid, text, kb=None):
    if not mid:
        return
    p = {"chat_id": chat, "message_id": mid, "text": text}
    if kb:
        p["reply_markup"] = kb
    try:
        tg("editMessageText", p)
    except TgError as e:
        if "not modified" not in str(e):
            log("! правка сообщения TikTok: %s" % e)


def tt_close(cfg, chat, w, text):
    """Ожидание закрыто: кнопки убрать, напоминание заменить итогом."""
    tt_edit(chat, w.get("btn"), text)
    if w.get("nag_msg") and w.get("nag_msg") != w.get("btn"):
        tt_edit(chat, w.get("nag_msg"), text)


def tt_confirm(cfg, q, w, key, chat):
    """Отметка «поставил» по одному аккаунту (key) или по всем (None). -> текст ответа."""
    keys = [k for k in w["projects"] if key is None or k == key]
    for k in keys:
        w["projects"].remove(k)
        tt_mark(q, w["id"], k, "tt_ok")
    today = plan.today_local(cfg, utcnow())
    when = tt_when(dt.date.fromisoformat(w["day"]), today)
    if not w["projects"]:
        q["tt_wait"] = [x for x in q.get("tt_wait") or [] if x is not w]
        tt_close(cfg, chat, w, "✅ TikTok на %s поставлен. Спасибо!" % when)
        return "✅ Отметил: TikTok на %s поставлен" % when
    text = "✅ %s — отмечено. Осталось: %s." % (", ".join(pname(cfg, k) for k in keys), tt_names(cfg, w))
    tt_edit(chat, w.get("btn"), text, tt_keyboard(cfg, w))
    if w.get("nag_msg") and w.get("nag_msg") != w.get("btn"):
        tt_edit(chat, w.get("nag_msg"), text, tt_keyboard(cfg, w))
    return text


def tt_pick(it, data):
    """Кнопки под подборкой TikTok: «✅ аккаунт» и «⏰ напомни позже»."""
    cfg = settings()
    q = plan.load()
    now = utcnow()
    wid = data[1] if len(data) > 1 else ""
    what = data[2] if len(data) > 2 else ""
    w = next((x for x in q.get("tt_wait") or [] if x["id"] == wid), None)
    if not w:
        answer_cb(it, "Уже отмечено ✓")
        try:
            tg("editMessageReplyMarkup", {"chat_id": it.chat, "message_id": it.msg.get("message_id"),
                                          "reply_markup": {"inline_keyboard": []}})
        except TgError:
            pass
        return
    if what == "snooze":
        at = now + tt_snooze(cfg)
        at = tt_quiet_end(cfg, at) or at
        w["next"] = at.isoformat()
        plan.save(q, now)
        answer_cb(it, "Напомню в %s" % at.astimezone(plan.my_tz(cfg)).strftime("%H:%M"))
        tt_edit(it.chat, it.msg.get("message_id"), "⏰ Хорошо, напомню в %s. Видео для TikTok на %s: %s." % (
            at.astimezone(plan.my_tz(cfg)).strftime("%H:%M"),
            tt_when(dt.date.fromisoformat(w["day"]), plan.today_local(cfg, now)), tt_names(cfg, w)),
            tt_keyboard(cfg, w))
        return
    if what not in w["projects"]:
        answer_cb(it, "Уже отмечено ✓")
        return
    answer_cb(it, tt_confirm(cfg, q, w, what, it.chat))
    plan.save(q, now)


def tt_text_done(it):
    """Сообщение «готово» — отметить все ждущие подборки. -> True, если было что отмечать."""
    cfg = settings()
    q = plan.load()
    waits = [w for w in q.get("tt_wait") or [] if w["projects"]]
    if not waits:
        return False
    answers = [tt_confirm(cfg, q, w, None, it.chat) for w in list(waits)]
    plan.save(q, utcnow())
    say(it.chat, "\n".join(answers))
    return True


def tt_nag(now=None):
    """Раз в час (кроме тихих часов) напоминает про неотмеченные видео для TikTok.
    Когда день публикаций прошёл — закрывает ожидание и считает день пропущенным."""
    q = plan.load()
    waits = q.get("tt_wait") or []
    if not waits:
        return
    cfg = settings()
    now = now or utcnow()
    chat = q.get("chat")
    today = plan.today_local(cfg, now)
    changed = False
    for w in list(waits):
        target = dt.date.fromisoformat(w["day"])
        if not w["projects"]:
            waits.remove(w)
            changed = True
            continue
        if now >= tt_deadline(cfg, target):
            waits.remove(w)
            changed = True
            for k in w["projects"]:
                tt_mark(q, w["id"], k, "tt_miss")
            text = "⌛ Видео для TikTok на %s так и не отмечены (%s) — день в TikTok пропущен. Учту в отчёте." % (
                target.strftime("%d.%m"), tt_names(cfg, w))
            tt_close(cfg, chat, w, text)
            continue
        if now < dt.datetime.fromisoformat(w["next"]):
            continue
        quiet = tt_quiet_end(cfg, now)
        if quiet:
            w["next"] = quiet.isoformat()
            changed = True
            continue
        text = "⏰ Видео для TikTok на %s ещё не поставлены: %s. %s.\nПодборка выше ↑ — поставь в TikTok Studio и нажми ✅." % (
            tt_when(target, today), tt_names(cfg, w), upfirst(tt_first_left(cfg, w, now)))
        if chat:
            if w.get("nag_msg"):
                try:
                    tg("deleteMessage", {"chat_id": chat, "message_id": w["nag_msg"]})
                except TgError:
                    pass
            p = {"chat_id": chat, "text": text, "reply_markup": tt_keyboard(cfg, w)}
            if w.get("head"):
                p["reply_parameters"] = {"message_id": w["head"], "allow_sending_without_reply": True}
            try:
                w["nag_msg"] = tg("sendMessage", p).get("message_id")
            except TgError as e:
                log("! напоминание TikTok: %s" % e)
        w["nags"] = w.get("nags", 0) + 1
        w["next"] = (now + tt_nag_every(cfg)).isoformat()
        changed = True
    if changed:
        q["tt_wait"] = waits
        plan.save(q, now)


def tt_wake(cfg, q):
    """Когда будильнику разбудить бота ради напоминаний TikTok."""
    out = []
    for w in q.get("tt_wait") or []:
        try:
            out.append(min(dt.datetime.fromisoformat(w["next"]), tt_deadline(cfg, dt.date.fromisoformat(w["day"]))))
        except Exception:
            pass
    return out


def send_clip(chat, x, cap):
    """Видео клипа в чат: по file_id, а если его нет — из хранилища."""
    if x.get("file_id"):
        for method, field in (("sendVideo", "video"), ("sendDocument", "document")):
            try:
                tg(method, {"chat_id": chat, field: x["file_id"], "caption": cap, "parse_mode": "HTML"})
                return True
            except TgError as e:
                log("! %s: %s" % (method, e))
    if x.get("asset"):
        jdir = os.path.join(JOBS, "send-%s" % x["id"])
        os.makedirs(jdir, exist_ok=True)
        try:
            path = storage.get(x["asset"], os.path.join(jdir, "clip.mp4"))
            msg = tg("sendVideo", {"chat_id": chat, "caption": cap, "parse_mode": "HTML", "supports_streaming": "true"},
                     files={"video": path}, timeout=300)
            x["file_id"] = sent_file_id(msg)
            return True
        except (TgError, storage.StorageError) as e:
            log("! видео из хранилища: %s" % e)
        finally:
            shutil.rmtree(jdir, ignore_errors=True)
    say(chat, "⚠️ Не смог прислать видео: %s" % re.sub(r"</?(code|b)>", "", cap))
    return False


def sweep(now=None):
    """Раз в сутки: удаляет из хранилища ролики, которые уже не нужны."""
    q = plan.load()
    now = now or utcnow()
    try:
        last = dt.datetime.fromisoformat(q.get("swept"))
    except Exception:
        last = None
    if last and now - last < dt.timedelta(hours=20):
        return
    keep = {(x.get("asset") or {}).get("id") for x in q["items"] if x.get("asset")}
    try:
        storage.sweep(keep, older_than_days=2)
    except storage.StorageError as e:
        log("! уборка: %s" % e)
    q["swept"] = now.isoformat()
    plan.save(q, now)


def week_report(q, cfg, now):
    lib = library.load()
    today = plan.today_local(cfg, now)
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(7)]
    lines = ["📊 <b>Неделя</b>"]
    for key, pc in plan.projects(cfg).items():
        ok = fail = tt = tt_ok = tt_miss = 0
        for d in days:
            st = (q.get("stats", {}).get(d) or {}).get(key) or {}
            ok += st.get("ig_ok", 0)
            fail += st.get("ig_fail", 0)
            tt += st.get("tt", 0)
            tt_ok += st.get("tt_ok", 0)
            tt_miss += st.get("tt_miss", 0)
        tt_line = ("TikTok поставлено %d из %d дней%s" % (tt_ok, tt_ok + tt_miss, " ⚠️" if tt_miss else " ✅")) \
            if tt_ok + tt_miss else "TikTok отправил %d" % tt
        ls = library.stats(lib, key)
        aid, state = ig_account(cfg, key)
        ig = ("Instagram %d ✅%s" % (ok, (" · не вышло %d" % fail) if fail else "")) if state in ("ok", "unknown") \
            else ("Instagram ⚠️ нужно переподключить" if state == "broken" else "Instagram не подключён")
        fresh = ("новинок в очереди %d" % ls["fresh"]) if ls["fresh"] else "новинок нет — крутятся по кругу"
        lines.append("▪️ %s: %s · %s\n   Библиотека: %d %s, %s" % (
            esc(pc.get("name") or key), ig, tt_line, ls["total"], plural(ls["total"], "трек", "трека", "треков"), fresh))
        rep_ = insights.report(lib, key, pc.get("name") or key, now, days=7)
        if rep_:
            lines.append("   " + rep_.replace("\n", "\n   "))
    lines.append("Новые треки присылай, когда будут, — встанут в очередь сами. Статистика в любой момент — /stats")
    return "\n".join(lines)


def stats_text(cfg, now, days=7):
    lib = library.load()
    out = ["📊 <b>Статистика Instagram за %d дней</b>" % days]
    for key, pc in plan.projects(cfg).items():
        r = insights.report(lib, key, pc.get("name") or key, now, days=days)
        out.append("\n▪️ <b>%s</b>\n%s" % (esc(pc.get("name") or key), r or "пока нет цифр — ролики должны "
                                                                          "провисеть хотя бы сутки"))
    if lib.get("stats_synced"):
        at = dt.datetime.fromisoformat(lib["stats_synced"]).astimezone(plan.my_tz(cfg))
        out.append("\nЦифры из Zernio на %s %s." % (plan.day_label(at.date()), at.strftime("%H:%M")))
    return "\n".join(out)


def overview(cfg, now):
    """/plan — что выйдет сегодня и завтра и что в очереди."""
    q, lib = plan.load(), library.load()
    today = plan.today_local(cfg, now)
    out = ["🗓 Автопилот"]
    for key, pc in plan.projects(cfg).items():
        out.append("\n▪️ %s" % (pc.get("name") or key))
        if not library.active(lib, key):
            out.append("в библиотеке нет треков — пришли хотя бы один")
            continue
        for d, label in ((today, "сегодня"), (today + dt.timedelta(days=1), "завтра")):
            s = get_slot(q, key, d.isoformat())
            names = ", ".join("«%s»" % (library.find(lib, x) or {}).get("title", "?") for x in slot_tracks(s)) if s else ""
            if s and s.get("status") == "built":
                out.append("• %s (%s): %s — собрано ✅" % (label, plan.day_label(d), names))
            elif d > today:
                b = plan.build_at(cfg, d)
                out.append("• %s (%s): соберу %s в %s" % (label, plan.day_label(d),
                                                       "сегодня" if b.date() == today else plan.day_label(b.date()),
                                                       b.strftime("%H:%M")))
            else:
                out.append("• %s: клипов нет" % label)
        fresh = library.fresh_queue(lib, key, planned_ids(q, key, today.isoformat()))
        if fresh:
            out.append("• Новинки в очереди: %s" % ", ".join("«%s»" % t["title"] for t in fresh[:8]))
        ls = library.stats(lib, key)
        aid, state = ig_account(cfg, key)
        out.append("• Библиотека: %d из %d · Instagram: %s · TikTok: видео вечером в %s" % (
            ls["total"], lib_max(pc),
            {"ok": "сам", "unknown": "сам", "missing": "не подключён", "off": "выключен",
             "nokey": "нет ключа Zernio", "broken": "⚠️ нужно переподключить в Zernio"}.get(state, state), pc.get("tiktok_time") or cfg.get("tiktok_time")))
    return "\n".join(out)


def library_text(cfg):
    lib = library.load()
    out = ["📚 Библиотека"]
    for key, pc in plan.projects(cfg).items():
        ts = sorted(library.active(lib, key), key=lambda t: (t["uses"][-1] if t["uses"] else "", t.get("added") or ""))
        out.append("\n▪️ %s — %d из %d" % (pc.get("name") or key, len(ts), lib_max(pc)))
        for t in ts[:40]:
            n = len(t["uses"])
            out.append("• «%s» — %s" % (t["title"], ("выходил %d %s, последний %s" % (
                n, plural(n, "раз", "раза", "раз"), plan.day_label(dt.date.fromisoformat(t["uses"][-1])))) if n else "новинка"))
    out.append("\nУбрать трек — ответь на сообщение с ним словом: отмена")
    return "\n".join(out)


def add_background(it):
    """Видео — фон. Аккаунт: из подписи («валгари»), из выбора последних 15 минут или кнопкой."""
    f = it.file
    size = f.get("file_size") or 0
    if size > TG_DOWNLOAD_LIMIT:
        say(it.chat, "Видео больше 20 МБ — бот не сможет его скачать. "
                     "Отправь его как обычное видео (не файлом) или покороче.")
        return
    cfg = settings()
    q = plan.load()
    name = (f.get("file_name") or "bg.mp4").lower()
    bg = {"file_id": f["file_id"], "file_unique_id": f.get("file_unique_id"),
          "ext": os.path.splitext(name)[1] or ".mp4", "added": it.date}
    key, _ = split_project_word(cfg, it.caption or "")
    mode = q.get("bg_mode") or {}
    if not key and mode.get("until") and dt.datetime.fromisoformat(mode["until"]) > utcnow():
        key = mode.get("project")
    if len(plan.projects(cfg)) == 1:
        key = next(iter(plan.projects(cfg)))
    if key:
        q["bg_mode"] = {"project": key, "until": (utcnow() + dt.timedelta(minutes=15)).isoformat()}
        plan.save(q)
        say(it.chat, store_backgrounds(cfg, key, [bg]))
        return
    pend = q.setdefault("bg_pending", [])
    if not any(b.get("file_unique_id") == bg["file_unique_id"] for b in pend):
        pend.append(bg)
    text = "🎞 %d %s для фона — для какого аккаунта?" % (len(pend), plural(len(pend), "видео", "видео", "видео"))
    kb = {"inline_keyboard": [[{"text": pc.get("name") or k, "callback_data": "bg|%s" % k}
                               for k, pc in plan.projects(cfg).items()]]}
    try:
        if q.get("bg_prompt"):
            tg("editMessageText", {"chat_id": it.chat, "message_id": q["bg_prompt"], "text": text, "reply_markup": kb})
        else:
            raise TgError("нет вопроса")
    except TgError:
        try:
            q["bg_prompt"] = tg("sendMessage", {"chat_id": it.chat, "text": text, "reply_markup": kb}).get("message_id")
        except TgError as e:
            log("! фон: %s" % e)
    plan.save(q)


def pin_add(it, urls):
    """Ссылки на пины с видео — в очередь на скачивание; аккаунт из текста, из последних 15 минут или кнопкой."""
    cfg = settings()
    q = plan.load()
    rest = pinbg.rest_text(it.text)
    key = project_alias(cfg, rest) if rest else None
    if not key and rest:
        key = split_project_word(cfg, rest)[0]
    mode = q.get("bg_mode") or {}
    if not key and mode.get("until") and dt.datetime.fromisoformat(mode["until"]) > utcnow():
        key = mode.get("project")
    if len(plan.projects(cfg)) == 1:
        key = next(iter(plan.projects(cfg)))
    if key:
        jobs = q.setdefault("pin_jobs", [])
        for u in urls:
            if not any(j["url"] == u for j in jobs):
                jobs.append({"url": u, "key": key, "chat": it.chat})
        q["bg_mode"] = {"project": key, "until": (utcnow() + dt.timedelta(minutes=15)).isoformat()}
        plan.save(q)
        say(it.chat, "📌 %d %s из Pinterest для %s — скачаю и добавлю в фоны в ближайшие минуты."
            % (len(urls), plural(len(urls), "ссылка", "ссылки", "ссылок"), plan.pname(cfg, key) or key))
        return
    pend = q.setdefault("pin_pending", [])
    for u in urls:
        if u not in pend:
            pend.append(u)
    text = "📌 %d %s из Pinterest — для какого аккаунта фоны?" % (
        len(pend), plural(len(pend), "ссылка", "ссылки", "ссылок"))
    kb = {"inline_keyboard": [[{"text": pc.get("name") or k, "callback_data": "pin|%s" % k}
                               for k, pc in plan.projects(cfg).items()]]}
    try:
        if q.get("pin_prompt"):
            tg("editMessageText", {"chat_id": it.chat, "message_id": q["pin_prompt"], "text": text, "reply_markup": kb})
        else:
            raise TgError("нет вопроса")
    except TgError:
        try:
            q["pin_prompt"] = tg("sendMessage", {"chat_id": it.chat, "text": text, "reply_markup": kb}).get("message_id")
        except TgError as e:
            log("! pinterest: %s" % e)
    plan.save(q)


def pick_pin(it, data):
    cfg = settings()
    key = data[1] if len(data) > 1 and data[1] in plan.projects(cfg) else None
    q = plan.load()
    pend = q.pop("pin_pending", [])
    q.pop("pin_prompt", None)
    if not key or not pend:
        answer_cb(it, "Эти ссылки уже разобраны")
        plan.save(q)
        return
    jobs = q.setdefault("pin_jobs", [])
    for u in pend:
        if not any(j["url"] == u for j in jobs):
            jobs.append({"url": u, "key": key, "chat": it.chat})
    q["bg_mode"] = {"project": key, "until": (utcnow() + dt.timedelta(minutes=15)).isoformat()}
    plan.save(q)
    answer_cb(it, "%s ✓" % pname(cfg, key))
    text = "📌 %d %s для %s — скачаю и добавлю в фоны в ближайшие минуты." % (
        len(pend), plural(len(pend), "ссылка", "ссылки", "ссылок"), pname(cfg, key))
    try:
        tg("editMessageText", {"chat_id": it.chat, "message_id": it.msg.get("message_id"), "text": text})
    except TgError:
        say(it.chat, text)


def pin_run():
    """Большой запуск: скачать пины, сжать, отправить в чат (так у Telegram появляется file_id) и добавить в фоны."""
    q = plan.load()
    jobs = list(q.get("pin_jobs") or [])
    if not jobs:
        return
    cfg = settings()
    wd = os.path.join(JOBS, "pin")
    for job in jobs:
        chat = job.get("chat")
        name = plan.pname(cfg, job["key"]) or job["key"]
        text = None
        try:
            src = pinbg.download(job["url"], wd)
            out = pinbg.normalize(src, os.path.join(wd, "bg.mp4"))
            msg = tg("sendVideo", {"chat_id": chat, "caption": "📌 Фон из Pinterest для %s" % name,
                                   "supports_streaming": "true"}, files={"video": out}, timeout=300)
            v = msg.get("video") or msg.get("animation") or msg.get("document") or {}
            if not v.get("file_id"):
                raise TgError("Telegram не вернул видео")
            bg = {"file_id": v["file_id"], "file_unique_id": v.get("file_unique_id") or v["file_id"], "ext": ".mp4",
                  "added": int(time.time()), "src": job["url"]}
            text = store_backgrounds(cfg, job["key"], [bg])
            try:
                tg("editMessageCaption", {"chat_id": chat, "message_id": msg.get("message_id"),
                                          "caption": "📌 Pinterest → " + text})
                text = None
            except TgError:
                pass
        except pinbg.PinError as e:
            text = "⚠️ Pinterest: %s\n%s" % (e, job["url"])
        except TgError as e:
            text = "⚠️ Не смог прислать видео из Pinterest (%s): %s" % (e, job["url"])
        except Exception as e:
            traceback.print_exc()
            text = "⚠️ Не смог взять фон из Pinterest (%s): %s" % (type(e).__name__, job["url"])
        finally:
            q = plan.load()
            q["pin_jobs"] = [j for j in q.get("pin_jobs") or [] if j["url"] != job["url"]]
            plan.save(q)
        if text and chat:
            say(chat, text)
    shutil.rmtree(wd, ignore_errors=True)


def store_backgrounds(cfg, key, new):
    """Добавляет фоны аккаунту, держит не больше bg_max (уходят самые старые). -> текст ответа."""
    data = bg_store()
    data.pop("_reset", None)
    bgs = [b for b in (data.get(key) or []) if isinstance(b, dict)]
    added = dup = dropped = 0
    for bg in new:
        if any(b.get("file_unique_id") == bg.get("file_unique_id") for b in bgs):
            dup += 1
            continue
        bgs.append(bg)
        added += 1
    cap = bg_max(cfg)
    while len(bgs) > cap:
        bgs.remove(min(bgs, key=lambda b: b.get("added") or 0))
        dropped += 1
    data[key] = bgs
    save_backgrounds(data)
    name = plan.pname(cfg, key) or key
    if not added:
        return "Этот фон у %s уже есть (%d из %d)." % (name, len(bgs), cap)
    text = "Фон%s для %s добавлен%s ✅ (%d из %d)" % ("ы" if added > 1 else "", name, "ы" if added > 1 else "",
                                                    len(bgs), cap)
    if dropped:
        text += " — библиотека полная, самые старые убрал"
    elif len(bgs) < cap:
        text += ", можно ещё %d" % (cap - len(bgs))
    return text


def bg_max(cfg):
    return max(1, int(cfg.get("bg_max", 20)))


def mark_bgs_used(project, ids):
    data = bg_store()
    stamp = int(time.time())
    for b in data.get(project) or []:
        if isinstance(b, dict) and b.get("file_unique_id") in ids:
            b["used"] = stamp
    save_backgrounds(data)


def pick_backgrounds(bgs, k):
    """k фонов для сборки: сначала те, что дольше всех не попадали в клипы (все фоны идут по кругу)."""
    order = sorted(bgs, key=lambda b: (b.get("used") or 0, random.random()))
    return order[:k]


def command(it):
    parts = it.text.split()
    cmd = parts[0].split("@")[0].lower()
    cfg = settings()
    if cmd in ("/bg", "/фоны"):
        lines = ["🎞 Фоны:"]
        for k, pc in plan.projects(cfg).items():
            n = len(bgs_of(k))
            lines.append("▪️ %s — %d из %d%s" % (pc.get("name") or k, n, bg_max(cfg),
                                                (", можно ещё %d" % (bg_max(cfg) - n)) if n < bg_max(cfg) else ""))
        lines.append("Новый фон — пришли видео с подписью-аккаунтом (например: валгари). "
                     "Несколько подряд можно без подписи — бот спросит один раз.")
        say(it.chat, "\n".join(lines))
    elif cmd in ("/clearbg",):
        key = project_alias(cfg, " ".join(parts[1:])) if len(parts) > 1 else None
        data = bg_store()
        if key:
            data[key] = []
        else:
            data = {}
        save_backgrounds(data)
        say(it.chat, "Фоны %s удалены. Пришли новые видео." % (("для " + plan.pname(cfg, key)) if key else "всех аккаунтов"))
    elif cmd in ("/stats", "/статистика"):
        say(it.chat, stats_text(cfg, utcnow(), days=7), html=True)
    elif cmd in ("/plan", "/план", "/week", "/неделя", "/status", "/статус", "/schedule"):
        say(it.chat, overview(cfg, utcnow()) if autopilot(cfg) else plan.overview(plan.load(), cfg, utcnow()))
    elif cmd in ("/radar", "/радар"):
        radar_command(it, parts[1:], cfg)
    elif cmd in ("/vk", "/вк"):
        vk_start(it)
    elif cmd in ("/library", "/библиотека", "/lib"):
        say(it.chat, library_text(cfg)[:4000])
    elif cmd in ("/clearday",) and len(parts) > 1:
        q = plan.load()
        hit = [x for x in q["items"] if x.get("tiktok_day") == parts[1] or (x.get("instagram_at") or "")[:10] == parts[1]]
        n, notes = plan.cancel_items(q, hit, on_remove=drop_asset)
        plan.save(q)
        say(it.chat, "Убрал клипы на %s: %d. %s" % (parts[1], n, " ".join(notes)))
    elif cmd in ("/clearplan",):
        q = plan.load()
        n, _ = plan.cancel_items(q, list(q["items"]), on_remove=drop_asset)
        plan.save(q)
        say(it.chat, "Расписание очищено (%d %s). Библиотека осталась — завтра автопилот соберёт новые клипы."
            % (n, plural(n, "клип", "клипа", "клипов")))
    else:
        say(it.chat, HELP)


# ------------------------------------------------------------- ВКонтакте: подключение

def vk_client(cfg):
    return str((cfg.get("vk") or {}).get("client_id") or "")


def vk_start(it):
    """/vk — ссылка для входа в ВК."""
    cfg = settings()
    cid = vk_client(cfg)
    if not cid:
        say(it.chat, "Не задан номер приложения VK ID: в settings.json нужен блок \"vk\": {\"client_id\": …}.")
        return
    q = plan.load()
    state = vk.new_state()
    q["vk_auth"] = {"state": state, "at": utcnow().isoformat()}
    plan.save(q)
    try:
        tg("sendMessage", {"chat_id": it.chat, "disable_web_page_preview": True, "text": (
            "🔗 Подключаем ВКонтакте\n\n"
            "1) Открой ссылку и войди в ВК тем аккаунтом, который админ в сообществах «Все подряд» и WVLGARI. "
            "Нажми «Разрешить».\n"
            "2) Откроется почти пустая страница ВК (может быть предупреждение «не копируйте адрес» — "
            "это про чужие сайты, бот твой). Скопируй адрес этой страницы целиком — он начинается с "
            "https://oauth.vk.com/blank.html?code= — и пришли его сюда в течение 10 минут.\n\n" + vk.link(cid, state))})
    except TgError as e:
        log("! /vk: %s" % e)


def vk_finish(it):
    """Пришёл адрес blank.html?code=… — обменять на токены, проверить права и сообщества."""
    cfg = settings()
    q = plan.load()
    now = utcnow()
    try:                                   # в сообщении одноразовый код — убираем его из чата
        tg("deleteMessage", {"chat_id": it.chat, "message_id": it.msg.get("message_id")})
    except TgError:
        pass
    data = vk.parse_redirect(it.text)
    pend = q.get("vk_auth") or {}
    if not data:
        say(it.chat, "Не нашёл в ссылке код. Пришли адрес страницы целиком — он начинается с "
                     "https://oauth.vk.com/blank.html?code=")
        return
    if not pend or data.get("state") != pend.get("state"):
        say(it.chat, "Эта ссылка от старого входа. Отправь /vk и войди по новой ссылке.")
        return
    cid = vk_client(cfg)
    try:
        j = vk.exchange(cid, data["code"], data["state"], data.get("device_id", ""))
    except vk.VkError as e:
        say(it.chat, "⚠️ ВКонтакте не подключился: %s\nПопробуй ещё раз: /vk" % e)
        return
    token = j["access_token"]
    rec = {"t": vk.store(j, data.get("device_id", "")), "user_id": j.get("user_id"),
           "scope": sorted(set((j.get("scope") or "").replace(",", " ").split())),
           "since": now.isoformat(), "refreshed": now.isoformat()}
    lines = ["✅ ВКонтакте подключён."]
    try:                                   # сразу проверяем, что вход продлевается
        token, rec["t"], _ = vk.refresh(cid, rec["t"])
    except vk.VkError as e:
        lines.append("⚠️ Вход не продлевается: %s. Через час он перестанет работать — напиши Claude." % e)
    groups, gerr = [], ""
    try:
        groups = vk.admin_groups(token)
    except vk.VkError as e:
        gerr = str(e)
    match = vk.match_groups(groups, plan.projects(cfg))
    rec["groups"] = {k: {"id": g["id"], "name": g["name"]} for k, g in match.items()}
    for k, pc in plan.projects(cfg).items():
        g = rec["groups"].get(k)
        if not g:
            lines.append("▪️ %s → сообщество не нашёл (ты в нём администратор?)" % (pc.get("name") or k))
            continue
        try:
            vk.api("video.get", token, owner_id=-g["id"], count=1)
            ok = "видео загружать можно ✅"
        except vk.VkError as e:
            ok = "⚠️ к видео доступа нет (%s)" % e
            g["no_video"] = True
        lines.append("▪️ %s → «%s» (vk.com/club%d): %s" % (pc.get("name") or k, g["name"], g["id"], ok))
    if gerr:
        lines.append("⚠️ Не получил список сообществ: %s" % gerr)
    elif len(match) < len(plan.projects(cfg)) and groups:
        lines.append("Сообщества, где ты админ: " + ", ".join("«%s»" % g["name"] for g in groups[:10]))
    if rec["scope"]:
        missing = [s for s in ("video", "wall", "groups") if s not in rec["scope"]]
        if missing:
            lines.append("⚠️ ВК не дал права: %s." % ", ".join(missing))
    q["vk"] = rec
    q.pop("vk_auth", None)
    plan.save(q, now)
    lines.append("Дальше Claude включит публикацию клипов.")
    say(it.chat, "\n".join(lines))


def vk_keepalive(now=None):
    """Раз в сутки продлевает вход в ВК (токен входа меняется при каждом продлении)."""
    q = plan.load()
    rec = q.get("vk")
    if not rec or rec.get("broken"):
        return
    now = now or utcnow()
    try:
        last = dt.datetime.fromisoformat(rec.get("refreshed") or rec["since"])
    except Exception:
        last = now - dt.timedelta(days=2)
    if now - last < dt.timedelta(hours=20):
        return
    try:
        _, rec["t"], _ = vk.refresh(vk_client(settings()), rec["t"])
        rec["refreshed"] = now.isoformat()
    except vk.VkError as e:
        log("! ВК: %s" % e)
        if e.code or "TG_TOKEN" in str(e):         # ВК отказал (а не просто не ответил)
            rec["broken"] = now.isoformat()
            if q.get("chat"):
                say(q["chat"], "⚠️ ВКонтакте отключился: %s\nПодключи заново: /vk" % e)
        else:
            return
    plan.save(q, now)


# ------------------------------------------------------------- main loop

def process(mode):
    """mode='poll': обработать лёгкое, вернуть True при первом треке.
    mode='run': обработать всё."""
    try:
        updates = tg("getUpdates", {"timeout": 0, "allowed_updates": ["message", "callback_query"]})
    except TgError as e:
        log("! Telegram недоступен: %s" % e)
        return False
    items = [Item(u) for u in updates]
    log("обновлений: %d" % len(items))
    now = time.time()
    consumed = set()
    cfg = stt = None
    for i, it in enumerate(items):
        if it.uid in consumed or it.kind == "skip":
            confirm(it.uid)
            continue
        if not it.allowed():
            if it.chat and it.kind != "pick":
                say(it.chat, "Это личный бот.")
            confirm(it.uid)
            continue
        if it.kind == "pick":
            do_pick(it)
            confirm(it.uid)
            continue
        if it.kind == "text" and it.reply_id:
            if cfg is None:
                cfg = settings()
            key = project_alias(cfg, it.text)
            if key:
                do_reproject(it, key, cfg)
                confirm(it.uid)
                continue
        if it.kind == "audio":
            if cfg is None:
                cfg = settings()
            flag, only, cap_text = split_post_flag(it.caption)
            now_flag, cap_text = split_now_flag(cap_text)
            pkey, cap_text = split_project_word(cfg, cap_text)
            count, phrase, lyrics = parse_caption(cap_text)
            pair = None
            if not split_hint_line(lyrics)[1]:
                pair = nearby(items, i, "text", consumed)
                if pair is None and phrase is None and now - it.date < DEFER_SEC \
                        and not active_lyrics(plan.load())[0]:
                    log("трек без текста — подождём следующего запуска")
                    return False
                if pair is not None:
                    f2, o2, pair_text = split_post_flag(pair.text)
                    flag, only = flag or f2, only or o2
                    n2, pair_text = split_now_flag(pair_text)
                    k2, pair_text = split_project_word(cfg, pair_text)
                    pkey = pkey or k2
                    now_flag = now_flag or n2
                    c2, p2, lyrics = parse_caption(pair_text)
                    count = max(count, c2)
                    phrase = phrase or p2
            if cfg is None:
                cfg = settings()
            if autopilot(cfg):
                if pair is not None:
                    consumed.add(pair.uid)
                if not pkey:
                    pkey, lyrics = project_line(cfg, lyrics)
                if not lyrics.strip() and phrase is None and not active_lyrics(plan.load())[0]:
                    say(it.chat, "К треку нет текста. Пришли трек ещё раз, а текст припева — в подписи. "
                                 "Или сначала пришли весь текст песни отдельным сообщением и нажми «Припев».")
                else:
                    lib_track(it, lyrics, phrase, cfg, now_flag=now_flag, project=pkey)
                confirm(it.uid)
                continue
            if mode == "poll":
                return True
            if pair is not None:
                consumed.add(pair.uid)
            if not lyrics.strip() and phrase is None:
                say(it.chat, "К треку нет текста. Пришли трек ещё раз, а текст припева — в подписи. "
                             "Нужен клип без текста — напиши в подписи только таймкод, например 1:05.")
                confirm(it.uid)
                continue
            if stt is None:
                stt = make_stt(cfg)
            log("трек от %s, клипов: %d" % (it.user or it.user_id, count))
            do_job(it, lyrics, count, cfg, stt, phrase, autopost=(only or []) if flag else None)
            confirm(it.uid)
        elif it.kind == "text" and TT_DONE_RE.match(it.text) and tt_text_done(it):
            confirm(it.uid)
        elif it.kind == "text" and "blank.html" in it.text and "code" in it.text:
            vk_finish(it)
            confirm(it.uid)
        elif it.kind == "text" and pinbg.links(it.text):
            pin_add(it, pinbg.links(it.text))
            confirm(it.uid)
        elif it.kind == "text" and radar.parse_accounts(it.text):
            radar_add(it, radar.parse_accounts(it.text))
            confirm(it.uid)
        elif it.kind == "text":
            if nearby(items, i, "audio", consumed) is not None:
                continue            # это текст к треку — его заберёт трек
            if lyr.looks_like_lyrics(it.text):
                if now - it.date < DEFER_SEC and (split_part_times(it.text)[1]
                                                  or project_line(settings(), it.text)[0]):
                    return False    # текст с артистом/таймкодами — это к треку, ждём сам трек
                lyrics_menu(it)
                confirm(it.uid)
                continue
            if now - it.date < DEFER_SEC:
                return False        # вдруг трек ещё в пути
            say(it.chat, "Это похоже на текст. Пришли трек (mp3), а текст припева — в подписи к нему. /help")
            confirm(it.uid)
        elif it.kind == "post":
            do_post(it)
            confirm(it.uid)
        elif it.kind == "cancel":
            do_cancel(it)
            confirm(it.uid)
        elif it.kind == "video":
            add_background(it)
            confirm(it.uid)
        elif it.kind == "cmd":
            command(it)
            confirm(it.uid)
        else:
            confirm(it.uid)
    return False


# ------------------------------------------------------------- радар (Chartex)

def radar_hour(cfg):
    return int((cfg.get("radar") or {}).get("hour", 12))


def radar_due_at(cfg, now):
    """Когда радару пора сделать дневной проход (None — радар не нужен)."""
    st = radar.load(cfg)
    if not st["accounts"] or not radar.enabled():
        return None
    today = plan.today_local(cfg, now)
    day = today if st.get("day") != today.isoformat() else today + dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(radar_hour(cfg)), tzinfo=plan.my_tz(cfg))


def send_html(chat, text):
    """Длинный HTML-текст — частями по строкам, чтобы не порвать теги."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3900:
            say(chat, chunk, html=True)
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        say(chat, chunk, html=True)


def radar_check(now=None):
    """Раз в день: свежие ролики аккаунтов из радара; взлёты — сразу сообщением."""
    cfg = settings()
    now = now or utcnow()
    st = radar.load(cfg)
    if not st["accounts"]:
        return
    q = plan.load()
    if not radar.enabled():
        if alert(q, "radar-key", "📡 Радар ждёт ключи Chartex: в GitHub → Settings → Secrets and variables → Actions "
                                 "добавь секреты CHARTEX_APP_ID и CHARTEX_APP_TOKEN (они на chartex.com → API Dashboard).",
                 every_hours=48, now=now):
            plan.save(q, now)
        radar.save(st)
        return
    if clear_alert(q, "radar-key"):
        plan.save(q, now)
    today = plan.today_local(cfg, now)
    if st.get("day") == today.isoformat() or now.astimezone(plan.my_tz(cfg)).hour < radar_hour(cfg):
        radar.save(st)
        return
    weekly = today.weekday() == int(cfg.get("report_weekday", 6))
    hits = radar.daily(st, today, cfg, weekly=weekly)
    chat = q.get("chat")
    if hits and chat:
        send_html(chat, radar.alert_text(hits))
    st["alerted"] += [k for k, v, x in hits]
    if st.get("exhausted"):
        alert(q, "radar-402", "📡 Кончились запросы Chartex — радар на паузе. Пополнить можно на chartex.com → "
                              "API Dashboard, дальше бот продолжит сам.", every_hours=72, now=now)
    else:
        clear_alert(q, "radar-402")
        left = st.get("left")
        per_day = max(1, len(st["accounts"]))
        if left is not None and left < per_day * 14:
            alert(q, "radar-low", "📡 Запросов Chartex осталось %d — это примерно на %d дней радара."
                  % (left, left // per_day), every_hours=72, now=now)
    plan.save(q, now)
    radar.save(st)


def radar_weekly(chat, cfg, now):
    st = radar.load(cfg)
    if not chat or not st["accounts"] or not radar.enabled():
        return
    send_html(chat, radar.report(st, plan.today_local(cfg, now)))


def radar_add(it, accs):
    cfg = settings()
    st = radar.load(cfg)
    new = [(n, u) for n, u in accs if radar.add(st, n, u)]
    radar.save(st)
    old = [u for n, u in accs if (n, u) not in new]
    lines = []
    if new:
        lines.append("📡 Добавил в радар: %s." % ", ".join("@%s (%s)" % (u, radar.NETS[n]) for n, u in new))
    if old:
        lines.append("Уже в радаре: %s." % ", ".join("@" + u for u in old))
    lines.append("Всего аккаунтов: %d. Бот проверяет их раз в день, о взлётах пишет сразу, отчёт — по воскресеньям, "
                 "список — /radar." % len(st["accounts"]))
    if not radar.enabled():
        lines.append("⚠️ Чтобы радар заработал, нужны ключи Chartex в секретах GitHub: CHARTEX_APP_ID и "
                     "CHARTEX_APP_TOKEN.")
    say(it.chat, "\n".join(lines))


def radar_command(it, args, cfg):
    st = radar.load(cfg)
    if args and args[0].lower() in ("убрать", "удалить", "del", "remove", "-"):
        names = [a.lstrip("@") for a in args[1:]]
        gone = [n for n in names if radar.remove(st, n)]
        radar.save(st)
        say(it.chat, ("📡 Убрал из радара: %s." % ", ".join("@" + n for n in gone)) if gone
            else "Таких аккаунтов в радаре нет. Список — /radar")
        return
    radar.save(st)
    say(it.chat, radar.list_text(st))
    if st["accounts"] and st.get("day"):
        send_html(it.chat, radar.report(st, plan.today_local(cfg, utcnow())))


def set_wake(now=None):
    """Когда боту снова нужно проснуться: сборка, проверка Instagram, вечер.
    Будильник в Cloudflare читает wake_at из queue.json и запускает бота вовремя."""
    cfg = settings()
    q, lib = plan.load(), library.load()
    now = now or utcnow()
    soon = now + dt.timedelta(minutes=10)
    cands = [now + dt.timedelta(hours=6)]
    if autopilot(cfg):
        if build_queue(q, lib, cfg, now):
            cands.append(now + dt.timedelta(minutes=2))
        for x in q.get("slots", []):
            if x.get("status") == "retry" and x.get("next_try"):
                cands.append(dt.datetime.fromisoformat(x["next_try"]))
        tomorrow = plan.today_local(cfg, now) + dt.timedelta(days=1)
        if any(library.active(lib, k) and (get_slot(q, k, tomorrow.isoformat()) or {}).get("status") != "built"
               for k in plan.projects(cfg)):
            cands.append(plan.build_at(cfg, tomorrow))
    today = plan.today_local(cfg, now)
    cands.append(plan.remind_at(cfg, today + dt.timedelta(days=1 if q.get("reminded") == today.isoformat() else 0)))
    for x in q["items"]:
        if x.get("ig_pending"):
            cands.append(soon)
        elif x.get("instagram_post") and not x.get("ig_checked") and x.get("instagram_at"):
            at = dt.datetime.fromisoformat(x["instagram_at"]) + dt.timedelta(minutes=20)
            if at > now - dt.timedelta(hours=4):
                cands.append(max(at, soon))
    cands.extend(tt_wake(cfg, q))
    try:
        r_at = radar_due_at(cfg, now)
        if r_at:
            cands.append(max(r_at, soon))
    except Exception:
        traceback.print_exc()
    wake = min(cands).astimezone(dt.timezone.utc).replace(microsecond=0).isoformat()
    if q.get("wake_at") != wake:
        q["wake_at"] = wake
        plan.save(q, now)


def main(argv):
    mode = argv[0] if argv else "run"
    if not TOKEN:
        log("TG_TOKEN не задан — добавь секрет в Settings → Secrets and variables → Actions")
        return 0
    started = time.time()
    try:
        has_jobs = process(mode)
    except Exception:
        traceback.print_exc()
        has_jobs = False
    if mode == "poll":
        for step in (accounts_check, check_instagram, radar_check, remind, tt_nag, vk_keepalive, sweep):
            try:
                step()
            except Exception:
                traceback.print_exc()
        try:
            if need_build(settings()):
                has_jobs = True
        except Exception:
            traceback.print_exc()
        if plan.load().get("pin_jobs"):
            has_jobs = True
    else:
        try:
            pin_run()
        except Exception:
            traceback.print_exc()
        try:
            build_due(started + 25 * 60)
        except Exception:
            traceback.print_exc()
    try:
        set_wake()
    except Exception:
        traceback.print_exc()
    if mode == "poll":
        out = os.environ.get("GITHUB_OUTPUT")
        line = "jobs=%s\n" % ("true" if has_jobs else "false")
        if out:
            with open(out, "a") as f:
                f.write(line)
        log(line.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
