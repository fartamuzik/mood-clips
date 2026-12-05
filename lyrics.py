#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lyrics.py — разбор полного текста песни на части (куплеты, припев, бридж) и чистка.

Присылаешь боту весь текст песни → он показывает кнопки по частям → «Припев» →
получаешь только строки припева: по одной в строке, без пустых строк и запятых, в том же
порядке. Остальные части (куплеты) бот запоминает и иногда делает клипы из них.
"""

import re

# Названия частей — и русские, и подсказки Suno: [Chorus: dark piano, deep vocal], [Final Chorus],
# [Verse 2: 808 bass], [Pre Chorus], [Hook]… Порядок важен: «pre-chorus» раньше «chorus».
PARTS = [
    (r"pre[- ]?chorus|пред-?припев|пре-?припев", "Предприпев"),
    (r"post[- ]?chorus|пост-?припев", "Постприпев"),
    (r"chorus|refrain|hook|припев|рефрен|хук", "Припев"),
    (r"verse|куплет", "Куплет"),
    (r"bridge|бридж|переход", "Бридж"),
    (r"outro|аутро|coda|кода", "Аутро"),
    (r"intro|интро", "Интро"),
]
# части без слов — после них текст до следующего названия не приклеиваем к предыдущей части
INSTR = re.compile(r"instrumental|break|drop|solo|interlude|build|fade|\bend\b|проигрыш|соло|брейк|дроп|"
                   r"инструментал|конец", re.I)
BRACKET_RE = re.compile(r"^\s*\[([^\]]*)\]\s*$")
PAREN_RE = re.compile(r"^\s*\(([^)]*)\)\s*$")
PLAIN_RE = re.compile(r"^\s*(?P<w>[^\W\d_]+(?:[- ][^\W\d_]{2,})?)\s*(?P<n>\d+)?\s*(?:[xх×]\s*\d+)?\s*:?\s*$", re.I)


def _part_in(text):
    """Название части внутри тега -> (имя, номер) или None."""
    best = None
    for pat, name in PARTS:
        m = re.search(r"(?<![^\W\d_])(?:%s)(?![^\W\d_])\s*(\d+)?" % pat, text, re.I)
        if m and (best is None or (name in ("Предприпев", "Постприпев") and best[2] not in ("Предприпев", "Постприпев"))
                  or (m.start() < best[0] and best[2] not in ("Предприпев", "Постприпев"))):
            best = (m.start(), m.group(1), name)
    if not best:
        return None
    if INSTR.search(text[:best[0]]):          # [Instrumental Chorus] — без слов
        return None
    return best[2], best[1]


def header(line):
    """Строка-заголовок части? -> ("part", имя, номер) | ("stop",) | ("tag",) | None (обычная строка)."""
    m = BRACKET_RE.match(line)
    if m:
        inner = m.group(1)
        got = _part_in(inner)
        if got:
            return ("part",) + got
        return ("stop",) if INSTR.search(inner) else ("tag",)   # [Male Vocal], [Whisper] — просто пометка
    m = PAREN_RE.match(line)
    if m:
        got = _part_in(m.group(1))
        return ("part",) + got if got and len(m.group(1)) <= 40 else None
    m = PLAIN_RE.match(line)                  # «Припев:», «Куплет 2», «Chorus x2» — без скобок
    if m:
        for pat, name in PARTS:
            if re.fullmatch(pat, m.group("w"), re.I):
                return ("part", name, m.group("n"))
    return None


def _norm(line):
    return re.sub(r"[^\w]+", " ", line.lower().replace("ё", "е")).strip()


def clean_line(line):
    """Строка без запятых и точек, без лишних пробелов; ?!… остаются."""
    s = re.sub(r"\s*\[[^\]]*\]\s*", " ", line)            # [пометки Suno] внутри строки
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)                # (подпевки, эхо)
    s = re.sub(r"\*[^*]*\*", " ", s)                       # *whisper*
    s = re.sub(r"(?<!\.)\.(?!\.)", " ", s)                 # одиночные точки (многоточие остаётся)
    s = s.replace(",", " ").replace(";", " ")
    s = re.sub(r"\s+", " ", s).strip(" -—:")
    return s


def looks_like_lyrics(text):
    """Похоже на текст песни: несколько строк, не команда, не ссылка."""
    rows = [r for r in (text or "").replace("\r", "\n").split("\n") if r.strip() and not BRACKET_RE.match(r)]
    if len(rows) < 4 or (text or "").strip().startswith("/") or "http" in (text or ""):
        return False
    return sum(1 for r in rows if len(r.strip()) <= 80) >= len(rows) * 0.8


def sections(text):
    """-> [{"name": "Припев", "lines": [...]}] — части песни по порядку, повторы припева склеены."""
    rows = (text or "").replace("\r", "\n").split("\n")
    out, cur = [], None
    heads = [header(r) for r in rows]
    tagged = any(h and h[0] == "part" for h in heads)
    if tagged:
        counters = {}
        for r, h in zip(rows, heads):
            if h and h[0] == "tag":
                continue
            if h and h[0] == "stop":
                cur = None
                continue
            if h:
                base, num = h[1], h[2]
                cur = {"name": base, "lines": []}
                if base == "Куплет":
                    counters[base] = counters.get(base, 0) + 1
                    cur["name"] = "Куплет %s" % (num or counters[base])
                out.append(cur)
                continue
            if cur is None:
                if not r.strip() or not clean_line(r):
                    continue
                cur = {"name": "Начало" if not out else "Часть", "lines": []}
                out.append(cur)
            if r.strip():
                c = clean_line(r)
                if c:
                    cur["lines"].append(c)
    else:
        blocks, block = [], []
        for r in rows + [""]:
            if r.strip():
                c = clean_line(r)
                if c:
                    block.append(c)
            elif block:
                blocks.append(block)
                block = []
        key = lambda b: tuple(_norm(x) for x in b)
        counts = {}
        for b in blocks:
            counts[key(b)] = counts.get(key(b), 0) + 1
        chorus = max(counts, key=lambda k: (counts[k], len(k))) if counts else None
        if chorus is not None and counts[chorus] < 2:
            chorus = None
        n = 0
        for b in blocks:
            if chorus is not None and key(b) == chorus:
                out.append({"name": "Припев", "lines": b})
            else:
                n += 1
                out.append({"name": "Куплет %d" % n if chorus is not None else "Часть %d" % n, "lines": b})
    # убрать пустые и повторы одинаковых частей (припев встречается один раз)
    seen, res = set(), []
    for s in out:
        if not s["lines"]:
            continue
        sig = (s["name"].split()[0], tuple(_norm(x) for x in s["lines"]))
        if sig in seen:
            continue
        seen.add(sig)
        if any(x["name"] == s["name"] for x in res):
            k = 2
            while any(x["name"] == "%s %d" % (s["name"], k) for x in res):
                k += 1
            s = dict(s, name="%s %d" % (s["name"], k))
        res.append(s)
    return res


def chorus_of(secs):
    for s in secs:
        if s["name"].startswith("Припев"):
            return s
    return None


def same_text(a, b):
    """Один и тот же текст (без учёта знаков и регистра)."""
    na = [_norm(x) for x in (a or "").split("\n") if _norm(x)]
    nb = [_norm(x) for x in (b or "").split("\n") if _norm(x)]
    return bool(na) and na == nb
