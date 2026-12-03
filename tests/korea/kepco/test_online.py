"""Unit tests for pure-Python BLAKE3, WebSuit online client, and device fallback."""

from __future__ import annotations

import base64
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from curl_cffi.requests import Cookies
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.korea_incubator.kepco._blake3 import blake3
from custom_components.korea_incubator.kepco.device import KepcoDevice
from custom_components.korea_incubator.kepco.exceptions import (
    KepcoApiError,
    KepcoAuthError,
)
from custom_components.korea_incubator.kepco.online import (
    KepcoOnlineClient,
    _build_ws_token,
    _custom_b64_decode,
    _custom_b64_encode,
    _decrypt_response,
    _derive_keys,
    _encrypt_body,
    _is_session_expired_response,
    _rotate_endpoint,
    _solve_pow,
)

# Deterministic test alphabet (permutation of standard Base64 alphabet)
_TEST_ALPHABET = "ZYXWVUTSRQPONMLKJIHGFEDCBAzyxwvutsrqponmlkjihgfedcba9876543210/+"
_TEST_MASK_HEX = "00112233445566778899aabbccddeeff"
_TEST_RAW_KEY = bytes(range(32))

_VALID_PP_PAYLOAD = {
    "dma_powerPlanner": {
        "RETURN_CD": "00",
        "F_AP_QT": "195.4",
        "PREDICT_TOT": "34210",
        "KWH_TYPE": "1",
    }
}


def _make_test_cfg() -> dict:
    mask = bytes.fromhex(_TEST_MASK_HEX)
    return {
        "_a": _TEST_ALPHABET,
        "_m": _TEST_MASK_HEX,
        "k": _custom_b64_encode(_TEST_RAW_KEY, _TEST_ALPHABET, mask),
        "ep": "821a647c",
        "rp": "/821a647c/746d2fb1",
        "sid": "test-sid",
        "cf": "test-cf",
    }


def test_blake3_known_vectors_and_multi_chunk():
    # Official BLAKE3 empty-string digest
    assert (
        blake3(b"").hex()
        == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    )
    # Keyed mode: 32-byte key required
    with pytest.raises(ValueError, match="32 bytes"):
        blake3(b"abc", key=b"short")

    # Multi-chunk (>1024B, including 1203B integrity buffer size) deterministic
    key = bytes(range(32))
    d1 = blake3(b"x" * 1203, key=key)
    d2 = blake3(b"x" * 1203, key=key)
    assert len(d1) == 32
    assert d1 == d2
    assert d1 != blake3(b"x" * 1204, key=key)


def test_custom_b64_roundtrip():
    mask = bytes.fromhex(_TEST_MASK_HEX)
    for sample in (b"", b"a", b"ab", b"abc", b"hello-websuit-payload" * 5):
        enc = _custom_b64_encode(sample, _TEST_ALPHABET, mask)
        assert _custom_b64_decode(enc, _TEST_ALPHABET, mask) == sample


def test_solve_pow():
    salt = "testsalt:"
    target_n = 42
    challenge = hashlib.sha256(f"{salt}{target_n}".encode()).hexdigest()
    payload_b64, n, _ms = _solve_pow(
        {"s": salt, "c": challenge, "m": 1000, "g": "sig-value"}
    )
    assert n == target_n
    decoded = json.loads(base64.b64decode(payload_b64))
    assert decoded == {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "number": target_n,
        "salt": salt,
        "signature": "sig-value",
    }


def test_token_rotation_and_crypto_roundtrip():
    cfg = _make_test_cfg()
    keys = _derive_keys(cfg)
    assert keys["raw_k"] == _TEST_RAW_KEY
    assert len(keys["master"]) == 32

    # Build token and verify MAC
    ib = b"integrity:a8ae1021:" + b"\x11" * (37 * 32)
    token = _build_ws_token(
        "https://online.kepco.co.kr/my/memo/powerPlanner#frag",
        ib,
        keys["master"],
        cfg,
    )
    raw_tok = _custom_b64_decode(token, cfg["_a"], bytes.fromhex(cfg["_m"]))
    pb, mac = raw_tok[:-32], raw_tok[-32:]
    parsed_payload = json.loads(pb.decode("utf-8"))
    assert parsed_payload["u"] == "https://online.kepco.co.kr/my/memo/powerPlanner"
    assert "gd" not in parsed_payload["f"]
    expected_subkey = blake3(ib, key=keys["master"])
    assert mac == blake3(pb, key=expected_subkey)

    # Endpoint rotation: verify hash16 and decrypt X-WS-Rotation-Path
    rot_url, rot_hdr = _rotate_endpoint(
        "https://online.kepco.co.kr/my/memo/powerPlanner?a=1", cfg, keys
    )
    parsed = urlparse(rot_url)
    assert parsed.path.startswith("/~821a647c/")
    hash16 = parsed.path.rsplit("/", 1)[-1]
    assert len(hash16) == 16
    qs = parse_qs(parsed.query)
    assert "__wsn" in qs and "__wst" in qs

    pad = (-len(rot_hdr)) % 4
    rot_raw = base64.urlsafe_b64decode(rot_hdr + "=" * pad)
    pt_path = AESGCM(keys["ep_rot_path"]).decrypt(rot_raw[:12], rot_raw[12:], None)
    assert pt_path == b"/my/memo/powerPlanner?a=1"

    # Request encrypt -> decrypt with resp_enc swapped to verify envelope format
    body = b'{"dma_search":{"custNo":"12345"}}'
    enc = _encrypt_body(body, "application/json", cfg, keys)
    keys_for_decrypt = {**keys, "resp_enc": keys["req_enc"]}
    pt, oc = _decrypt_response(enc, cfg, keys_for_decrypt)
    assert pt == body
    assert oc == "application/json"


@pytest.mark.asyncio
async def test_device_falls_back_to_online_client_when_legacy_fails(
    mock_hass, mock_session
):
    device = KepcoDevice(mock_hass, "entry_online", "user1", "pw1", mock_session)
    device.api_client = AsyncMock()
    device.api_client.async_get_recent_usage.side_effect = KepcoApiError("legacy down")

    online_mock = MagicMock()
    online_mock.logged_in = False
    online_mock.login_rejected = False
    online_mock.async_login = AsyncMock(return_value=True)
    online_mock.async_get_power_planner = AsyncMock(return_value=_VALID_PP_PAYLOAD)
    device.online_client = online_mock

    await device.async_update()

    online_mock.async_login.assert_awaited_once()
    online_mock.async_get_power_planner.assert_awaited_once()
    assert device.available is True
    assert device.get_current_usage() == pytest.approx(195.4)


@pytest.mark.asyncio
async def test_device_raises_when_both_legacy_and_online_fail(mock_hass, mock_session):
    device = KepcoDevice(mock_hass, "entry_both_fail", "user1", "pw1", mock_session)
    device.api_client = AsyncMock()
    device.api_client.async_get_recent_usage.side_effect = KepcoApiError("legacy down")

    online_mock = MagicMock()
    online_mock.logged_in = False
    online_mock.login_rejected = False
    online_mock.async_login = AsyncMock(return_value=False)
    device.online_client = online_mock

    with pytest.raises(UpdateFailed):
        await device.async_update()
    assert device.available is False


def _make_online_client(post_responses: list[MagicMock]) -> KepcoOnlineClient:
    """Build a KepcoOnlineClient with a pre-bootstrapped config and mocked session."""
    session = MagicMock()
    session.cookies = MagicMock()
    session.post = AsyncMock(side_effect=post_responses)

    client = KepcoOnlineClient(session, "user1", "pw1")
    cfg = _make_test_cfg()
    keys = _derive_keys(cfg)

    async def _fake_bootstrap() -> None:
        client._cfg = cfg
        client._keys = keys
        client._integrity_buffer = b"integrity:test:" + b"\x11" * (37 * 32)
        client._cookie_set_at = 10**12

    client._bootstrap = AsyncMock(side_effect=_fake_bootstrap)
    client._cfg = cfg
    client._keys = keys
    client._integrity_buffer = b"integrity:test:" + b"\x11" * (37 * 32)
    client._cookie_set_at = 10**12
    return client


def _resp(status: int, payload: dict | str = "") -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.headers = {}
    r.text = json.dumps(payload) if isinstance(payload, dict) else payload
    return r


@pytest.mark.asyncio
async def test_online_403_on_api_triggers_rebootstrap_and_relogin():
    """HTTP 403 on a data endpoint must re-bootstrap, re-login, and retry."""
    client = _make_online_client(
        [
            _resp(403, "forbidden"),  # initial powerPlanner -> 403
            _resp(200, {"dma_loginData2": {"result": "OK"}}),  # re-login -> OK
            _resp(200, _VALID_PP_PAYLOAD),  # retried powerPlanner -> OK
        ]
    )
    client._logged_in = True
    client._cust_no = "TEST-CUST-001"
    client._chg_ymd = "20260101"

    data = await client.async_get_power_planner()

    assert data == _VALID_PP_PAYLOAD
    assert client.logged_in is True
    assert client._bootstrap.await_count == 1
    assert client._session.post.await_count == 3


@pytest.mark.asyncio
async def test_online_403_on_login_retries_once_without_recursion():
    """HTTP 403 on login itself re-bootstraps once; persistent 403 raises KepcoAuthError."""
    client = _make_online_client([_resp(403), _resp(403)])

    with pytest.raises(KepcoAuthError, match="403"):
        await client.async_login()

    assert client.logged_in is False
    assert client._bootstrap.await_count == 1
    assert client._session.post.await_count == 2


@pytest.mark.asyncio
async def test_online_session_expired_json_triggers_relogin_and_retry():
    """HTTP 200 with rsMsg.statusCode=='E' must trigger re-login and succeed on retry."""
    client = _make_online_client(
        [
            _resp(200, {"rsMsg": {"statusCode": "E", "message": "잘못된 접근입니다."}}),
            _resp(200, {"dma_loginData2": {"result": "YES"}}),
            _resp(200, _VALID_PP_PAYLOAD),
        ]
    )
    client._logged_in = True
    client._cust_no = "TEST-CUST-001"
    client._chg_ymd = "20260101"

    data = await client.async_get_power_planner()

    assert data == _VALID_PP_PAYLOAD
    assert client.logged_in is True
    assert client._bootstrap.await_count == 1
    assert client._session.post.await_count == 3


def test_session_expired_detection_ignores_present_but_empty_key():
    """A payload that carries the expected key is never a session expiry."""
    err = {"rsMsg": {"statusCode": "E"}}
    assert _is_session_expired_response(err, "dlt_myPageAppendList") is True
    assert (
        _is_session_expired_response(
            {**err, "dlt_myPageAppendList": []}, "dlt_myPageAppendList"
        )
        is False
    )
    assert _is_session_expired_response({"rsMsg": {"statusCode": "S"}}, "k") is False


@pytest.mark.asyncio
async def test_online_login_rejection_is_latched():
    """An explicit credential rejection must not be retried on later polls."""
    client = _make_online_client([_resp(200, {"dma_loginData2": {"result": "NO"}})])

    assert await client.async_login() is False
    assert client.login_rejected is True
    assert await client.async_login() is False
    assert client._session.post.await_count == 1


@pytest.mark.asyncio
async def test_online_login_without_verdict_is_not_latched():
    """A malformed login answer is transient and stays retryable."""
    client = _make_online_client([_resp(200, {"rsMsg": {"statusCode": "E"}})])

    assert await client.async_login() is False
    assert client.login_rejected is False


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["OK", "YES"])
async def test_online_login_accepts_success_verdicts(verdict):
    """The live server answers "OK" on success; "YES" is kept for compatibility."""
    client = _make_online_client([_resp(200, {"dma_loginData2": {"result": verdict}})])

    assert await client.async_login() is True
    assert client.logged_in is True
    assert client.login_rejected is False


@pytest.mark.asyncio
async def test_online_unknown_login_verdict_is_not_latched():
    """Only an explicit "NO" latches; unknown verdicts stay retryable."""
    client = _make_online_client([_resp(200, {"dma_loginData2": {"result": "PWDCHG"}})])

    assert await client.async_login() is False
    assert client.login_rejected is False


@pytest.mark.asyncio
async def test_online_retry_budget_is_shared_after_relogin():
    """After a session-expiry relogin, a 403 on the retried call must not relogin again."""
    client = _make_online_client(
        [
            _resp(200, {"rsMsg": {"statusCode": "E"}}),  # powerPlanner -> expired
            _resp(200, {"dma_loginData2": {"result": "YES"}}),  # relogin -> OK
            _resp(403, "forbidden"),  # retried powerPlanner -> 403
        ]
    )
    client._logged_in = True
    client._cust_no = "TEST-CUST-001"

    with pytest.raises(KepcoAuthError, match="403"):
        await client.async_get_power_planner()
    assert client._session.post.await_count == 3


@pytest.mark.asyncio
async def test_online_persistent_error_after_relogin_is_api_error():
    """rsMsg 'E' right after a fresh login is a business error, not an auth failure."""
    err = {"rsMsg": {"statusCode": "E"}}
    client = _make_online_client(
        [
            _resp(200, err),
            _resp(200, {"dma_loginData2": {"result": "YES"}}),
            _resp(200, err),
        ]
    )
    client._logged_in = True
    client._cust_no = "TEST-CUST-001"

    with pytest.raises(KepcoApiError):
        await client.async_get_power_planner()
    assert client._session.post.await_count == 3


def test_clear_ws_cookies_matches_host_and_dotted_domain():
    """Stale WebSuit cookies are removed whether host-only or domain-scoped."""
    session = MagicMock()
    session.cookies = Cookies()
    session.cookies.set("__ws", "a", domain="online.kepco.co.kr")
    session.cookies.set("__ws_pow", "b", domain=".online.kepco.co.kr")
    session.cookies.set("__ws", "c", domain="example.com")
    session.cookies.set("JSESSIONID", "d", domain="online.kepco.co.kr")
    client = KepcoOnlineClient(session, "user1", "pw1")

    client._clear_ws_cookies()

    remaining = {(c.name, c.domain) for c in session.cookies.jar}
    assert remaining == {("__ws", "example.com"), ("JSESSIONID", "online.kepco.co.kr")}


@pytest.mark.asyncio
async def test_device_skips_online_fallback_after_credential_rejection(
    mock_hass, mock_session
):
    device = KepcoDevice(mock_hass, "entry_online", "user1", "pw1", mock_session)
    online_mock = MagicMock()
    online_mock.login_rejected = True
    online_mock.async_login = AsyncMock()
    device.online_client = online_mock

    await device._try_online_power_planner()

    online_mock.async_login.assert_not_awaited()
