#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
storage.py — где лежат готовые клипы до вечера.

Клипы собираются накануне, а в Telegram приходят вечером в день выхода. До этого
они лежат в релизе «media» этого репозитория (GitHub Releases); после отправки
бот их удаляет. Нужен GITHUB_TOKEN — его даёт сам workflow.
"""

import os
import json
import shutil
import urllib.parse
import urllib.request
import urllib.error

GH_API = "https://api.github.com"
GH_UPLOADS = "https://uploads.github.com"
MEDIA_TAG = "media"


class StorageError(Exception):
    pass


def _repo():
    return (os.environ.get("GITHUB_REPOSITORY") or "").strip()


def _token():
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def enabled():
    return bool(_repo() and _token())


def _req(method, url, body=None, data=None, headers=None, timeout=120):
    h = {"Authorization": "Bearer " + _token(), "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "clip-bot"}
    h.update(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt.strip() else {})
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(txt)
        except Exception:
            return e.code, {"message": txt[:300]}
    except Exception as e:
        raise StorageError("сеть: %s" % e)


_RELEASE = {}


def _release_id():
    if "id" in _RELEASE:
        return _RELEASE["id"]
    repo = _repo()
    code, res = _req("GET", "%s/repos/%s/releases/tags/%s" % (GH_API, repo, MEDIA_TAG))
    if code != 200:
        code, res = _req("POST", "%s/repos/%s/releases" % (GH_API, repo), body={
            "tag_name": MEDIA_TAG, "name": "media — клипы до отправки", "prerelease": True,
            "body": "Служебный релиз клип-бота: готовые клипы лежат здесь до вечера и потом удаляются. "
                    "Не удаляй релиз."})
        if code not in (200, 201):
            raise StorageError("GitHub: не смог создать релиз media (%s): %s" % (code, (res or {}).get("message", "")))
    _RELEASE["id"] = res["id"]
    return res["id"]


def _find(rid, name):
    code, res = _req("GET", "%s/repos/%s/releases/%s/assets?per_page=100" % (GH_API, _repo(), rid))
    if code == 200:
        for a in res or []:
            if a.get("name") == name:
                return a
    return None


def put(path, name):
    """Кладёт клип в релиз media. -> {'id', 'url'}"""
    if not enabled():
        raise StorageError("нет GITHUB_TOKEN — проверь файл workflow")
    rid = _release_id()
    with open(path, "rb") as f:
        data = f.read()
    url = "%s/repos/%s/releases/%s/assets?name=%s" % (GH_UPLOADS, _repo(), rid, urllib.parse.quote(name))
    code, res = _req("POST", url, data=data, headers={"Content-Type": "video/mp4"}, timeout=600)
    if code == 422:                       # такой файл уже есть — заменяем
        old = _find(rid, name)
        if old:
            drop(old["id"])
            code, res = _req("POST", url, data=data, headers={"Content-Type": "video/mp4"}, timeout=600)
    if code not in (200, 201):
        raise StorageError("GitHub: клип не сохранился (%s): %s" % (code, (res or {}).get("message", "")))
    return {"id": res["id"], "url": res["browser_download_url"]}


def get(asset, dest):
    """Скачивает клип из релиза в dest."""
    req = urllib.request.Request(asset["url"], headers={"User-Agent": "clip-bot"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        raise StorageError("не скачал клип: %s" % e)
    return dest


def drop(asset_id):
    if not enabled() or not asset_id:
        return False
    code, _ = _req("DELETE", "%s/repos/%s/releases/assets/%s" % (GH_API, _repo(), asset_id))
    return code in (204, 404)


def sweep(keep_ids, older_than_days=2):
    """Удаляет из релиза ролики старше older_than_days, которых нет в keep_ids."""
    import datetime as dt
    if not enabled():
        return 0
    rid = _release_id()
    code, res = _req("GET", "%s/repos/%s/releases/%s/assets?per_page=100" % (GH_API, _repo(), rid))
    if code != 200:
        raise StorageError("GitHub: список роликов (%s)" % code)
    edge = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=older_than_days)
    n = 0
    for a in res or []:
        try:
            made = dt.datetime.fromisoformat(a["created_at"].replace("Z", "+00:00"))
        except Exception:
            continue
        if a["id"] not in keep_ids and made < edge and drop(a["id"]):
            n += 1
    return n
