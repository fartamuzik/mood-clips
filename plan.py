#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
plan.py — расписание клипов для нескольких проектов (аккаунтов).

У каждого проекта (settings.json → projects) свои аккаунты и способ выкладки:
  Instagram:  zernio   — пост стоит в очереди Zernio и выходит сам;
              meta     — бот сам публикует через API Instagram (meta.py);
              telegram — вечером бот присылает видео с подписью, выкладываешь сама.
  TikTok:     inbox    — черновик во «Входящие» TikTok через Zernio, вечером — подписи;
              direct   — пост через Zernio выходит сам;
              telegram — вечером бот присылает видео с подписью.

Недельный режим: треки из Telegram встают в очередь своего проекта на ближайший день
(не раньше week_start и завтрашнего). tracks_per_day — лимит треков в день (0 — без лимита).
Клипы для дня собираются накануне в build_time, каждый трек даёт clips_per_track клипов.
Если клипов за день больше, чем instagram_times, они расходятся поровну между первым
и последним временем.

Очередь хранится в queue.json рядом с ботом (его сохраняет workflow).
"""

import os
import re
import json
import zlib
import datetime as dt
from collections import Counter, OrderedDict
from zoneinfo import ZoneInfo

import publish

HERE = os.path.dirname(os.path.abspath(__file__))
QUEUE_PATH = os.path.join(HERE, "queue.json")
DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DEFAULT_PROJECT = "main"          # бот ставит сюда default_project из настроек


# ------------------------------------------------------------- проекты

def projects(cfg):
    """OrderedDict: ключ → настройки проекта (общие настройки + свои поверх)."""
    raw = cfg.get("projects") or {}
    out = OrderedDict()
    if not raw:
        out[DEFAULT_PROJECT] = dict(cfg, key=DEFAULT_PROJECT, name=cfg.get("project_name") or "")
        return out
    for key, p in raw.items():
        pc = dict(cfg)
        pc.update(p or {})
        pc["key"] = key
        pc.setdefault("name", key)
        out[key] = pc
    return out


def project(cfg, key):
    ps = projects(cfg)
    return ps.get(key) or next(iter(ps.values()))


def project_cfg(cfg, key):
    return project(cfg, key) if cfg.get("projects") else dict(cfg, key=key)


def pname(cfg, key):
    return project(cfg, key).get("name") or ""


def _pk(x):
    return x.get("project") or DEFAULT_PROJECT


# ------------------------------------------------------------- очередь

def load():
    try:
        with open(QUEUE_PATH, encoding="utf-8") as f:
            q = json.load(f)
    except Exception:
        q = {}
    if not isinstance(q, dict):
        q = {}
    q.setdefault("items", [])
    q.setdefault("tracks", [])
    for x in q["items"]:
        x.setdefault("project", DEFAULT_PROJECT)
    for t in q["tracks"]:
        if t.get("status") != "choose":
            t.setdefault("project", DEFAULT_PROJECT)
            t["project"] = t["project"] or DEFAULT_PROJECT
    return q


def ig_via(it):
    return it.get("ig_via") or ("zernio" if it.get("instagram_post") else None)


def tt_via(it):
    return it.get("tt_via") or ("inbox" if it.get("tiktok_post") else "telegram" if it.get("tiktok_day") else None)


def tt_date(it, cfg):
    """День TikTok-клипа: вечер сводки или день, когда он выйдет сам."""
    if it.get("tiktok_day"):
        return it["tiktok_day"]
    if it.get("tiktok_at"):
        return dt.datetime.fromisoformat(it["tiktok_at"]).astimezone(ig_tz(cfg)).date().isoformat()
    return None


def _ig_left(it, now):
    via = ig_via(it)
    if via == "telegram":
        return not it.get("ig_done")
    if via == "meta" and not it.get("ig_media") and not it.get("ig_failed"):
        return True
    return bool(it.get("instagram_at")) and dt.datetime.fromisoformat(it["instagram_at"]) > now - dt.timedelta(days=1)


def save(q, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    keep = []
    for it in q["items"]:
        tt_left = (it.get("tiktok_day") and not it.get("tiktok_done")) or (
            it.get("tiktok_at") and dt.datetime.fromisoformat(it["tiktok_at"]) > now - dt.timedelta(days=1))
        if _ig_left(it, now) or tt_left:
            keep.append(it)
    q["items"] = keep
    week_ago = (now - dt.timedelta(days=8)).date().isoformat()
    q["tracks"] = [t for t in q.get("tracks", [])
                   if t.get("status") in ("waiting", "choose") or (t.get("day") or "") >= week_ago]
    two_weeks = (now - dt.timedelta(days=15)).date().isoformat()
    if "slots" in q:
        q["slots"] = [x for x in q["slots"] if x.get("day", "") >= two_weeks]
    if "stats" in q:
        q["stats"] = {d: v for d, v in q["stats"].items() if d >= two_weeks}
    with open(QUEUE_PATH, "w", encoding="utf-8") as f:
        json.dump(q, f, ensure_ascii=False, indent=1)


# ------------------------------------------------------------- время

def _tz(name, default):
    try:
        return ZoneInfo(name or default)
    except Exception:
        return ZoneInfo(default)


def my_tz(cfg):
    return _tz(cfg.get("timezone"), "Asia/Krasnoyarsk")


def ig_tz(cfg):
    return _tz(cfg.get("instagram_timezone"), "Europe/Moscow")


def hm(s, default="21:00"):
    try:
        h, m = str(s or default).strip().split(":")
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except Exception:
        return hm(default)


def tz_label(cfg):
    name = cfg.get("instagram_timezone") or "Europe/Moscow"
    return "МСК" if name == "Europe/Moscow" else name


def day_label(d):
    return "%s %s" % (DAYS[d.weekday()], d.strftime("%d.%m"))


def today_local(cfg, now):
    return now.astimezone(my_tz(cfg)).date()


def tiktok_mode(cfg):
    return "inbox" if str(cfg.get("tiktok_mode", "telegram")).lower() == "inbox" else "telegram"


def _plural(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


# ------------------------------------------------------------- слоты

def _times(cfg):
    return sorted({hm(t) for t in (cfg.get("instagram_times") or [])})


def ig_grid(cfg, day, n=0):
    """Времена публикаций на день. Клипов больше, чем instagram_times, — n точек поровну
    между первым и последним временем (9:00–21:00 и 15 клипов → каждые 51 мин)."""
    times = _times(cfg)
    if not times:
        return []
    mins = [h * 60 + m for h, m in times]
    if n > len(mins):
        a, b = mins[0], mins[-1]
        if b - a < 60:
            b = min(a + 12 * 60, 23 * 60 + 59)
        mins = [a + round(i * (b - a) / (n - 1)) for i in range(n)]
    tz = ig_tz(cfg)
    return [dt.datetime(day.year, day.month, day.day, x // 60, x % 60, tzinfo=tz) for x in mins]


def taken_times(q, project_key, field="instagram_at"):
    return [dt.datetime.fromisoformat(it[field]) for it in q["items"]
            if it.get(field) and _pk(it) == project_key]


def next_instagram(q, cfg, now, start=None, taken=None):
    """Ближайшее свободное время из instagram_times (не раньше start) или None."""
    times = _times(cfg)
    if not times:
        return None
    tz = ig_tz(cfg)
    lead = dt.timedelta(minutes=int(cfg.get("min_lead_minutes", 90)))
    if taken is None:
        taken = taken_times(q, cfg.get("key") or DEFAULT_PROJECT)
    taken = set(taken)
    floor = max(now + lead, start) if start else now + lead
    base = floor.astimezone(tz).date()
    for d in range(0, 120):
        day = base + dt.timedelta(days=d)
        for h, m in times:
            cand = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if cand < floor or cand in taken:
                continue
            return cand
    return None


def grid_slot(q, cfg, now, day, slot, total=0, taken=None):
    """slot-е время в сетке дня на total клипов; занято — следующее свободное в этот же день,
    иначе ближайшее на следующих днях."""
    grid = ig_grid(cfg, day, total or 0)
    if not grid:
        return None
    if taken is None:
        taken = taken_times(q, cfg.get("key") or DEFAULT_PROJECT)
    lead = dt.timedelta(minutes=int(cfg.get("min_lead_minutes", 90)))
    step = min((b - a for a, b in zip(grid, grid[1:])), default=dt.timedelta(hours=1))
    gap = min(dt.timedelta(minutes=10), step / 2)
    if slot is not None and slot < len(grid):
        order = grid[slot:] + grid[:slot][::-1]
    else:
        order = grid
    for cand in order:
        if cand >= now + lead and all(abs(cand - t) >= gap for t in taken):
            return cand
    return next_instagram(q, cfg, now, start=grid[-1] + dt.timedelta(minutes=1), taken=taken)


def instagram_slot(q, cfg, now, day, slot, total=0):
    return grid_slot(q, cfg, now, day, slot, total)


def remind_at(cfg, day):
    h, m = hm(cfg.get("tiktok_time"))
    return dt.datetime(day.year, day.month, day.day, h, m, tzinfo=my_tz(cfg))


def evening_day(q, cfg, now, day=None):
    """Вечер, в который клип попадёт в сводку: день клипа, а если сегодняшняя сводка
    уже прошла (или вот-вот) — завтра."""
    today = today_local(cfg, now)
    d = max(day or today, today)
    if d == today and (now > remind_at(cfg, today) - dt.timedelta(minutes=30)
                       or q.get("reminded") == today.isoformat()):
        d = today + dt.timedelta(days=1)
    return d


def next_tiktok_day(q, cfg, now):
    """Вечер для клипа вне недельного плана (tiktok_per_day в день) или None."""
    per = int(cfg.get("tiktok_per_day", 3))
    if per <= 0:
        return None
    start = evening_day(q, cfg, now)
    key = cfg.get("key") or DEFAULT_PROJECT
    counts = Counter(it["tiktok_day"] for it in q["items"]
                     if it.get("tiktok_day") and not it.get("tiktok_done") and _pk(it) == key)
    for d in range(0, 120):
        day = start + dt.timedelta(days=d)
        if counts[day.isoformat()] < per:
            return day
    return None


# ------------------------------------------------------------- подписи

def pick_tags(value, seed=None):
    """Хэштеги: строка — всегда она; список наборов — набор по номеру клипа (чередуются)."""
    if isinstance(value, (list, tuple)):
        sets = [str(v).strip() for v in value if str(v).strip()]
        if not sets:
            return ""
        m = re.search(r"(\d{4}-\d{2}-\d{2})-(\d+)$", str(seed or ""))
        if m:                                    # клип автопилота: день + номер — наборы идут по очереди
            n = dt.date.fromisoformat(m.group(1)).toordinal() + int(m.group(2))
        else:
            n = zlib.crc32(str(seed).encode("utf-8")) if seed is not None else 0
        return sets[n % len(sets)]
    return (value or "").strip()


def caption(hook, cfg, net, seed=None, cta=None):
    """Подпись: строка из песни + эмодзи (+ призыв) + хэштеги (Instagram — с новой строки)."""
    hook = " ".join((hook or "").split()).rstrip(" ,")
    if hook:
        hook = hook[0].upper() + hook[1:]
    emoji = (cfg.get("caption_emoji") or "").strip()
    first = (hook + (" " + emoji if emoji else "")).strip()
    cta = (cta or "").strip()
    if net == "instagram":
        tags = pick_tags(cfg.get("hashtags_instagram") or cfg.get("hashtags"), seed)
        return first + ("\n" + cta if cta else "") + ("\n\n" + tags if tags else "")
    tags = pick_tags(cfg.get("hashtags_tiktok") or cfg.get("hashtags"), seed)
    return (first + (" " + cta if cta else "") + (" " + tags if tags else "")).strip()


# ------------------------------------------------------------- постановка в план

def legacy_route(pc):
    """Маршрут для старых настроек без projects: Instagram — Zernio, TikTok — по tiktok_mode."""
    tt = tiktok_mode(pc) if int(pc.get("tiktok_per_day", 3)) > 0 else None
    return {"ig": "zernio", "tt": tt}


def add_clip(q, cfg, now, *, cid, hook, path, file_id, msg_id, chat, only=None, day=None, slot=None,
             total=0, tracks=0, project=None, route=None, ig_asset=None, file_size=None, cta=None, part=None,
             opening=None, cover_ms=None):
    """Ставит клип в расписание проекта.
    route = {"ig": zernio|meta|telegram|None, "ig_account": id, "tt": inbox|direct|telegram|None,
             "tt_account": id} — как выкладывать (решает бот по настройкам и подключениям).
    Недельный клип: day — его день, slot — номер в сетке на total клипов, tracks — сколько треков
    проекта в этом дне (черновики TikTok делятся между ними). ig_asset — ссылка на ролик для Meta.
    Возвращает (запись, список проблем)."""
    problems = []
    if find(q, cid):
        return find(q, cid), problems
    key = project or DEFAULT_PROJECT
    pc = project_cfg(cfg, key)
    route = route or legacy_route(pc)
    item = {"id": cid, "project": key, "hook": hook, "file_id": file_id, "msg_id": msg_id,
            "created": now.isoformat()}
    if cta:
        item["cta"] = cta
    if part:
        item["part"] = part
    if opening:
        item["opening"] = opening
    if cover_ms:
        item["cover_ms"] = int(cover_ms)
    if file_size:
        item["file_size"] = file_size
    q["chat"] = chat
    ig = route.get("ig") if (not only or "instagram" in only) and _times(pc) else None
    tt = route.get("tt") if (not only or "tiktok" in only) else None

    media = None
    if (ig == "zernio" or tt in ("inbox", "direct")) and publish.enabled():
        try:
            media = publish.upload(path)
            item["media_url"] = media
        except publish.PublishError as e:
            problems.append("видео не загрузилось в Zernio: %s" % e)

    # ---- Instagram
    if ig:
        at = grid_slot(q, pc, now, day, slot, total) if day else next_instagram(q, pc, now)
        if ig == "zernio":
            if not publish.enabled():
                problems.append("Instagram: не задан секрет ZERNIO_API_KEY — пришлю вечером видео")
                ig = "telegram"
            elif media and at:
                try:
                    item["instagram_post"] = publish.schedule(
                        "instagram", media, caption(hook, pc, "instagram", cid, cta), at, pc, key="ig-" + cid,
                        account_id=route.get("ig_account"), cover_ms=cover_ms)
                    item["instagram_at"] = at.isoformat()
                    item["ig_via"] = "zernio"
                except publish.PublishError as e:
                    problems.append("Instagram: %s — пришлю вечером видео" % e)
                    ig = "telegram"
            else:
                ig = "telegram"
        elif ig == "meta":
            if ig_asset and at:
                item["ig_via"] = "meta"
                item["instagram_at"] = at.isoformat()
                item["ig_asset"] = ig_asset
            else:
                problems.append("Instagram: ролик не загрузился для публикации — пришлю вечером видео")
                ig = "telegram"
        if ig == "telegram":
            item["ig_via"] = "telegram"
            item["ig_day"] = evening_day(q, pc, now, day).isoformat()

    # ---- TikTok
    if tt:
        tday = evening_day(q, pc, now, day) if day else next_tiktok_day(q, pc, now)
        if tday:
            item["tiktok_day"] = tday.isoformat()
            if tt == "inbox":
                cap = int(pc.get("tiktok_inbox_max", 5))
                same = [it for it in q["items"] if it.get("tiktok_day") == item["tiktok_day"]
                        and it.get("tiktok_post") and tt_via(it) == "inbox" and _pk(it) == key]
                room = len(same) < cap
                if tracks:
                    # черновики делим между треками дня поровну (5 на 3 трека → 2, 2, 1)
                    group = cid.rsplit("-", 1)[0] + "-"
                    mine = sum(1 for it in same if it.get("id", "").startswith(group))
                    room = room and mine < -(-cap // tracks)
                tt = "telegram"
                if room and media:
                    at = max(remind_at(pc, tday) - dt.timedelta(minutes=20), now + dt.timedelta(minutes=5))
                    try:
                        item["tiktok_post"] = publish.schedule(
                            "tiktok", media, caption(hook, pc, "tiktok", cid, cta), at, pc, draft=True, key="tt-" + cid,
                            account_id=route.get("tt_account"))
                        tt = "inbox"
                    except publish.PublishError as e:
                        problems.append("TikTok-черновик: %s — пришлю видео в Telegram" % e)
            elif tt == "direct":
                cap = int(pc.get("tiktok_direct_max", 15))
                pday = day or tday
                n = sum(1 for it in q["items"] if tt_via(it) == "direct" and _pk(it) == key
                        and it.get("tiktok_at") and dt.datetime.fromisoformat(it["tiktok_at"])
                        .astimezone(ig_tz(pc)).date() == pday)
                tt = "telegram"
                if media and n < cap:
                    at = grid_slot(q, pc, now, pday, slot, total, taken=taken_times(q, key, "tiktok_at"))
                    if at:
                        try:
                            item["tiktok_post"] = publish.schedule(
                                "tiktok", media, caption(hook, pc, "tiktok", cid, cta), at, pc, key="tt-" + cid,
                                account_id=route.get("tt_account"))
                            item["tiktok_at"] = at.isoformat()
                            item.pop("tiktok_day", None)       # выходит сам — в вечернюю сводку не нужен
                            tt = "direct"
                        except publish.PublishError as e:
                            problems.append("TikTok: %s — пришлю видео в Telegram" % e)
                elif media and n >= cap:
                    problems.append("TikTok: на этот день уже %d постов (больше не пропустит) — "
                                    "этот пришлю видео в Telegram" % cap)
            item["tt_via"] = tt
    if item.get("ig_via") or item.get("tiktok_day") or item.get("tiktok_at"):
        q["items"].append(item)
    return item, problems


def find(q, cid):
    for it in q["items"]:
        if it.get("id") == cid:
            return it
    return None


def describe(item, cfg):
    """«Instagram — пт 20.11 в 09:00 МСК · TikTok — черновик, подпись пришлю вечером пт 20.11»"""
    pc = project_cfg(cfg, _pk(item))
    parts = []
    via = ig_via(item)
    if via in ("zernio", "meta") and item.get("instagram_at"):
        at = dt.datetime.fromisoformat(item["instagram_at"]).astimezone(ig_tz(pc))
        parts.append("Instagram — %s в %s %s" % (day_label(at.date()), at.strftime("%H:%M"), tz_label(pc)))
    elif via == "telegram":
        parts.append("Instagram — вручную, видео пришлю вечером %s" % day_label(dt.date.fromisoformat(item["ig_day"])))
    tv = tt_via(item)
    if tv == "direct" and item.get("tiktok_at"):
        at = dt.datetime.fromisoformat(item["tiktok_at"]).astimezone(ig_tz(pc))
        parts.append("TikTok — сам, %s в %s %s" % (day_label(at.date()), at.strftime("%H:%M"), tz_label(pc)))
    elif item.get("tiktok_day"):
        d = day_label(dt.date.fromisoformat(item["tiktok_day"]))
        if tv == "inbox":
            parts.append("TikTok — черновик, подпись пришлю вечером %s" % d)
        else:
            parts.append("TikTok — вручную, видео пришлю вечером %s" % d)
    return " · ".join(parts) or "не в расписании"


def cancel(q, msg_id, on_remove=None):
    """Убирает из плана клипы, привязанные к сообщению. -> (сколько убрал, заметки)"""
    return cancel_items(q, [it for it in q["items"] if msg_id in (it.get("msg_id"), it.get("plan_msg_id"))],
                        on_remove)


def cancel_items(q, hit, on_remove=None):
    """Снимает посты и убирает клипы из плана. -> (сколько убрал, заметки)"""
    notes = []
    for it in hit:
        if it.get("instagram_post"):
            st = publish.status(it["instagram_post"]) if publish.enabled() else None
            if st in ("published", "publishing", "partial"):
                notes.append("«%s» в Instagram уже вышел — удалить можно только в приложении." % it.get("hook", ""))
            elif publish.enabled() and not publish.delete(it["instagram_post"]):
                notes.append("«%s»: Instagram не снялся, проверь в Zernio." % it.get("hook", ""))
        if it.get("ig_media"):
            notes.append("«%s» в Instagram уже вышел — удалить можно только в приложении." % it.get("hook", ""))
        if it.get("tiktok_post") and publish.enabled():
            if tt_via(it) == "direct" and publish.status(it["tiktok_post"]) in ("published", "publishing", "partial"):
                notes.append("«%s» в TikTok уже вышел — удалить можно только в приложении." % it.get("hook", ""))
            else:
                publish.delete(it["tiktok_post"])
        if on_remove:
            try:
                on_remove(it)
            except Exception:
                pass
    ids = {id(it) for it in hit}
    q["items"] = [it for it in q["items"] if id(it) not in ids]
    return len(hit), notes


def overview(q, cfg, now):
    """Текст для /plan."""
    ps = projects(cfg)
    lines = []
    for key, pc in ps.items():
        mine = [it for it in q["items"] if _pk(it) == key or not cfg.get("projects")]
        auto = sorted((it for it in mine if ig_via(it) in ("zernio", "meta") and it.get("instagram_at")
                       and not it.get("ig_media") and dt.datetime.fromisoformat(it["instagram_at"]) > now),
                      key=lambda it: it["instagram_at"])
        manual_ig = [it for it in mine if ig_via(it) == "telegram" and not it.get("ig_done")]
        days = OrderedDict()
        for it in sorted(mine, key=lambda it: tt_date(it, pc) or ""):
            d = tt_date(it, pc)
            if not d or it.get("tiktok_done"):
                continue
            if tt_via(it) == "direct" and dt.datetime.fromisoformat(it["tiktok_at"]) <= now:
                continue
            days.setdefault(d, []).append(it)
        if not auto and not days and not manual_ig:
            continue
        if len(ps) > 1:
            lines.append("\n▪️ %s" % (pc.get("name") or key))
        if auto:
            lines.append("Instagram (выйдет сам):")
            for it in auto:
                at = dt.datetime.fromisoformat(it["instagram_at"]).astimezone(ig_tz(pc))
                lines.append("• %s %s — %s" % (day_label(at.date()), at.strftime("%H:%M"), it.get("hook", "")))
        if manual_ig:
            n = len(manual_ig)
            lines.append("Instagram вручную: %d %s — видео пришлю вечером." % (n, _plural(n, "клип", "клипа", "клипов")))
        if days:
            lines.append("TikTok:")
            for day, its in days.items():
                kinds = Counter(tt_via(it) for it in its)
                how = ", ".join("%d %s" % (n, {"inbox": "черновиком", "direct": "сам",
                                                  "telegram": "вручную"}.get(k, k)) for k, n in kinds.items())
                lines.append("• %s — %s" % (day_label(dt.date.fromisoformat(day)), how))
    if not lines:
        return "🗓 Расписание пустое. Пришли трек — клипы встанут в план сами."
    return "\n".join(["🗓 Расписание (время — %s)" % tz_label(cfg)] + lines
                     + ["\nУбрать клип — ответь на него словом: отмена"])


# ------------------------------------------------------------- вечер

def due(q, cfg, now):
    """Пора ли вечерняя сводка. -> (сегодня, клипы для вечера) или None."""
    local = now.astimezone(my_tz(cfg))
    today = local.date().isoformat()
    if local.time() < dt.time(*hm(cfg.get("tiktok_time"))):
        return None
    if q.get("reminded") == today:
        return None
    items = [it for it in q["items"]
             if (it.get("tiktok_day") and it["tiktok_day"] <= today and not it.get("tiktok_done"))
             or (ig_via(it) == "telegram" and it.get("ig_day", "9") <= today and not it.get("ig_done"))]
    return today, items


def instagram_since(q, now):
    """Клипы Instagram (сами), которые по плану вышли после прошлой сводки (или за сутки)."""
    try:
        prev = dt.datetime.fromisoformat(q["reminded_at"])
    except Exception:
        prev = now - dt.timedelta(days=1)
    out = []
    for it in q["items"]:
        if ig_via(it) in ("zernio", "meta") and it.get("instagram_at"):
            at = dt.datetime.fromisoformat(it["instagram_at"])
            if prev < at <= now:
                out.append(it)
    return out


def tiktok_since(q, now):
    """Клипы TikTok, вышедшие сами (direct) после прошлой сводки."""
    try:
        prev = dt.datetime.fromisoformat(q["reminded_at"])
    except Exception:
        prev = now - dt.timedelta(days=1)
    return [it for it in q["items"] if tt_via(it) == "direct" and it.get("tiktok_at")
            and prev < dt.datetime.fromisoformat(it["tiktok_at"]) <= now]


# ------------------------------------------------------------- недельный режим: треки

def weekly(cfg):
    return bool(cfg.get("weekly", True))


def day_cap(cfg):
    """Лимит треков в день; 0 — без лимита."""
    try:
        return max(0, int(cfg.get("tracks_per_day") or 0))
    except Exception:
        return 0


def week_start(cfg, now):
    today = today_local(cfg, now)
    try:
        return max(dt.date.fromisoformat(str(cfg.get("week_start"))), today + dt.timedelta(days=1))
    except Exception:
        return today + dt.timedelta(days=1)


def build_at(cfg, day):
    """Когда собирать клипы для дня: накануне в build_time."""
    prev = day - dt.timedelta(days=1)
    h, m = hm(cfg.get("build_time"), "12:00")
    return dt.datetime(prev.year, prev.month, prev.day, h, m, tzinfo=my_tz(cfg))


def _day_tracks(q, day_iso, project=None):
    return [t for t in q.setdefault("tracks", []) if t.get("day") == day_iso and t.get("status") != "failed"
            and (project is None or _pk(t) == project)]


day_tracks = _day_tracks


def day_shape(q, day_iso, project=None):
    """(сколько треков проекта в дне, сколько клипов у самого большого) — для сетки слотов."""
    ts = _day_tracks(q, day_iso, project)
    n = max([len(ts)] + [t.get("index", 0) + 1 for t in ts])
    return n, max([1] + [int(t.get("count") or 1) for t in ts])


def _renumber(q, day_iso, project=None):
    for i, t in enumerate(sorted(_day_tracks(q, day_iso, project), key=lambda t: t.get("index", 0))):
        t["index"] = i


def free_day(q, cfg, now, project=None):
    """Первый день (с week_start и не раньше завтра), где у проекта есть место для трека."""
    pc = project_cfg(cfg, project or DEFAULT_PROJECT)
    start = week_start(pc, now)
    cap = day_cap(pc)
    for d in range(0, 400):
        day = start + dt.timedelta(days=d)
        if not cap or len(_day_tracks(q, day.isoformat(), project)) < cap:
            return day
    return None


def _next_index(q, day_iso, project, skip=None):
    return max([-1] + [o.get("index", 0) for o in _day_tracks(q, day_iso, project) if o is not skip]) + 1


def add_track(q, cfg, now, *, tid, file, voice, lyrics, phrase, count, title, msg_id, chat,
              project=None, now_flag=False):
    """Ставит трек в очередь. Без проекта — трек ждёт выбора аккаунта (status choose)."""
    q.setdefault("tracks", [])
    q["chat"] = chat
    for t in q["tracks"]:
        if t["id"] == tid:
            return t
    t = {"id": tid, "file_id": file.get("file_id"), "file_name": file.get("file_name"),
         "file_size": file.get("file_size"), "voice": bool(voice), "lyrics": lyrics, "phrase": phrase,
         "count": count, "title": title, "msg_id": msg_id, "day": None, "index": 0,
         "status": "choose", "attempts": 0, "added": now.isoformat(), "project": None}
    if now_flag:
        t["now"] = True
    q["tracks"].append(t)
    if project:
        assign_track(q, cfg, now, t, project)
    return t


def assign_track(q, cfg, now, t, project):
    """Трек → проект и день. «Сразу» — на сегодня (соберётся в ближайший запуск)."""
    if t.get("status") not in ("choose", "waiting"):
        return t
    old_day, old_project = t.get("day"), t.get("project")
    t["project"] = project
    t["day"] = None
    if t.get("now"):
        day = today_local(cfg, now)
    else:
        day = free_day(q, cfg, now, project)
    t["day"] = day.isoformat()
    t["index"] = _next_index(q, t["day"], project, skip=t)
    t["status"] = "waiting"
    if old_day:
        _renumber(q, old_day, old_project)
    return t


def rehome(q, cfg, now):
    """Ожидающие треки — на ближайший подходящий день своего проекта: если их день прошёл,
    а клипы так и не собрались, или раньше освободилось место. -> список перенесённых треков"""
    today = today_local(cfg, now).isoformat()
    moved = []
    waiting = sorted((t for t in q.setdefault("tracks", []) if t.get("status") == "waiting"),
                     key=lambda t: (t.get("day") or "", t.get("index", 0)))
    for t in waiting:
        old = t.get("day") or ""
        if t.get("now") and old >= today:
            continue
        t["day"] = "0000-00-00"
        day = free_day(q, cfg, now, _pk(t))
        new = day.isoformat() if day else old
        if old >= today and new >= old:
            t["day"] = old
            continue
        t["day"] = new
        t["index"] = _next_index(q, new, _pk(t), skip=t)
        if old:
            _renumber(q, old, _pk(t))
        moved.append(t)
    return moved


def due_builds(q, cfg, now):
    """Треки, которым пора собирать клипы (по дням и порядку)."""
    rehome(q, cfg, now)
    out = [t for t in q.setdefault("tracks", [])
           if t.get("status") == "waiting" and t.get("day")
           and now >= build_at(cfg, dt.date.fromisoformat(t["day"]))]
    return sorted(out, key=lambda t: (t["day"], t.get("index", 0), _pk(t)))


def cancel_track(q, msg_id):
    """Убирает из очереди ещё не собранный трек. -> его запись или None"""
    for t in list(q.setdefault("tracks", [])):
        if msg_id in (t.get("msg_id"), t.get("note_id")):
            if t.get("status") in ("waiting", "choose"):
                q["tracks"].remove(t)
                if t.get("day"):
                    _renumber(q, t["day"], _pk(t))
                return t
    return None


def track_by_msg(q, msg_id):
    for t in q.setdefault("tracks", []):
        if msg_id in (t.get("msg_id"), t.get("note_id")):
            return t
    return None


def pending_tracks(q):
    return [t for t in q.setdefault("tracks", []) if t.get("status") == "choose"]


def short_day(q, cfg, now):
    """Накануне после build_time: у каких проектов на завтра треков меньше нормы (один раз в день).
    -> (завтра, [(ключ, есть, лимит)]) или None"""
    tz = my_tz(cfg)
    tomorrow = now.astimezone(tz).date() + dt.timedelta(days=1)
    if tomorrow < week_start(cfg, now - dt.timedelta(days=1)) or now < build_at(cfg, tomorrow):
        return None
    if q.get("short_alert") == tomorrow.isoformat():
        return None
    short = []
    for key, pc in projects(cfg).items():
        if pc.get("skip_alerts"):
            continue
        have = len(_day_tracks(q, tomorrow.isoformat(), key if cfg.get("projects") else None))
        if have < max(1, day_cap(pc)):
            short.append((key, have, day_cap(pc)))
    if not short:
        return None
    return tomorrow, short


def week_overview(q, cfg, now):
    tz = my_tz(cfg)
    start = max(now.astimezone(tz).date(), week_start(cfg, now - dt.timedelta(days=1)))
    ps = projects(cfg)
    per = int(cfg.get("clips_per_track", 3))
    h, m = hm(cfg.get("build_time"), "12:00")
    lines = ["🗓 Неделя (по %d %s с трека, клипы на день собираю накануне в %02d:%02d)" % (
        per, _plural(per, "клип", "клипа", "клипов"), h, m)]
    for key, pc in ps.items():
        if len(ps) > 1:
            lines.append("\n▪️ %s" % (pc.get("name") or key))
        cap = day_cap(pc)
        shown = False
        for d in range(7):
            day = start + dt.timedelta(days=d)
            ts = sorted(_day_tracks(q, day.isoformat(), key if cfg.get("projects") else None),
                        key=lambda t: t.get("index", 0))
            if not ts and not cap:
                continue
            shown = True
            names = ", ".join("«%s»%s" % (t["title"], " ✔" if t.get("status") == "built" else "") for t in ts) or "—"
            if cap:
                missing = max(0, cap - len(ts))
                mark, tail = ("✅" if not missing else "⚠️"), ((" · нужно ещё %d" % missing) if missing else "")
            else:
                clips = sum(int(t.get("count") or per) for t in ts)
                mark, tail = "✅", " · %d %s" % (clips, _plural(clips, "клип", "клипа", "клипов"))
            lines.append("%s %s: %s%s" % (mark, day_label(day), names, tail))
        if not shown:
            lines.append("очередь пустая — пришли треки")
    pend = pending_tracks(q)
    if pend:
        lines.append("\n❔ Ждут выбора аккаунта: %s — нажми кнопку под треком." % ", ".join(
            "«%s»" % t["title"] for t in pend))
    lines.append("\n✔ — клипы уже собраны. Новый трек встаёт на ближайший день.")
    lines.append("Убрать трек — ответь на него словом: отмена.")
    if len(ps) > 1:
        lines.append("Перенести трек к другому аккаунту — ответь на него названием аккаунта (пока клипы не собраны).")
    return "\n".join(lines)


def find_track(q, tid):
    for t in q.setdefault("tracks", []):
        if t["id"] == tid:
            return t
    return None
