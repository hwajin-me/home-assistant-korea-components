"""WebSuit WAF client for online.kepco.co.kr.

Implements the WebSuit (``/821a647c/*.js``) browser attestation that fronts
``online.kepco.co.kr``:

* config extraction + XOR decode from the mutable JS
* PoW challenge -> ``__ws`` cookie
* keyed-BLAKE3 request tokens (``X-WS-Token`` / ``__ws`` cookie)
* endpoint rotation (``/~ep/<hash16>`` + ``X-WS-Rotation-Path``)
* AES-GCM request/response encryption (``application/x-ws-enc`` envelope)

All cryptographic material is derived per-session; nothing is persisted
between runs. BLAKE3 is pure Python (``._blake3``) -- no compiled dep.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..const import LOGGER
from ._blake3 import blake3
from .exceptions import KepcoApiError, KepcoAuthError

HOST = "online.kepco.co.kr"
BASE_URL = f"https://{HOST}"
LOGIN_PATH = "/cyb/me/login/indi/api"
CUST_LIST_PATH = "/my/indi/info/myPageCustNoList"
POWER_PLANNER_PATH = "/my/memo/powerPlanner"
CUST_DETAIL_PATH = "/my/indi/info/custNoList"
MAIN_CHART_PATH = "/my/memo/mainChart"
APT_BILL_DETAIL_PATH = "/my/memo/aptBillDetail"
BEFORE_PREVIEW_PATH = "/pr/beforePreview"
PREVIEW_PATH = "/pr/preview"
MDMS_SEARCH_PATH = "/my/indi/info/mdms/search"

# dma_loginData2.result verdicts (observed live: success "OK", bad credentials "NO").
_LOGIN_OK = frozenset({"OK", "YES"})
_LOGIN_REJECTED = frozenset({"NO"})

_WS_COOKIE_MAX_AGE = 300  # seconds; refreshed proactively
_IMPERSONATE = "chrome120"

_SKIP_DECODE_KEYS = frozenset(
    {
        "ingestUrl",
        "lic",
        "lhk",
        "lek",
        "sid",
        "pqk",
        "pqx",
        "ev",
        "mds",
    }
)


# ── config extraction & decoding ────────────────────────────────────────


def _quote_js_object_keys(js_obj: str) -> str:
    """Quote unquoted JS object keys while leaving string literals untouched."""
    out: list[str] = []
    i = 0
    n = len(js_obj)
    while i < n:
        ch = js_obj[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if js_obj[j] == "\\":
                    j += 2
                    continue
                if js_obj[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(js_obj[i:j])
            i = j
            continue
        if ch in "{,":
            out.append(ch)
            i += 1
            while i < n and js_obj[i] in " \t\r\n":
                out.append(js_obj[i])
                i += 1
            m = re.match(r"([A-Za-z_$][\w$]*)(\s*:)", js_obj[i:])
            if m:
                out.append(f'"{m.group(1)}"{m.group(2)}')
                i += m.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_script_info(html: str) -> tuple[str, int | None]:
    m = re.search(r"<script\b[^>]*\bdata-ws-mutable\b[^>]*>", html)
    if not m:
        raise KepcoApiError("WebSuit mutable script tag not found on KEPCO index")
    tag = m.group(0)
    m_src = re.search(r'\bsrc="([^"]+)"', tag)
    if not m_src:
        raise KepcoApiError("src missing on WebSuit script tag")
    m_time = re.search(r'\bdata-ws-time="(\d+)"', tag)
    ws_time = int(m_time.group(1)) if m_time else None
    return m_src.group(1), ws_time


def _xor_hex_decode(hex_str: str, key: bytes) -> str:
    raw = bytes.fromhex(hex_str)
    out = bytes(b ^ key[i % len(key)] for i, b in enumerate(raw))
    return out.decode("utf-8")


def _decode_config_value(val: Any, key: bytes, parent_key: str | None = None) -> Any:
    if parent_key in _SKIP_DECODE_KEYS:
        return val
    if isinstance(val, str):
        if len(val) >= 2 and len(val) % 2 == 0 and re.fullmatch(r"[0-9a-f]+", val):
            try:
                return _xor_hex_decode(val, key)
            except UnicodeDecodeError:
                return val
        return val
    if isinstance(val, list):
        return [_decode_config_value(v, key) for v in val]
    if isinstance(val, dict):
        return {k: _decode_config_value(v, key, k) for k, v in val.items()}
    return val


def _extract_config(script: str) -> dict[str, Any]:
    """Extract and decode the WebSuit configuration object."""
    m_key = re.search(
        r"\);return;\}var\s+_[a-zA-Z0-9_]+=\[((?:0x[0-9a-f]+,){7}0x[0-9a-f]+)\]",
        script,
    )
    if not m_key:
        raise KepcoApiError("8-byte config XOR key not found in script")
    xor_key = bytes(int(x, 16) for x in m_key.group(1).split(","))

    m_obj = re.search(r'\{k:"[0-9a-f]+",n:"[0-9a-f]+",ts:\d+,pow:\{', script)
    if not m_obj:
        raise KepcoApiError("config object literal not found in script")
    start = m_obj.start()
    depth = 0
    in_str: str | None = None
    esc = False
    end = start
    for i in range(start, min(len(script), start + 50000)):
        ch = script[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ('"', "'"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
    cfg_raw = json.loads(_quote_js_object_keys(script[start:end]))
    return _decode_config_value(cfg_raw, xor_key)


# ── custom Base64 codec ─────────────────────────────────────────────────


def _custom_b64_encode(data: bytes, alphabet: str, xor_mask: bytes) -> str:
    xored = bytes(b ^ xor_mask[i % len(xor_mask)] for i, b in enumerate(data))
    std = base64.b64encode(xored).decode("ascii")
    trans = str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/",
        alphabet,
    )
    return std.translate(trans)


def _custom_b64_decode(encoded: str, alphabet: str, xor_mask: bytes) -> bytes:
    trans = str.maketrans(
        alphabet,
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/",
    )
    std = encoded.translate(trans)
    pad = (-len(std)) % 4
    if pad:
        std += "=" * pad
    xored = base64.b64decode(std)
    return bytes(b ^ xor_mask[i % len(xor_mask)] for i, b in enumerate(xored))


# ── PoW solver ──────────────────────────────────────────────────────────


def _solve_pow(pow_cfg: dict[str, Any]) -> tuple[str, int, float]:
    salt = pow_cfg["s"]
    challenge = pow_cfg["c"]
    max_n = int(pow_cfg.get("m", 100000))
    sig = pow_cfg["g"]
    t0 = time.monotonic()
    salt_b = salt.encode("utf-8")
    for n in range(max_n + 1):
        h = hashlib.sha256(salt_b + str(n).encode("ascii")).hexdigest()
        if h == challenge:
            dt_ms = (time.monotonic() - t0) * 1000
            payload_obj = {
                "algorithm": "SHA-256",
                "challenge": challenge,
                "number": n,
                "salt": salt,
                "signature": sig,
            }
            payload_b64 = base64.b64encode(
                json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
            return payload_b64, n, dt_ms
    raise KepcoApiError(f"PoW not solved within 0..{max_n}")


# ── integrity buffer & key derivation ───────────────────────────────────


def _extract_salt(script: str) -> str:
    m = re.search(
        r"\[0x57,0x45,0x42,0x53,0x55,0x49,0x54,0x0\]\),_[a-zA-Z0-9_]+=\[([^\]]+)\]",
        script,
    )
    if not m:
        raise KepcoApiError("WAF salt array not found")
    vals = [int(x.strip(), 16) for x in m.group(1).split(",")]
    acc = 0
    for v in vals:
        acc ^= v
    return f"{acc & 0xFFFFFFFF:08x}"


def _extract_37_fn_names(script: str) -> list[str]:
    m_b3 = re.search(r",(_\w+)\);;\(function\(\)\{'use strict';;", script)
    if not m_b3:
        raise KepcoApiError("BLAKE3 fn anchor not found")
    b3_fn = m_b3.group(1)

    m_bot = re.search(r'\(window,"_w[0-9a-f]+",(_\w+)\)', script)
    if not m_bot:
        raise KepcoApiError("botDetect fn anchor not found")
    bot_fn = m_bot.group(1)

    m_main = re.search(
        r"var\s+(_\w+)=\[((?:_\w+,){10}_\w+)\],(.*?)(_\w+)=\1\[[^\]]+\]\(\[([^\]]+)\]\),_\w+=0x3;",
        script,
    )
    if not m_main:
        raise KepcoApiError("37-fn main array anchor not found")

    salt_11 = m_main.group(2).split(",")
    alias_chain = m_main.group(3)
    concat_raw = [x.strip() for x in m_main.group(5).split(",")]

    alias_map: dict[str, str] = {}
    for lhs, rhs in re.findall(r"(_\w+)=(_\w+)(?=,|$)", alias_chain):
        alias_map[lhs] = rhs
    win_aliases = re.findall(r"(_\w+)=window\[[^\]]+\]", alias_chain)
    if len(win_aliases) >= 1:
        alias_map[win_aliases[0]] = b3_fn
    if len(win_aliases) >= 2:
        alias_map[win_aliases[1]] = bot_fn

    concat_26 = [alias_map.get(name, name) for name in concat_raw]
    names = salt_11 + concat_26
    if len(names) != 37:
        raise KepcoApiError(f"expected 37 fn names, got {len(names)}")
    return names


def _extract_fn_source(script: str, fn_name: str) -> str:
    m = re.search(rf"\b(?:async\s+)?function\s+{re.escape(fn_name)}\s*\(", script)
    if not m:
        raise KepcoApiError(f"function {fn_name} not found")
    start = m.start()
    brace_start = script.find("{", m.end())
    if brace_start == -1:
        raise KepcoApiError(f"opening brace for {fn_name} not found")
    depth = 0
    i = brace_start
    n = len(script)
    while i < n:
        ch = script[i]
        if ch in ('"', "'", "`"):
            q = ch
            i += 1
            while i < n:
                c = script[i]
                if c == "\\":
                    i += 2
                    continue
                if c == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = script[i + 1]
            if nxt == "/":
                i = script.find("\n", i + 2)
                if i == -1:
                    break
                continue
            if nxt == "*":
                end_c = script.find("*/", i + 2)
                if end_c == -1:
                    break
                i = end_c + 2
                continue
            prev_idx = i - 1
            while prev_idx >= 0 and script[prev_idx] in " \t\r\n":
                prev_idx -= 1
            prev_ch = script[prev_idx] if prev_idx >= 0 else ""
            if prev_ch in "(=,:;!?&|+-*~^[{%":
                i += 1
                in_cls = False
                while i < n:
                    c = script[i]
                    if c == "\\":
                        i += 2
                        continue
                    if c == "[":
                        in_cls = True
                    elif c == "]":
                        in_cls = False
                    elif c == "/" and not in_cls:
                        i += 1
                        break
                    i += 1
                continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[start : i + 1]
        i += 1
    raise KepcoApiError(f"unterminated function {fn_name}")


def _compute_integrity_buffer(script: str, salt: str) -> bytes:
    names = _extract_37_fn_names(script)
    zero_key = b"\x00" * 32
    parts = [f"integrity:{salt}:".encode()]
    for nm in names:
        src = _extract_fn_source(script, nm)
        parts.append(blake3(src.encode(), key=zero_key))
    return b"".join(parts)


def _derive_keys(cfg: dict[str, Any]) -> dict[str, bytes]:
    alphabet = cfg["_a"]  # was decoded from xor_hex
    xor_mask = bytes.fromhex(cfg["_m"])
    raw_k = _custom_b64_decode(cfg["k"], alphabet, xor_mask)
    master = blake3(f"domain-bind:{HOST}".encode(), key=raw_k)
    return {
        "raw_k": raw_k,
        "master": master,
        "req_enc": blake3(b"request-encryption", key=master),
        "req_int": blake3(b"request-integrity", key=master),
        "resp_enc": blake3(b"response-encryption", key=master),
        "resp_int": blake3(b"response-integrity", key=master),
        "mp_part": blake3(b"multipart-part", key=master),
        "mp_int": blake3(b"multipart-integrity", key=master),
        "q_enc": blake3(b"query-encryption", key=master),
        "ep_rot": blake3(b"endpoint-rotation", key=master),
        "ep_rot_path": blake3(b"endpoint-rotation-path", key=master),
    }


# ── token / rotation / crypto helpers ───────────────────────────────────


def _build_ws_token(
    url: str,
    integrity_buffer: bytes,
    key: bytes,
    cfg: dict[str, Any],
    ts_skew_ms: int = 0,
    f_override: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "u": urllib.parse.urldefrag(urllib.parse.urljoin(f"{BASE_URL}/", url))[0],
        "t": int(time.time() * 1000) + ts_skew_ms,
        "n": secrets.token_hex(16),
        "fp": "",
        "fpd": {},
        "f": f_override or {"i": True, "c": True, "cs": 3, "d": False, "a": False},
    }
    for _ in range(1 + secrets.randbelow(3)):
        payload[secrets.token_hex(1)] = secrets.token_hex(4)

    pb = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    subkey = blake3(integrity_buffer, key=key)
    mac = blake3(pb, key=subkey)
    return _custom_b64_encode(pb + mac, cfg["_a"], bytes.fromhex(cfg["_m"]))


def _rotate_endpoint(
    url: str,
    cfg: dict[str, Any],
    keys: dict[str, bytes],
    ts_skew_ms: int = 0,
) -> tuple[str, str]:
    parsed = urllib.parse.urlparse(url)
    path = parsed.path
    search = f"?{parsed.query}" if parsed.query else ""
    nonce = os.urandom(16)
    ts_ms = int(time.time() * 1000) + ts_skew_ms
    ts_bytes = ts_ms.to_bytes(8, "big")
    hash16 = blake3(path.encode() + nonce + ts_bytes, key=keys["ep_rot"])[:8].hex()
    iv = os.urandom(12)
    ct = AESGCM(keys["ep_rot_path"]).encrypt(iv, (path + search).encode("utf-8"), None)
    rot_hdr = _b64u(iv + ct)
    rot_url = (
        f"{parsed.scheme}://{parsed.netloc}/~{cfg['ep']}/{hash16}"
        f"?__wsn={_b64u(nonce)}&__wst={_b64u(ts_bytes)}"
    )
    return rot_url, rot_hdr


def _encrypt_body(
    body_bytes: bytes, content_type: str, cfg: dict[str, Any], keys: dict[str, bytes]
) -> str:
    iv = os.urandom(12)
    ct = AESGCM(keys["req_enc"]).encrypt(iv, body_bytes, None)
    envelope = json.dumps(
        {
            "iv": base64.b64encode(iv).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
            "oc": content_type,
        },
        separators=(",", ":"),
    )
    return _custom_b64_encode(
        envelope.encode("utf-8"), cfg["_a"], bytes.fromhex(cfg["_m"])
    )


def _decrypt_response(
    text: str, cfg: dict[str, Any], keys: dict[str, bytes]
) -> tuple[bytes, str]:
    raw = _custom_b64_decode(text.strip(), cfg["_a"], bytes.fromhex(cfg["_m"]))
    env = json.loads(raw.decode("utf-8"))
    iv = base64.b64decode(env["iv"])
    ct = base64.b64decode(env["ct"])
    pt = AESGCM(keys["resp_enc"]).decrypt(iv, ct, None)
    return pt, env.get("oc", "")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _positive_needle(value: Any) -> str:
    """Return a meter needle string only when it parses as a positive number."""
    text = str(value or "").strip()
    try:
        return text if float(text) > 0 else ""
    except ValueError:
        return ""


def _is_session_expired_response(data: Any, expected_key: str) -> bool:
    """Detect KEPCO online HTTP-200 error payloads returned after session expiry.

    A payload that carries ``expected_key`` (even with an empty value) is a
    normal answer and is never treated as an expired session.
    """
    if not isinstance(data, dict) or expected_key in data:
        return False
    rs_msg = data.get("rsMsg")
    return isinstance(rs_msg, dict) and rs_msg.get("statusCode") == "E"


# ── client class ────────────────────────────────────────────────────────


class KepcoOnlineClient:
    """Async client that walks the WebSuit attestation and queries powerPlanner.

    ``session`` must be a ``curl_cffi.AsyncSession`` with a chromium TLS profile.
    """

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    @property
    def login_rejected(self) -> bool:
        """True once the server rejected the credentials (latched).

        Further logins are skipped so repeated polling cannot lock the account;
        a new client (entry reload / re-auth) clears it.
        """
        return self._login_rejected

    def __init__(self, session, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._cfg: dict[str, Any] | None = None
        self._integrity_buffer = b""
        self._keys: dict[str, bytes] | None = None
        self._ts_skew = 0
        self._cookie_set_at = 0.0
        self._logged_in = False
        self._login_rejected = False
        self._cust_no = ""
        self._chg_ymd = ""
        self._customer_row: dict[str, Any] = {}

    # ── WebSuit bootstrap ─────────────────────────────────────────────

    def _clear_ws_cookies(self) -> None:
        """Drop stale WebSuit cookies before a fresh bootstrap."""
        names = ("__ws", "__ws_pow")
        cookies = getattr(self._session, "cookies", None)
        jar = getattr(cookies, "jar", None)
        try:
            if jar is not None:
                # Match host-only and ".domain" cookies alike.
                stale = [
                    c
                    for c in jar
                    if c.name in names and (c.domain or "").lstrip(".") == HOST
                ]
                for c in stale:
                    jar.clear(c.domain, c.path, c.name)
                return
            delete = getattr(cookies, "delete", None)
            if callable(delete):
                for name in names:
                    delete(name, domain=HOST)
        except Exception:
            LOGGER.debug("KEPCO online WebSuit cookie cleanup failed")

    def _reset_session(self, *, clear_auth: bool = False) -> None:
        self._cfg = None
        self._keys = None
        self._integrity_buffer = b""
        self._cookie_set_at = 0.0
        if clear_auth:
            self._logged_in = False

    async def _bootstrap(self) -> None:
        """Fetch index, WebSuit script, solve PoW, install the __ws cookie."""
        self._clear_ws_cookies()
        r0 = await self._session.get(
            f"{BASE_URL}/",
            allow_redirects=True,
            timeout=20,
            impersonate=_IMPERSONATE,
        )
        if r0.status_code in (401, 403):
            raise KepcoAuthError(
                f"KEPCO online WAF blocked bootstrap (HTTP {r0.status_code})"
            )
        if r0.status_code != 200:
            raise KepcoApiError(
                f"KEPCO online bootstrap returned HTTP {r0.status_code}"
            )
        t_fetch_ms = int(time.time() * 1000)
        src, ws_time = _extract_script_info(r0.text)
        r1 = await self._session.get(
            f"{BASE_URL}{src}",
            headers={"Referer": f"{BASE_URL}/"},
            timeout=20,
            impersonate=_IMPERSONATE,
        )
        if r1.status_code != 200:
            raise KepcoApiError(
                f"KEPCO online script fetch returned HTTP {r1.status_code}"
            )
        script = r1.text
        self._cfg = _extract_config(script)
        salt = _extract_salt(script)
        self._integrity_buffer = await asyncio.to_thread(
            _compute_integrity_buffer, script, salt
        )
        self._keys = _derive_keys(self._cfg)

        pow_payload, _, _ = await asyncio.to_thread(_solve_pow, self._cfg["pow"])
        rp = await self._session.post(
            f"{BASE_URL}{self._cfg['rp']}",
            json={"a": "pow", "payload": pow_payload},
            headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/"},
            timeout=20,
            impersonate=_IMPERSONATE,
        )
        if rp.status_code in (401, 403):
            raise KepcoAuthError(f"KEPCO online PoW rejected (HTTP {rp.status_code})")
        if rp.status_code != 200:
            raise KepcoApiError(f"KEPCO online PoW returned HTTP {rp.status_code}")

        if ws_time:
            self._ts_skew = ws_time - t_fetch_ms
        elif self._cfg.get("ts"):
            self._ts_skew = int(self._cfg["ts"]) - t_fetch_ms

        self._cookie_set_at = time.monotonic()
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        ws_tok = _build_ws_token(
            f"{BASE_URL}/", self._integrity_buffer, keys["master"], cfg, self._ts_skew
        )
        self._session.cookies.set(
            "__ws", urllib.parse.quote(ws_tok, safe=""), domain=HOST
        )

    async def _ensure_session(self) -> None:
        if self._cfg is None:
            await self._bootstrap()
        elif time.monotonic() - self._cookie_set_at > _WS_COOKIE_MAX_AGE:
            self._reset_session()
            await self._bootstrap()

    # ── helpers that forward to module-level impl ──────────────────────

    def _build_ws_token_method(self, url: str) -> str:
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        return _build_ws_token(
            url, self._integrity_buffer, keys["master"], cfg, self._ts_skew
        )

    def _rotate_endpoint_method(self, url: str) -> tuple[str, str]:
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        return _rotate_endpoint(url, cfg, keys, self._ts_skew)

    def _encrypt_body_method(self, body: bytes) -> str:
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        return _encrypt_body(body, "application/json", cfg, keys)

    def _decrypt_response_method(self, text: str) -> tuple[bytes, str]:
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        return _decrypt_response(text, cfg, keys)

    # ── request dispatcher ────────────────────────────────────────────

    async def _request_json(
        self, path: str, payload: dict[str, Any], *, _retry: bool = True
    ) -> dict[str, Any]:
        await self._ensure_session()
        cfg = self._cfg
        keys = self._keys
        assert cfg is not None and keys is not None
        url = f"{BASE_URL}{path}"
        token = self._build_ws_token_method(url)
        self._session.cookies.set(
            "__ws", urllib.parse.quote(token, safe=""), domain=HOST
        )
        rot_url, rot_hdr = self._rotate_endpoint_method(url)
        enc_body = self._encrypt_body_method(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        headers = {
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-WS-Session": cfg.get("sid", ""),
            "X-WS-Cfg": cfg.get("cf", ""),
            "Content-Type": "application/x-ws-enc",
            "X-WS-Enc-Req": "1",
            "X-WS-Token": token,
            "X-WS-Rotation-Path": rot_hdr,
        }
        if cfg.get("ev"):
            headers["X-WS-EV"] = str(cfg["ev"])
        r = await self._session.post(
            rot_url,
            data=enc_body,
            headers=headers,
            timeout=20,
            impersonate=_IMPERSONATE,
        )
        if r.status_code in (401, 403):
            self._reset_session(clear_auth=(path != LOGIN_PATH))
            if _retry:
                if path != LOGIN_PATH:
                    LOGGER.debug(
                        "KEPCO online HTTP %s on %s; re-bootstrapping and re-logging in",
                        r.status_code,
                        path,
                    )
                    if not await self.async_login():
                        raise KepcoAuthError(
                            f"KEPCO online re-login failed after HTTP {r.status_code}"
                        )
                else:
                    LOGGER.debug(
                        "KEPCO online HTTP %s on login; re-bootstrapping WebSuit session",
                        r.status_code,
                    )
                return await self._request_json(path, payload, _retry=False)
            self._reset_session(clear_auth=True)
            raise KepcoAuthError(
                f"KEPCO online WAF rejected request (HTTP {r.status_code})"
            )
        if r.status_code != 200:
            raise KepcoApiError(f"KEPCO online returned HTTP {r.status_code}")
        if "x-ws-enc-resp" in {k.lower() for k in r.headers}:
            body_bytes, _ = self._decrypt_response_method(r.text)
        else:
            body_bytes = r.text.encode("utf-8")
        try:
            return json.loads(body_bytes)
        except ValueError as err:
            raise KepcoApiError("KEPCO online returned a non-JSON payload") from err

    # ── public API ────────────────────────────────────────────────────

    async def async_login(self) -> bool:
        """Authenticate. Returns True when login succeeds.

        An explicit credential rejection is latched (see ``login_rejected``) and
        short-circuits later calls without contacting the server.
        """
        if self._login_rejected:
            LOGGER.debug("KEPCO online login skipped: credentials previously rejected")
            return False
        data = await self._request_json(
            LOGIN_PATH,
            {
                "dma_loginData": {
                    "userId": self._username,
                    "pwdVal": self._password,
                    "autoFlag": "N",
                }
            },
        )
        d2 = data.get("dma_loginData2") if isinstance(data, dict) else None
        if not isinstance(d2, dict):
            d2 = {}
        result = str(d2.get("result") or "").upper()
        if result not in _LOGIN_OK:
            self._logged_in = False
            if result in _LOGIN_REJECTED:
                # Explicit server verdict -> stop retrying these credentials.
                self._login_rejected = True
                LOGGER.warning(
                    "KEPCO online login rejected; further online logins are "
                    "disabled until the integration is reloaded"
                )
            else:
                LOGGER.debug("KEPCO online login returned no usable verdict")
            return False
        self._logged_in = True
        return True

    async def _ensure_customer(self, *, _retry: bool = True) -> None:
        if self._cust_no:
            return
        if not self._logged_in:
            raise KepcoAuthError("KEPCO online: not authenticated")
        data = await self._post_search(
            CUST_LIST_PATH, {"CUST_NO": ""}, "dlt_myPageAppendList", _retry=_retry
        )
        rows = data.get("dlt_myPageAppendList")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise KepcoApiError("KEPCO online: no customer numbers in account")
        row = rows[0]
        self._customer_row = row
        self._cust_no = str(row.get("SI_CUST_NO") or "")
        self._chg_ymd = str(row.get("DC_USER_CHG_NM_YMD") or "")
        if not self._cust_no:
            raise KepcoApiError("KEPCO online: customer number empty")

    async def async_get_power_planner(self, *, _retry: bool = True) -> dict[str, Any]:
        """Return the decrypted /my/memo/powerPlanner response."""
        await self._ensure_customer(_retry=_retry)
        return await self._post_search(
            POWER_PLANNER_PATH, self._search_params(), "dma_powerPlanner", _retry=_retry
        )

    def _search_params(self) -> dict[str, str]:
        return {"schYm": "", "chgYmd": self._chg_ymd, "custNo": self._cust_no}

    async def _post_search(
        self, path: str, search: dict, expected_key: str, *, _retry: bool = True
    ) -> dict[str, Any]:
        return await self._post(path, "dma_search", search, expected_key, _retry=_retry)

    async def _post(
        self,
        path: str,
        body_key: str,
        body: dict,
        expected_key: str,
        *,
        _retry: bool = True,
    ) -> dict[str, Any]:
        """POST ``{body_key: body}``; relogin once if the session has expired."""
        data = await self._request_json(path, {body_key: body}, _retry=_retry)
        if _is_session_expired_response(data, expected_key):
            if _retry:
                self._reset_session(clear_auth=True)
                if not await self.async_login():
                    raise KepcoAuthError("KEPCO online session expired during lookup")
                return await self._post(
                    path, body_key, body, expected_key, _retry=False
                )
            raise KepcoApiError("KEPCO online lookup returned an error")
        return data if isinstance(data, dict) else {}

    def _is_apartment(self) -> bool:
        return str(self._customer_row.get("cntrMthdCd") or "").startswith(
            ("아파트", "오피스텔")
        )

    def _meter_search(self) -> dict[str, str]:
        return {
            "CNTR_NO": self._cust_no,
            "METR_NO": str(self._customer_row.get("DC_L_METER_NO") or ""),
            "schYm": "",
        }

    async def async_get_meter_reading(self) -> dict[str, Any]:
        """Return the latest AMI meter reading (dma_meter), or {} if unavailable."""
        await self._ensure_customer()
        try:
            data = await self._post(
                MDMS_SEARCH_PATH, "dma_meter", self._meter_search(), "dma_meter"
            )
        except KepcoAuthError:
            raise
        except KepcoApiError:
            LOGGER.debug("KEPCO online meter lookup failed")
            return {}
        meter = data.get("dma_meter")
        return meter if isinstance(meter, dict) else {}

    async def async_get_bill_preview(self) -> dict[str, Any]:
        """Return the current-period bill preview (houses only).

        Walks /pr/beforePreview (period, previous needle), mdms/search (live
        needle) and /pr/preview (bill so far and month projection). Each call
        is best effort; an auth failure propagates.
        """
        await self._ensure_customer()
        bundle: dict[str, Any] = {"before": {}, "meter": {}, "preview": {}}
        if self._is_apartment():
            return bundle

        async def fetch(path: str, body_key: str, body: dict, key: str) -> dict:
            try:
                data = await self._post(path, body_key, body, key)
            except KepcoAuthError:
                raise
            except KepcoApiError:
                LOGGER.debug("KEPCO online preview lookup failed: %s", path)
                return {}
            value = data.get(key)
            return value if isinstance(value, dict) else {}

        base = {"I_CUSTNO": self._cust_no, "I_DONGNO": "0000", "I_HONO": "0000"}
        before = bundle["before"] = await fetch(
            BEFORE_PREVIEW_PATH, "dma_reqParam", base, "dma_resObj"
        )
        meter = bundle["meter"] = await fetch(
            MDMS_SEARCH_PATH, "dma_meter", self._meter_search(), "dma_meter"
        )
        if before.get("ERR_CODE") != "HXI001":
            return bundle
        current = _positive_needle(meter.get("LAST_WHME_NDL"))
        previous = _positive_needle(before.get("O_BFR_NEEDLE")) or _positive_needle(
            meter.get("M_WHME_NDL")
        )
        if not current or not previous:
            return bundle
        bundle["preview"] = await fetch(
            PREVIEW_PATH,
            "dma_reqParam",
            {
                **base,
                "I_BILL_YM": str(before.get("O_BILL_YM") or ""),
                "I_BILL_ST_YMD": str(before.get("O_BILL_ST_YMD") or ""),
                "I_BILL_END_YMD": str(before.get("O_BILL_END_YMD") or ""),
                "I_RESID_CLCD": str(before.get("O_RESID_CLCD") or ""),
                "I_BFR_NEEDLE": previous,
                "I_CUR_NEEDLE": current,
                "I_TURN_YN": "N",
            },
            "dma_resObj",
        )
        return bundle

    async def async_get_account_info(self) -> dict[str, Any]:
        """Fetch the first customer's detail and applicable billing history."""
        await self._ensure_customer()

        async def fetch(path: str, search: dict, key: str) -> dict:
            try:
                return await self._post_search(path, search, key)
            except KepcoAuthError:
                raise
            except KepcoApiError:
                LOGGER.debug("KEPCO online account lookup failed: %s", path)
                return {}

        row = self._customer_row
        params = self._search_params()
        detail = await fetch(
            CUST_DETAIL_PATH, {**params, "CUST_NO": self._cust_no}, "dlt_appendList"
        )
        rows = detail.get("dlt_appendList")
        info = {
            "customer": row,
            "cust_detail": (
                rows[0]
                if isinstance(rows, list) and rows and isinstance(rows[0], dict)
                else {}
            ),
            "main_chart": {},
            "apt_bill": {},
        }
        params["months"] = "13"
        if self._is_apartment():
            info["apt_bill"] = await fetch(
                APT_BILL_DETAIL_PATH,
                {
                    **params,
                    "custNo": str(row.get("CUST_NO") or ""),
                    "housCntrNo": self._cust_no,
                    "yyyymm": "",
                    "searchType": "MYPAGE",
                },
                "dma_result",
            )
        else:
            info["main_chart"] = await fetch(MAIN_CHART_PATH, params, "dlt_chart")
        return info
