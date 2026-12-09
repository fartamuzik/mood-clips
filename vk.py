"""ВКонтакте: вход через VK ID (OAuth 2.1 + PKCE) и вызовы API.

Как подключается:
  1) бот присылает ссылку id.vk.com/authorize (link);
  2) ты входишь и разрешаешь доступ — ВК открывает пустую страницу oauth.vk.com/blank.html?code=…;
  3) ты присылаешь адрес этой страницы боту — он меняет код на токены (exchange).

Токены живут в queue.json, а репозиторий публичный, поэтому они там только в зашифрованном виде
(seal/unseal; ключ получается из секрета TG_TOKEN и в репозиторий не попадает). Код PKCE тоже
выводится из секрета, так что по публичным файлам вход не повторить.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request

AUTH_URL = "https://id.vk.com/authorize"
TOKEN_URL = "https://id.vk.com/oauth2/auth"
API_URL = "https://api.vk.com/method/"
API_V = "5.199"
REDIRECT = "https://oauth.vk.com/blank.html"
SCOPE = "vkid.personal_info video wall groups"


class VkError(Exception):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


def _secret():
    s = os.environ.get("TG_TOKEN", "").strip()
    if not s:
        raise VkError("нет секрета TG_TOKEN")
    return s.encode()


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _prf(label, data):
    return hmac.new(_secret(), label + data, hashlib.sha256).digest()


# ------------------------------------------------------------- шифрование токенов

def seal(obj):
    """dict -> строка, которую можно хранить в публичном репозитории."""
    data = json.dumps(obj, ensure_ascii=False).encode()
    nonce = secrets.token_bytes(16)
    stream = b""
    i = 0
    while len(stream) < len(data):
        stream += _prf(b"vk-enc", nonce + i.to_bytes(4, "big"))
        i += 1
    ct = bytes(a ^ b for a, b in zip(data, stream))
    tag = _prf(b"vk-mac", nonce + ct)[:16]
    return _b64(nonce + ct + tag)


def unseal(text):
    try:
        raw = _unb64(text)
    except Exception:
        raise VkError("повреждены сохранённые данные ВК")
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    if len(raw) < 33 or not hmac.compare_digest(tag, _prf(b"vk-mac", nonce + ct)[:16]):
        raise VkError("не получается прочитать сохранённый вход в ВК (сменился TG_TOKEN?) — подключи заново: /vk")
    stream = b""
    i = 0
    while len(stream) < len(ct):
        stream += _prf(b"vk-enc", nonce + i.to_bytes(4, "big"))
        i += 1
    return json.loads(bytes(a ^ b for a, b in zip(ct, stream)).decode())


# ------------------------------------------------------------- вход

def new_state():
    return secrets.token_hex(16)


def verifier(state):
    return _b64(_prf(b"vk-pkce:", state.encode()))          # 43 символа, как требует PKCE


def link(client_id, state):
    challenge = _b64(hashlib.sha256(verifier(state).encode()).digest())
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "scope": SCOPE, "redirect_uri": REDIRECT,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    }, quote_via=urllib.parse.quote)


def parse_redirect(text):
    """Из присланного адреса blank.html достаёт code, state, device_id (и в ?…, и в #…)."""
    m = None
    for word in (text or "").split():
        if "blank.html" in word and "code" in word:
            m = word
            break
    if not m:
        return None
    u = urllib.parse.urlsplit(m.strip("<>()\"'"))
    out = {}
    for part in (u.query, u.fragment):
        for k, v in urllib.parse.parse_qsl(part):
            out[k] = v
    if out.get("payload"):                                   # иногда VK ID кладёт всё в payload=JSON
        try:
            out.update(json.loads(out["payload"]))
        except Exception:
            pass
    return out if out.get("code") else None


def _post(url, data, timeout=30):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
    except Exception as e:
        raise VkError("ВК не ответил: %s" % e)
    try:
        return json.loads(body)
    except Exception:
        raise VkError("ВК ответил непонятно: %s" % body[:200])


def _tokens(j):
    if j.get("error") or not j.get("access_token"):
        raise VkError("ВК не выдал доступ: %s" % (j.get("error_description") or j.get("error") or j), j.get("error"))
    return j


def exchange(client_id, code, state, device_id):
    """Код со страницы blank.html -> access_token, refresh_token, scope, user_id."""
    return _tokens(_post(TOKEN_URL, {
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier(state),
        "client_id": client_id, "device_id": device_id, "redirect_uri": REDIRECT, "state": state,
    }))


def refresh(client_id, sealed):
    """Новый access_token по сохранённому refresh_token. -> (access_token, новый sealed, ответ)."""
    s = unseal(sealed)
    j = _tokens(_post(TOKEN_URL, {
        "grant_type": "refresh_token", "refresh_token": s["refresh_token"], "client_id": client_id,
        "device_id": s["device_id"], "state": new_state(),
    }))
    s["refresh_token"] = j.get("refresh_token") or s["refresh_token"]
    return j["access_token"], seal(s), j


def store(j, device_id):
    return seal({"refresh_token": j["refresh_token"], "device_id": device_id})


# ------------------------------------------------------------- API

def api(method, token, **params):
    params = {k: v for k, v in params.items() if v is not None}
    params.update(access_token=token, v=API_V)
    j = _post(API_URL + method, params, timeout=60)
    if "error" in j:
        e = j["error"]
        raise VkError("ВК %s: %s" % (method, e.get("error_msg") or e), e.get("error_code"))
    return j.get("response")


def admin_groups(token):
    r = api("groups.get", token, filter="admin", extended=1, count=100)
    return [{"id": g["id"], "name": g.get("name", ""), "screen_name": g.get("screen_name", "")}
            for g in (r or {}).get("items", [])]


def match_groups(groups, projects):
    """{ключ проекта: сообщество}. Совпадение по имени/адресу сообщества с названием и алиасами проекта."""
    out = {}

    def norm(s):
        return "".join(ch for ch in (s or "").lower() if ch.isalnum())

    for key, pc in projects.items():
        names = {norm(key), norm(pc.get("name"))} | {norm(a) for a in pc.get("aliases") or []}
        names = {n for n in names if len(n) >= 4}        # короткие («вп») дают ложные совпадения
        best = None
        for g in groups:
            hay = norm(g["name"]) + " " + norm(g["screen_name"])
            if any(n and n in hay for n in names):
                best = g
                break
        if best:
            out[key] = best
    return out
