#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
insights.py — статистика Instagram из Zernio: какие треки, части песни и призывы в подписи
работают лучше. Бот раз в сутки забирает цифры по своим постам, считает средние просмотры
на ролик для каждого трека и чаще ставит в ротацию сильные треки (слабые — реже).

Всё хранится в library.json:
  lib["posts"][id поста Zernio] = {project, track, cta, part, day, views, reach, likes, saves, shares, ...}
  track["score"] = {"posts", "views", "w"} — средние просмотры и вес в ротации (0.5–2).
"""

import datetime as dt
import statistics

import publish

KEEP_DAYS = 45
MIN_AGE_H = 24          # ролик моложе суток ещё набирает — в оценку не берём
MIN_POSTS = 2           # меньше роликов — вес трека 1
W_MIN, W_MAX = 0.5, 2.0


def record(lib, item, project, day_iso):
    """Запоминает пост Instagram, чтобы потом сопоставить его статистику с треком."""
    pid = item.get("instagram_post")
    if not pid:
        return
    lib.setdefault("posts", {})[pid] = {
        "project": project, "track": item.get("track"), "cta": item.get("cta") or "",
        "part": item.get("part") or "Припев", "day": day_iso, "at": item.get("instagram_at"),
        "opening": item.get("opening") or "как раньше"}


def sync(lib, now, days=30, max_pages=8):
    """Забирает статистику постов из Zernio. -> сколько постов обновлено (None — ошибка)."""
    posts = lib.setdefault("posts", {})
    if not posts or not publish.enabled():
        return 0
    frm = (now - dt.timedelta(days=days)).date().isoformat()
    n = 0
    for page in range(1, max_pages + 1):
        try:
            code, res = publish._api("GET", "/analytics?platform=instagram&source=late&limit=40&page=%d&fromDate=%s"
                                     % (page, frm), timeout=60)
        except Exception:
            return None
        if code != 200:
            return None if page == 1 else n
        for p in (res or {}).get("posts") or []:
            rec = posts.get(p.get("latePostId")) or posts.get(p.get("_id"))
            a = p.get("analytics") or {}
            if not rec:
                continue
            for k in ("views", "reach", "likes", "comments", "shares", "saves"):
                rec[k] = int(a.get(k) or 0)
            rec["watch"] = a.get("igReelsAvgWatchTime")            # мс
            rec["skip"] = a.get("reelsSkipRate")                    # % ушедших в первые 3 с
            rec["dur"] = a.get("videoDurationSeconds")
            rec["published"] = p.get("publishedAt") or rec.get("at")
            n += 1
        pg = (res or {}).get("pagination") or {}
        if page >= int(pg.get("pages") or 1):
            break
    edge = (now - dt.timedelta(days=KEEP_DAYS)).date().isoformat()
    lib["posts"] = {k: v for k, v in posts.items() if (v.get("day") or "") >= edge}
    lib["stats_synced"] = now.isoformat()
    return n


def _mature(rec, now):
    if "views" not in rec:
        return False
    try:
        at = dt.datetime.fromisoformat((rec.get("published") or rec.get("at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return now - at >= dt.timedelta(hours=MIN_AGE_H)


def rows(lib, project, now, days=None):
    edge = (now - dt.timedelta(days=days)).date().isoformat() if days else ""
    return [r for r in lib.get("posts", {}).values()
            if r.get("project") == project and _mature(r, now) and (r.get("day") or "") >= edge]


def score(lib, project, now):
    """Средние просмотры на ролик по трекам и вес в ротации. Пишет в track["score"]."""
    by = {}
    for r in rows(lib, project, now, days=30):
        if r.get("track"):
            by.setdefault(r["track"], []).append(r["views"])
    avgs = {tid: sum(v) / len(v) for tid, v in by.items() if len(v) >= MIN_POSTS}
    med = statistics.median(avgs.values()) if avgs else 0
    out = {}
    for t in lib.get("tracks", []):
        if t.get("project") != project:
            continue
        v = by.get(t["id"], [])
        w = 1.0
        if t["id"] in avgs and med > 0:
            w = max(W_MIN, min(W_MAX, avgs[t["id"]] / med))
        t["score"] = {"posts": len(v), "views": round(sum(v) / len(v), 1) if v else None, "w": round(w, 2)}
        out[t["id"]] = w
    return out


def weights(lib, project):
    return {t["id"]: (t.get("score") or {}).get("w", 1.0) for t in lib.get("tracks", [])
            if t.get("project") == project}


def _fmt(n):
    return "{:,}".format(int(round(n))).replace(",", " ")


def report(lib, project, name, now, days=7):
    """Текст отчёта по аккаунту (HTML для Telegram) или None, если цифр ещё нет."""
    import html
    esc = lambda s: html.escape(s or "", quote=False)
    rs = rows(lib, project, now, days=days)
    if not rs:
        return None
    titles = {t["id"]: t["title"] for t in lib.get("tracks", [])}
    total = sum(r["views"] for r in rs)
    avg = total / len(rs)
    lines = ["Instagram: %d %s, %s просмотров (в среднем %s на ролик)" % (
        len(rs), _pl(len(rs), "ролик", "ролика", "роликов"), _fmt(total), _fmt(avg))]
    sk, wp = _skip(rs), _watch_pct(rs)
    if sk is not None:
        lines.append("Начало: %d%% листают дальше в первые 3 секунды%s" % (
            round(sk), (", досматривают в среднем %d%% ролика" % round(wp)) if wp is not None else ""))
    dead = [r for r in rs if r["views"] < 30]
    if dead:
        lines.append("🧊 Почти без показов (меньше 30): %d из %d" % (len(dead), len(rs)))
    by = {}
    for r in rs:
        if r.get("track") in titles:
            by.setdefault(r["track"], []).append(r)
    ranked = sorted(((sum(x["views"] for x in v) / len(v), tid, len(v)) for tid, v in by.items()), reverse=True)
    if ranked and avg and ranked[0][0] >= 1.2 * avg:
        top = [x for x in ranked[:3] if x[0] >= 1.1 * avg]
        lines.append("🔥 Лучше всех: " + "; ".join(
            "«%s» — %s на ролик (×%s)" % (esc(titles[tid]), _fmt(a), _dec(a / avg)) for a, tid, n in top))
    elif ranked:
        lines.append("Треки пока идут ровно, явного лидера нет.")
    star = [x for x in ranked if avg and x[0] >= 1.8 * avg and x[2] >= 3]
    if star:
        lines.append("🚀 Кандидат на релиз: «%s» — заходит заметно лучше остальных" % esc(titles[star[0][1]]))
    weak = [x for x in ranked if x[2] >= 3]
    if len(weak) >= 4 and avg and weak[-1][0] < 0.5 * avg:
        lines.append("🐢 Слабее всех: «%s» — %s на ролик, бот ставит его реже" % (
            esc(titles[weak[-1][1]]), _fmt(weak[-1][0])))
    # призывы в подписи: сохранения + репосты на 100 просмотров
    lines += opening_lines(lib, project, now)
    lines += cta_lines(lib, project, now, esc)
    # части песни
    by_part = {}
    for r in rows(lib, project, now, days=max(days, 21)):
        by_part.setdefault("припев" if (r.get("part") or "Припев").startswith("Припев") else "другие части", []).append(r)
    if len(by_part) == 2 and all(len(v) >= 3 for v in by_part.values()):
        lines.append("🎵 Части песни (просмотров на ролик): " + "; ".join(
            "%s — %s" % (k, _fmt(sum(x["views"] for x in v) / len(v))) for k, v in sorted(by_part.items())))
    return "\n".join(lines)


def _skip(rs):
    v = [float(r["skip"]) for r in rs if r.get("skip") is not None]
    return sum(v) / len(v) if v else None


def _watch_pct(rs):
    v = [100.0 * float(r["watch"]) / 1000 / float(r["dur"]) for r in rs
         if r.get("watch") is not None and r.get("dur")]
    return sum(v) / len(v) if v else None


def opening_lines(lib, project, now, days=28, min_posts=4):
    """Тест начала клипа: «сразу» (строка с первого кадра) против «как раньше»."""
    by = {}
    for r in rows(lib, project, now, days=days):
        if r.get("skip") is not None:
            by.setdefault(r.get("opening") or "как раньше", []).append(r)
    if len(by) < 2 or any(len(v) < min_posts for v in by.values()):
        return []
    out = ["🎬 Начало клипа за 4 недели (листают в первые 3 с · досматривают · просмотры на ролик):"]
    for name in ("сразу", "как раньше"):
        v = by.get(name)
        if v:
            wp = _watch_pct(v)
            out.append("• %s — %d%% · %s · %s" % (name, round(_skip(v)), ("%d%%" % round(wp)) if wp is not None else "—",
                                                 _fmt(sum(x["views"] for x in v) / len(v))))
    a, b = by.get("сразу"), by.get("как раньше")
    if a and b and len(a) >= 8 and len(b) >= 8:
        d = _skip(b) - _skip(a)
        if d >= 5:
            out.append("Новое начало держит лучше — можно включить его для всех (opening: new в settings.json).")
        elif d <= -5:
            out.append("Старое начало держит лучше — новое можно выключить (opening: old).")
    return out


def cta_lines(lib, project, now, esc, days=28, min_posts=4):
    """Призывы в подписи за 4 недели: просмотры на ролик и сохранения+репосты на 100 просмотров.
    Призыв может поднимать сохранения, но срезать показы (Instagram не любит явные просьбы) —
    поэтому рядом всегда «без призыва» для сравнения."""
    by = {}
    for r in rows(lib, project, now, days=days):
        by.setdefault(r.get("cta") or "", []).append(r)
    cmp_ = [(c, v) for c, v in by.items() if len(v) >= min_posts]
    if len(cmp_) < 2:
        return []
    views = lambda v: sum(x["views"] for x in v) / len(v)
    rate = lambda v: (100.0 * sum(x.get("saves", 0) + x.get("shares", 0) for x in v) / sum(x["views"] for x in v)
                      if sum(x["views"] for x in v) else 0)
    base = dict(cmp_).get("")
    cmp_.sort(key=lambda cv: (rate(cv[1]), views(cv[1])), reverse=True)
    out = ["💬 Призывы за 4 недели (просмотры на ролик · сохранения и репосты на 100 просмотров):"]
    for c, v in cmp_:
        mark = ""
        if base and c and views(v) < 0.75 * views(base):
            mark = " ⚠️ меньше показов, чем без призыва"
        out.append("• %s — %s · %s%s" % (("«%s»" % esc(c)) if c else "без призыва", _fmt(views(v)), _dec(rate(v)), mark))
    wait = len([c for c in by if len(by[c]) < min_posts])
    if wait:
        out.append("(ещё %d — мало роликов, покажу позже)" % wait)
    return out


def _dec(x):
    return ("%.1f" % x).replace(".", ",")


def _pl(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many
