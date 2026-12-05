#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
library.py — библиотека треков для автопилота.

Каждый присланный трек остаётся здесь навсегда (library.json, его сохраняет workflow).
Каждый день бот берёт для каждого аккаунта один трек и делает из него клипы:
  1) сначала новинки — по очереди, в том порядке, в каком ты их прислала;
  2) новинок нет — трек, который дольше всех не выходил (вчерашний не повторяется,
     если в библиотеке есть другие).
Так дни без клипов не бывают, даже если долго ничего не присылать.
"""

import os
import json

HERE = os.path.dirname(os.path.abspath(__file__))
LIB_PATH = os.path.join(HERE, "library.json")


def load():
    try:
        with open(LIB_PATH, encoding="utf-8") as f:
            lib = json.load(f)
    except Exception:
        lib = {}
    if not isinstance(lib, dict):
        lib = {}
    lib.setdefault("tracks", [])
    for t in lib["tracks"]:
        t.setdefault("uses", [])
        t.setdefault("status", "active" if t.get("project") else "choose")
    return lib


def save(lib):
    with open(LIB_PATH, "w", encoding="utf-8") as f:
        json.dump(lib, f, ensure_ascii=False, indent=1)


def find(lib, tid):
    for t in lib["tracks"]:
        if t["id"] == tid:
            return t
    return None


def by_msg(lib, msg_id):
    if not msg_id:
        return None
    for t in lib["tracks"]:
        if msg_id in (t.get("msg_id"), t.get("note_id")):
            return t
    return None


def add(lib, *, tid, file, voice, lyrics, phrase, title, msg_id, added, project=None):
    for t in lib["tracks"]:
        if t["id"] == tid:
            return t
    t = {"id": tid, "file_id": file.get("file_id"), "file_unique_id": file.get("file_unique_id"),
         "file_name": file.get("file_name"), "file_size": file.get("file_size"), "voice": bool(voice),
         "lyrics": lyrics, "phrase": phrase, "title": title, "msg_id": msg_id, "added": added,
         "project": project, "status": "active" if project else "choose", "uses": []}
    lib["tracks"].append(t)
    return t


def assign(t, project):
    t["project"] = project
    if t.get("status") == "choose":
        t["status"] = "active"
    return t


def remove(lib, t):
    lib["tracks"] = [x for x in lib["tracks"] if x is not t]


def active(lib, project):
    return [t for t in lib["tracks"] if t.get("project") == project and t.get("status") == "active"]


def pending(lib):
    return [t for t in lib["tracks"] if t.get("status") == "choose"]


def is_fresh(t):
    return not t.get("uses")


def fresh_queue(lib, project, planned=()):
    """Новинки проекта по очереди (ещё ни разу не выходили и не стоят в плане), «сразу» — первыми."""
    return sorted((t for t in active(lib, project) if is_fresh(t) and t["id"] not in planned),
                  key=lambda t: (not t.get("priority"), t.get("added") or "", t["id"]))


def trim(lib, project, cap, keep=None):
    """Оставляет у проекта не больше cap треков: убирает самые старые по дате добавления."""
    act = sorted(active(lib, project), key=lambda t: (t.get("added") or "", t["id"]))
    removed = []
    while len(act) > cap:
        victim = next((t for t in act if t is not keep), None)
        if victim is None:
            break
        act.remove(victim)
        remove(lib, victim)
        removed.append(victim)
    return removed


def pick(lib, project, planned=(), avoid=(), day=None, weights=None):
    """Трек: первая новинка, иначе тот, что дольше всех не выходил.
    planned — треки, уже стоящие в плане на эти дни; avoid — нельзя (сломанные и т. п.).
    weights {id: 0.5…2} — по статистике: сильный трек возвращается раньше, слабый — позже."""
    fresh = [t for t in fresh_queue(lib, project, planned) if t["id"] not in avoid]
    if fresh:
        return fresh[0]
    pool = [t for t in active(lib, project) if t["id"] not in avoid and t["id"] not in planned]
    if not pool:                                   # в библиотеке мало треков — разрешаем повтор
        pool = [t for t in active(lib, project) if t["id"] not in avoid] or active(lib, project)
    if not pool:
        return None
    if day and weights:
        import datetime as dt
        d0 = dt.date.fromisoformat(day)

        def wait(t):
            gap = (d0 - dt.date.fromisoformat(max(t["uses"]))).days if t["uses"] else 999
            return gap * float(weights.get(t["id"], 1.0))
        return max(pool, key=lambda t: (wait(t), -len(t["uses"]), [-ord(c) for c in (t.get("added") or "")]))
    return min(pool, key=lambda t: (max(t["uses"]) if t["uses"] else "", len(t["uses"]),
                                    t.get("added") or "", t["id"]))


def mark_used(t, day_iso):
    if day_iso not in t["uses"]:
        t["uses"].append(day_iso)
        t["uses"].sort()


def stats(lib, project):
    act = active(lib, project)
    return {"total": len(act), "fresh": sum(1 for t in act if is_fresh(t)),
            "paused": sum(1 for t in lib["tracks"] if t.get("project") == project and t.get("status") == "paused")}
