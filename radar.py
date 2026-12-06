#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
radar.py — «радар»: что сейчас заходит у чужих музыкальных аккаунтов (данные Chartex).

Раз в день бот берёт свежие ролики аккаунтов из списка (TikTok, Instagram Reels):
просмотры, лайки, сохранения, репосты и какой звук стоит в каждом ролике.
- ролик набрал в N раз больше обычного для этого аккаунта — сразу пишет;
- по воскресеньям — отчёт: лучшие ролики недели, звуки, которые заходят и не заходят,
  чарт звуков по странам.

Ключи Chartex — секреты CHARTEX_APP_ID и CHARTEX_APP_TOKEN. Запросы платные
(1 500 бесплатных на старте), поэтому за день — один запрос на аккаунт.
"""

import datetime as dt
import json
import os
import re
import statistics
import urllib.error
import urllib.request

API = "https://api.chartex.com/external/v1"
RADAR_PATH = "radar.json"
KEEP_DAYS = 35
AGE = 2               # честное сравнение: просмотры ролика на 2-е сутки после выхода
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
NETS = {"tiktok": "TikTok", "instagram": "Instagram"}

_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|vm\.|vt\.)?(tiktok\.com/@|instagram\.com/)([A-Za-z0-9_.]+)", re.I)
_PLAIN_RE = re.compile(r"^\s*(тт|tt|тикток|tiktok|инст|инста|insta|instagram|ig)\s*[:\-—]?\s*@?([A-Za-z0-9_.]+)\s*$", re.I)
_IG_SKIP = {"p", "reel", "reels", "stories", "explore", "tv", "accounts", "direct"}


# ------------------------------------------------------------------ хранилище

def load(cfg=None):
    try:
        with open(RADAR_PATH, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("accounts", [])
    st.setdefault("videos", {})
    st.setdefault("alerted", [])
    if cfg is not None and not st.get("seeded"):
        rc = cfg.get("radar") or {}
        for net in NETS:
            for u in rc.get(net) or []:
                add(st, net, u)
        st["seeded"] = True
    return st


def save(st):
    tmp = RADAR_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, RADAR_PATH)


def find(st, user):
    u = (user or "").lstrip("@").lower()
    for a in st["accounts"]:
        if a["user"].lower() == u:
            return a
    return None


def add(st, net, user):
    """-> True, если аккаунт новый."""
    user = (user or "").strip().lstrip("@").rstrip("/")
    if not user or find(st, user):
        return False
    st["accounts"].append({"net": net, "user": user})
    return True


def remove(st, user):
    a = find(st, user)
    if not a:
        return False
    st["accounts"].remove(a)
    pre = "%s:%s:" % (a["net"], a["user"].lower())
    st["videos"] = {k: v for k, v in st["videos"].items() if not k.startswith(pre)}
    return True


def parse_accounts(text):
    """Ссылки на профили (или «тт: ник», «инст: ник») -> [(сеть, ник)]; [] — это не список аккаунтов.
    Всё сообщение должно состоять из таких строк, иначе это не к радару."""
    out, rows = [], [r for r in (text or "").replace("\r", "\n").split("\n") if r.strip()]
    if not rows:
        return []
    for r in rows:
        found = False
        for m in _LINK_RE.finditer(r):
            net = "tiktok" if "tiktok" in m.group(1).lower() else "instagram"
            user = m.group(2).rstrip(".")
            if net == "instagram" and user.lower() in _IG_SKIP:
                continue
            out.append((net, user))
            found = True
        if not found:
            m = _PLAIN_RE.match(r)
            if not m:
                return []
            net = "tiktok" if m.group(1).lower() in ("тт", "tt", "тикток", "tiktok") else "instagram"
            out.append((net, m.group(2)))
    seen, res = set(), []
    for net, u in out:
        if u.lower() not in seen:
            seen.add(u.lower())
            res.append((net, u))
    return res


# ------------------------------------------------------------------ Chartex

def enabled():
    return bool(os.environ.get("CHARTEX_APP_ID") and os.environ.get("CHARTEX_APP_TOKEN"))


def _api(method, path, body=None, timeout=60):
    """-> (код ответа, JSON)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "X-APP-ID": os.environ.get("CHARTEX_APP_ID", ""),
        "X-APP-TOKEN": os.environ.get("CHARTEX_APP_TOKEN", ""),
        "Content-Type": "application/json", "Accept": "application/json",
        "User-Agent": "mood-clips-radar/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}


def _date(s):
    """«25 Aug 2026» / «2026-08-25» -> date или None."""
    s = (s or "").strip()
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        pass
    m = re.match(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{4})", s)
    if m and m.group(2).lower() in MONTHS:
        return dt.date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    return None


def _num(x):
    try:
        return int(float(x or 0))
    except (TypeError, ValueError):
        return 0


def ensure_added(st, a, today):
    """Ставит аккаунт на ежедневное отслеживание в Chartex (один раз)."""
    if a.get("added"):
        return
    code, res = _api("POST", "/%s/accounts/add/" % a["net"], {"identifier": a["user"]})
    if code in (200, 201):
        a["added"] = today
        a.pop("error", None)
    elif code in (400, 404):
        a["error"] = "notfound"
    elif code == 402:
        raise Exhausted()
    else:
        a["error"] = "add %s" % code


class Exhausted(Exception):
    """Кончились запросы Chartex (402)."""


def fetch(st, a, today):
    """Свежие ролики аккаунта -> сколько записей обновлено."""
    since = (today - dt.timedelta(days=14)).isoformat()
    if a["net"] == "tiktok":
        path = ("/tiktok/accounts/%s/video-statistics/?sort_by=tiktok_video_create_date&order=desc&limit=100"
                "&min_create_date=%s" % (a["user"], since))
    else:
        path = "/instagram/accounts/%s/reels/?sort_by=instagram_reel_create_date&order=desc&limit=60" % a["user"]
    code, res = _api("GET", path)
    if code == 402:
        raise Exhausted()
    if code == 404:
        a["error"] = "notfound"
        return 0
    if code != 200:
        a["error"] = "http %s" % code
        return 0
    a.pop("error", None)
    a["fetched"] = today.isoformat()
    n = 0
    for it in ((res or {}).get("data") or {}).get("items") or []:
        rec = _video(a, it)
        if not rec or (rec["created"] and rec["created"] < since):
            continue
        key = "%s:%s:%s" % (a["net"], a["user"].lower(), rec["id"])
        old = st["videos"].get(key) or {"first_seen": today.isoformat(), "hist": {}}
        old.update(rec)
        old["hist"][today.isoformat()] = rec["views"]
        old["hist"] = dict(sorted(old["hist"].items())[-10:])
        fix_v48(old, today)
        st["videos"][key] = old
        n += 1
    return n


def _video(a, it):
    if a["net"] == "tiktok":
        vid = str(it.get("tiktok_video_id") or "")
        if not vid:
            return None
        sid = str(it.get("tiktok_sound_id") or "")
        d = _date(it.get("formatted_create_date"))
        return {"net": "tiktok", "acc": a["user"], "id": vid, "sound_id": sid,
                "sound": it.get("tiktok_name_of_sound") or "", "song": it.get("song_name") or "",
                "artists": it.get("artists") or "",
                "views": _num(it.get("tiktok_video_views")), "likes": _num(it.get("tiktok_video_likes")),
                "shares": _num(it.get("tiktok_video_shares")), "saves": _num(it.get("tiktok_video_saves")),
                "comments": _num(it.get("tiktok_video_comments")),
                "created": d.isoformat() if d else "",
                "url": "https://www.tiktok.com/@%s/video/%s" % (a["user"], vid),
                "sound_url": ("https://www.tiktok.com/music/x-%s" % sid) if sid else ""}
    rid = str(it.get("instagram_reel_id") or "")
    if not rid:
        return None
    d = _date(it.get("formatted_create_date"))
    return {"net": "instagram", "acc": a["user"], "id": rid, "sound_id": str(it.get("instagram_sound_id") or ""),
            "sound": it.get("instagram_name_of_sound") or "", "song": "",
            "artists": it.get("instagram_sound_creator_name") or "",
            "views": _num(it.get("instagram_reel_views")), "likes": _num(it.get("instagram_reel_likes")),
            "shares": 0, "saves": 0, "comments": _num(it.get("instagram_reel_comments")),
            "created": d.isoformat() if d else "",
            "url": it.get("instagram_reel_url") or "https://www.instagram.com/reel/%s/" % rid,
            "sound_url": ""}


def fix_v48(v, today):
    """Запоминает просмотры ролика на AGE-е сутки (по ежедневному снимку). Если ролик впервые увидели позже —
    честной цифры нет (None), такой ролик в сравнениях по неделе не участвует."""
    if "v48" in v or not v.get("created"):
        return
    try:
        tgt = dt.date.fromisoformat(v["created"]) + dt.timedelta(days=AGE)
    except ValueError:
        return
    if today < tgt:
        return
    snaps = sorted(d for d in (v.get("hist") or {}) if d >= tgt.isoformat())
    if snaps and snaps[0] <= (tgt + dt.timedelta(days=1)).isoformat():
        v["v48"] = v["hist"][snaps[0]]
    else:
        v["v48"] = None


def usage():
    """Сколько запросов Chartex осталось (этот запрос бесплатный). -> int или None."""
    code, res = _api("GET", "/usage/")
    if code != 200:
        return None
    left = ((res or {}).get("data") or {}).get("requests_remaining")
    return None if left is None else _num(left)


def chart(country, limit=7):
    """Чарт звуков страны за 7 дней (больше всего новых видео со звуком)."""
    code, res = _api("GET", "/tiktok-sounds/?country_codes=%s&sort_by=tiktok_last_7_days_video_count&limit=%d"
                     "&only_music=true" % (country, limit))
    if code == 402:
        raise Exhausted()
    if code != 200:
        return None
    out = []
    for it in ((res or {}).get("data") or {}).get("items") or []:
        out.append({"song": it.get("song_name") or it.get("tiktok_name_of_sound") or "",
                    "artists": it.get("artists") or it.get("tiktok_sound_creator_name") or "",
                    "creates": _num(it.get("tiktok_last_7_days_video_count")),
                    "growth": it.get("tiktok_last_7_days_video_percentage"),
                    "url": it.get("tiktok_official_link") or ("https://www.tiktok.com/music/x-%s"
                                                             % it.get("tiktok_sound_id"))})
    return out


# ------------------------------------------------------------------ расчёты

def prune(st, today):
    edge = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    st["videos"] = {k: v for k, v in st["videos"].items() if (v.get("created") or v.get("first_seen", "")) >= edge}
    keep = set(st["videos"])
    st["alerted"] = [k for k in st["alerted"] if k in keep]


def baseline(st, a, today):
    """Обычные просмотры аккаунта: медиана роликов старше 2 дней за 30 дней."""
    pre = "%s:%s:" % (a["net"], a["user"].lower())
    edge_old = (today - dt.timedelta(days=30)).isoformat()
    edge_new = (today - dt.timedelta(days=2)).isoformat()
    mine = [v for k, v in st["videos"].items() if k.startswith(pre)]
    ripe = [v["views"] for v in mine if edge_old <= (v.get("created") or "") <= edge_new]
    vals = ripe if len(ripe) >= 3 else [v["views"] for v in mine]
    return statistics.median(vals) if len(vals) >= 3 else None


def baseline48(st, a, week_start):
    """Обычные просмотры аккаунта на 2-е сутки: медиана роликов за 4 недели до этой недели."""
    pre = "%s:%s:" % (a["net"], a["user"].lower())
    lo = (week_start - dt.timedelta(days=28)).isoformat()
    hi = week_start.isoformat()
    vals = [v["v48"] for k, v in st["videos"].items()
            if k.startswith(pre) and v.get("v48") is not None and lo <= (v.get("created") or "") < hi]
    return statistics.median(vals) if len(vals) >= 3 else None


def week_bounds(today):
    """Неделя отчёта: с понедельника по сегодняшний день (в воскресенье — ровно пн–вс)."""
    return today - dt.timedelta(days=today.weekday()), today


def week_lift(st, today):
    """{ключ: (×, честно ли)} для роликов этой недели.
    Честно — просмотры на 2-е сутки против таких же у роликов прошлых недель.
    Если честных цифр ещё нет (первые недели радара) — текущие просмотры против обычных; совсем свежие — без оценки."""
    ws, we = week_bounds(today)
    b48, bcur = {}, {}
    for a in st["accounts"]:
        pre = "%s:%s:" % (a["net"], a["user"].lower())
        b48[pre] = baseline48(st, a, ws)
        bcur[pre] = baseline(st, a, today)
    out = {}
    ripe_edge = (today - dt.timedelta(days=AGE)).isoformat()
    for k, v in st["videos"].items():
        c = v.get("created") or ""
        if not (ws.isoformat() <= c <= we.isoformat()):
            continue
        pre = k[:k.rfind(":") + 1]
        if v.get("v48") is not None and b48.get(pre):
            out[k] = (v["v48"] / b48[pre], True)
        elif c <= ripe_edge and bcur.get(pre):
            out[k] = (v["views"] / bcur[pre], False)
        elif b48.get(pre) or bcur.get(pre):
            # моложе 2 суток — рано судить; но если уже обгоняет обычные «вторые сутки», это видно
            out[k] = (v["views"] / (b48.get(pre) or bcur[pre]), None)
    return out


def spikes(st, today, cfg):
    """Ролики, которые набрали в N раз больше обычного (ещё не присылал) -> [(ключ, ролик, ×)]."""
    rc = cfg.get("radar") or {}
    k_min = float(rc.get("spike", 3.0))
    v_min = int(rc.get("min_views", 5000))
    edge = (today - dt.timedelta(days=7)).isoformat()
    out = []
    for a in st["accounts"]:
        base = baseline(st, a, today)
        if not base:
            continue
        pre = "%s:%s:" % (a["net"], a["user"].lower())
        for k, v in st["videos"].items():
            if not k.startswith(pre) or k in st["alerted"] or (v.get("created") or "") < edge:
                continue
            if v["views"] >= v_min and v["views"] >= k_min * base:
                out.append((k, v, v["views"] / base))
    out.sort(key=lambda x: -x[2])
    return out


def _lift(st, today):
    """{ключ ролика: во сколько раз больше обычного для аккаунта}."""
    bases = {}
    for a in st["accounts"]:
        bases["%s:%s:" % (a["net"], a["user"].lower())] = baseline(st, a, today)
    out = {}
    for k, v in st["videos"].items():
        pre = k[:k.rfind(":") + 1]
        b = bases.get(pre)
        if b:
            out[k] = v["views"] / b
    return out


def sound_name(v):
    if v.get("song"):
        return "%s%s" % (v["song"], (" — " + v["artists"]) if v.get("artists") else "")
    s = v.get("sound") or "звук"
    low = s.lower()
    if low in ("original sound", "оригинальный звук", "original audio", "оригинальное аудио") or low.startswith(
            ("original sound", "оригинальный звук", "original audio")):
        return "оригинальный звук" + ((" — " + v["artists"]) if v.get("artists") else " @" + v.get("acc", ""))
    return s


def k_fmt(n):
    n = int(n)
    if n >= 1_000_000:
        return ("%.1f млн" % (n / 1e6)).replace(".0 ", " ").replace(".", ",")
    if n >= 10_000:
        return "%d тыс" % round(n / 1000)
    if n >= 1000:
        return ("%.1f тыс" % (n / 1000)).replace(".0 ", " ").replace(".", ",")
    return str(n)


def x_fmt(x):
    return ("×%.1f" % x).replace(".", ",")


# ------------------------------------------------------------------ тексты

def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def alert_text(items):
    lines = ["📡 <b>Радар: у конкурентов залетело</b>"]
    for k, v, x in items[:5]:
        lines.append("• @%s — %s (%s от обычного) · звук: %s\n  <a href=\"%s\">ролик</a>%s" % (
            esc(v["acc"]), k_fmt(v["views"]), x_fmt(x), esc(sound_name(v)), esc(v["url"]),
            (" · <a href=\"%s\">звук</a>" % esc(v["sound_url"])) if v.get("sound_url") else ""))
    return "\n".join(lines)


def report(st, today):
    """Недельный отчёт радара (HTML): ролики, вышедшие с понедельника по сегодня (в воскресенье — пн–вс)."""
    ws, we = week_bounds(today)
    wl = week_lift(st, today)
    week = {k: v for k, v in st["videos"].items() if ws.isoformat() <= (v.get("created") or "") <= we.isoformat()}
    accs = [a for a in st["accounts"]]
    lines = ["📡 <b>Радар — что заходит у конкурентов</b>\nНеделя %s (%s) · %d %s" % (
        _span(ws, we), "пн–вс" if we.weekday() == 6 else "с понедельника по сегодня",
        len(accs), _pl(len(accs), "аккаунт", "аккаунта", "аккаунтов"))]
    if not week:
        lines.append("Роликов за эту неделю пока нет — цифры появятся через день-два после добавления аккаунтов.")
    else:
        fair = any(f for x, f in wl.values() if f)
        lines.append("Сравниваю по просмотрам на 2-е сутки после выхода — ролики начала и конца недели в равных условиях."
                     if fair else "Первые недели радара: сравниваю с обычными просмотрами аккаунта; ролики младше "
                                  "2 суток не оцениваю.")
        ranked = sorted(((x, week[k]["views"], k, week[k], f) for k, (x, f) in wl.items()
                         if k in week and (f is not None or x >= 3)), key=lambda t: (-t[0], -t[1]))
        top = [t for t in ranked if t[0] >= 1.5][:5] or sorted(ranked, key=lambda t: -t[1])[:3]
        if top:
            lines.append("\n🏆 <b>Лучшие ролики недели</b>")
            for x, views, k, v, f in top:
                lines.append("• @%s — %s (%s%s) · %s · <a href=\"%s\">ролик</a>" % (
                    esc(v["acc"]), k_fmt(views), x_fmt(x), ", свежий" if f is None else "",
                    esc(sound_name(v)), esc(v["url"])))
        lift = {k: x for k, (x, f) in wl.items() if f is not None}          # звуки — только по «созревшим»
        by = {}
        for k, v in week.items():
            if k not in lift:
                continue
            sid = v.get("sound_id") or ("?" + k)
            by.setdefault(sid, []).append((k, v))
        rows = []
        for sid, vs in by.items():
            xs = [lift[k] for k, v in vs if k in lift]
            accs_n = len({v["acc"].lower() for k, v in vs})
            rows.append((sum(xs) / len(xs) if xs else 0, accs_n, len(vs), vs[0][1]))
        hot = sorted([r for r in rows if (r[0] >= 1.5 and r[2] >= 2) or (r[1] >= 2 and r[0] >= 1.0)],
                     key=lambda r: (-r[1], -r[0]))[:5]
        if hot:
            lines.append("\n🔥 <b>Звуки, которые заходят</b>")
            for x, na, nv, v in hot:
                lines.append("• %s — %d %s у %d %s, в среднем %s%s" % (
                    esc(sound_name(v)), nv, _pl(nv, "ролик", "ролика", "роликов"), na,
                    _pl(na, "аккаунта", "аккаунтов", "аккаунтов"), x_fmt(x),
                    (" · <a href=\"%s\">звук</a>" % esc(v["sound_url"])) if v.get("sound_url") else ""))
        cold = sorted([r for r in rows if r[2] >= 2 and 0 < r[0] <= 0.6], key=lambda r: r[0])[:3]
        if cold:
            lines.append("\n📉 <b>Не заходят</b>")
            for x, na, nv, v in cold:
                lines.append("• %s — %d %s, в среднем %s от обычного" % (
                    esc(sound_name(v)), nv, _pl(nv, "ролик", "ролика", "роликов"), x_fmt(x)))
    for c, items in (st.get("charts") or {}).items():
        if not items:
            continue
        lines.append("\n🌍 <b>Чарт звуков %s за неделю</b> (больше всего новых видео)" % esc(c))
        for i, it in enumerate(items[:5], 1):
            g = it.get("growth")
            try:
                g = (" · %+d%%" % round(float(g))) if g not in (None, "") else ""
            except (TypeError, ValueError):
                g = ""
            lines.append("%d. <a href=\"%s\">%s</a>%s — %s видео%s" % (
                i, esc(it["url"]), esc(it["song"] or "без названия"),
                (" — " + esc(it["artists"])) if it.get("artists") else "", k_fmt(it["creates"]), g))
    bad = [a for a in accs if a.get("error") == "notfound"]
    if bad:
        lines.append("\n⚠️ Chartex не нашёл: %s — проверь ник или убери: /radar убрать ник"
                     % ", ".join("@" + esc(a["user"]) for a in bad))
    if st.get("left") is not None:
        lines.append("\n🔋 Запросов Chartex осталось: %s" % "{:,}".format(st["left"]).replace(",", " "))
    return "\n".join(lines)


MONTHS_RU = "янв фев мар апр мая июн июл авг сен окт ноя дек".split()


def _span(a, b):
    if a.month == b.month:
        return "%d–%d %s" % (a.day, b.day, MONTHS_RU[b.month - 1])
    return "%d %s – %d %s" % (a.day, MONTHS_RU[a.month - 1], b.day, MONTHS_RU[b.month - 1])


def list_text(st):
    if not st["accounts"]:
        return "📡 В радаре пока нет аккаунтов. Пришли ссылки на профили TikTok или Instagram — по одной в строке."
    rows = []
    for a in st["accounts"]:
        mark = " — не найден в Chartex" if a.get("error") == "notfound" else (
            " — ждёт первых цифр" if not a.get("fetched") else "")
        rows.append("• %s @%s%s" % (NETS[a["net"]], a["user"], mark))
    return "📡 Радар следит за %d %s:\n%s\nДобавить — пришли ссылки на профили. Убрать — /radar убрать ник" % (
        len(st["accounts"]), _pl(len(st["accounts"]), "аккаунтом", "аккаунтами", "аккаунтами"), "\n".join(rows))


def _pl(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


# ------------------------------------------------------------------ день радара

def daily(st, today, cfg, weekly=False):
    """Один проход в день. -> список ключей роликов-взлётов для уведомления.
    Кончились запросы — помечает st["exhausted"] и выходит."""
    st.pop("exhausted", None)
    try:
        for a in st["accounts"]:
            if a.get("error") == "notfound" and a.get("added"):
                continue
            ensure_added(st, a, today.isoformat())
            if a.get("error") == "notfound":
                continue
            fetch(st, a, today)
        if weekly:
            charts = {}
            for c in (cfg.get("radar") or {}).get("countries") or ["RU", "KZ"]:
                got = chart(c)
                if got is not None:
                    charts[c] = got
            st["charts"] = charts
    except Exhausted:
        st["exhausted"] = True
    prune(st, today)
    st["day"] = today.isoformat()
    try:
        st["left"] = usage()
    except Exception:
        pass
    return spikes(st, today, cfg)
