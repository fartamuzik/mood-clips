#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pinbg.py — фоны по ссылке из Pinterest.

Ссылку на пин с видео (pin.it/… или pinterest.…/pin/…) бот скачивает через yt-dlp,
приводит к лёгкому вертикальному mp4 без звука (до 60 с, до 1080 по ширине, < 19 МБ)
и кладёт в фоны артиста как обычное присланное видео.
Тяжёлая часть (скачивание, ffmpeg) идёт в «большом» запуске бота, где есть ffmpeg.
"""

import glob
import os
import re
import subprocess
import sys

PIN_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?(?:www\.)?(?:pinterest\.[a-z.]{2,8}/pin/[^\s<>\"']+|pin\.it/[A-Za-z0-9]+)",
                    re.I)
MAX_BYTES = 19 * 1024 * 1024        # бот потом скачивает фон из Telegram: предел 20 МБ
MAX_SEC = 60


class PinError(Exception):
    pass


def links(text):
    """Ссылки на пины, если сообщение — это ссылки (плюс, может, имя артиста). Иначе []."""
    found = [m.group(0).rstrip(").,;!") for m in PIN_RE.finditer(text or "")]
    if not found:
        return []
    rest = PIN_RE.sub(" ", text or "")
    rest = re.sub(r"[\s,;.!:—–-]+", " ", rest).strip()
    if len(rest) > 30:                      # длинный текст со ссылкой внутри — это не про фоны
        return []
    seen, out = set(), []
    for u in found:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def rest_text(text):
    """Текст без ссылок — в нём может быть имя артиста."""
    return re.sub(r"\s+", " ", PIN_RE.sub(" ", text or "")).strip(" ,;.!:—–-")


def _yt_dlp():
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "yt-dlp"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
    import yt_dlp
    return yt_dlp


def download(url, workdir):
    """Пин -> путь к исходному видео. PinError с понятной причиной, если не вышло."""
    os.makedirs(workdir, exist_ok=True)
    for f in glob.glob(os.path.join(workdir, "src.*")):
        os.remove(f)
    yt_dlp = _yt_dlp()
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
            "outtmpl": os.path.join(workdir, "src.%(ext)s"),
            # звук не нужен: берём лучшее видео, даже если у пина видео и звук отдельно
            "format": "bv*[height<=1920][ext=mp4]/bv*[height<=1920]/bv*/b",
            "max_filesize": 300 * 1024 * 1024, "socket_timeout": 30, "retries": 3}
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
    except Exception as e:                      # yt_dlp.utils.DownloadError и прочее
        msg = str(e)
        if "No video formats" in msg or "no video" in msg.lower() or "Unsupported URL" in msg:
            raise PinError("в этом пине нет видео (картинка?)")
        if "404" in msg or "not found" in msg.lower():
            raise PinError("пин не найден — удалён или закрыт")
        raise PinError("Pinterest не отдал видео (%s)" % msg.splitlines()[-1][:120])
    if info and info.get("_type") == "playlist":
        raise PinError("это доска, а не пин — пришли ссылку на конкретный пин")
    got = [f for f in glob.glob(os.path.join(workdir, "src.*")) if not f.endswith((".part", ".ytdl"))]
    if not got:
        raise PinError("видео не скачалось")
    return got[0]


def normalize(src, dst):
    """Лёгкий вертикальный mp4 без звука: до 60 с, ширина до 1080, < 19 МБ."""
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    for crf in (24, 28, 32):
        cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", src, "-t", str(MAX_SEC),
               "-vf", "scale='min(1080,iw)':-2,format=yuv420p", "-an", "-c:v", "libx264",
               "-preset", "veryfast", "-crf", str(crf), "-movflags", "+faststart", dst]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            tail = (r.stderr or "").strip().splitlines()
            raise PinError("не смог перекодировать видео: %s" % (tail[-1] if tail else r.returncode))
        if os.path.getsize(dst) <= MAX_BYTES:
            return dst
    raise PinError("видео слишком тяжёлое даже после сжатия")
