import base64
import json
import os
from time import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pyncm import apis
from pyncm.apis import login, user
from requests import Response

from app.config import Settings
from app.services import netease_client
from app.services.netease_client import InvalidAuthInput, InvalidCookie, NeteaseClient, NotLoggedIn


def test_qr_session_persistence_and_account_validation(tmp_path, monkeypatch):
    config = Settings(_env_file=None, data_dir=tmp_path)
    token, cookie = "test-unapproved-qr-key", "test-cookie-from-net-ease"
    old = int(time() * 1000) - 1000

    def poll(attempt, *, session, proof, device_token):
        assert attempt.upstream_key == token and attempt.session is session
        assert proof is None and device_token is None
        session.cookies.set("temporary", "not-a-session-cookie", domain=".music.163.com", path="/")
        return {"code": 803, "cookie": f"MUSIC_U={cookie}; __csrf=fake-csrf"}

    def status(*, session):
        assert session.cookies.get("MUSIC_U") == cookie
        assert not session.cookies.get("temporary")
        assert session.csrf_token == "fake-csrf"
        return {"code": 200, "account": {"id": 77}, "profile": {"nickname": "测试账号", "vipType": 11}}

    def playlists(uid, *, session, offset, limit):
        assert uid == "77" and offset == 10 and limit == 20
        return {"code": 200, "playlist": []}

    monkeypatch.setattr(netease_client, "qr_unikey", lambda *, session: {"code": 200, "unikey": token})
    monkeypatch.setattr(netease_client, "qr_check", poll)
    render = Mock(wraps=netease_client.segno.make)
    monkeypatch.setattr(netease_client.segno, "make", render)
    monkeypatch.setattr(login, "GetCurrentLoginStatus", status)
    monkeypatch.setattr(netease_client, "membership_info", lambda *, session: {
        "code": 200, "data": {"associator": {"expireTime": old}},
    })
    monkeypatch.setattr(user, "GetUserPlaylists", playlists)

    client = NeteaseClient(config)
    assert client.status() == {"logged_in": False}
    qr = client.qr_key()
    key, image = qr["key"], qr["image"]
    assert key != token
    address = urlsplit(render.call_args.args[0])
    assert (address.scheme, address.netloc, address.path) == ("https", "music.163.com", "/st/platform/scanlogin")
    assert parse_qs(address.query)["codekey"] == [token]
    assert parse_qs(address.query)["chainId"] == [client._pending.chain_id]
    assert image.startswith("data:image/png;base64,")
    assert base64.b64decode(image.split(",", 1)[1]).startswith(b"\x89PNG\r\n\x1a\n")
    assert client.qr_poll("wrong-key") == {"code": 800}
    approved = client.qr_poll(key)
    assert approved["code"] == 803 and "cookie" not in approved
    assert approved["account"]["vip_expired"] is True
    assert approved["account"]["user_id"] == "77"
    assert json.loads(config.session_path.read_text(encoding="utf-8"))["pyncm_session"].startswith("PYNCM")
    if os.name == "posix":
        assert config.session_path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob("*.tmp"))
    client.close()

    restarted = NeteaseClient(config)
    try:
        restarted.restore()
        assert restarted.playlists(10, 20) == {"code": 200, "playlist": []}
        assert restarted.status()["nickname"] == "测试账号"
        assert restarted.logout() == {"logged_in": False}
        assert not config.session_path.exists()
    finally:
        restarted.close()


@pytest.mark.parametrize("has_account", [False, True])
def test_qr_account_check_rejection_is_terminal_and_preserves_previous_session(tmp_path, monkeypatch, caplog, has_account):
    config = Settings(_env_file=None, data_dir=tmp_path)
    key, candidate_cookie = "test-sensitive-qr-key", "blocked-candidate-cookie"
    response = {"code": "8821", "message": "untrusted provider text"}

    def status(*, session):
        if session.cookies.get("MUSIC_U") == "existing-cookie":
            return {"code": 200, "account": {"id": 77}}
        assert session.cookies.get("MUSIC_U") == candidate_cookie
        return response

    monkeypatch.setattr(netease_client, "qr_unikey", lambda **_: {"code": 200, "unikey": key})
    monkeypatch.setattr(netease_client, "qr_check", lambda *_, **__: {
        "code": 803, "cookie": f"MUSIC_U={candidate_cookie}",
    })
    monkeypatch.setattr(login, "GetCurrentLoginStatus", status)

    client = NeteaseClient(config)
    try:
        if has_account:
            client.login_cookie("existing-cookie")
        active = client.session
        handle = client.qr_key()["key"]
        temp = client._pending.session
        close = Mock(wraps=temp.close)
        monkeypatch.setattr(temp, "close", close)
        saved = config.session_path.read_bytes() if has_account else None

        result = client.qr_poll(handle)
        assert result["code"] == 8821 and result["stage"] == "account_check"
        assert result["can_verify"] is False
        assert "网易云官网" in result["detail"]
        assert "手机已确认" in result["detail"]
        assert "account" not in result and "cookie" not in result
        close.assert_called_once_with()
        assert client.session is active
        assert client.status()["logged_in"] == has_account
        assert client.qr_poll(handle) == {"code": 800}
        if has_account:
            assert config.session_path.read_bytes() == saved
        else:
            assert not config.session_path.exists()
        assert caplog.text.count("stage=account_check code=8821") == 1
        for secret in (key, candidate_cookie, "untrusted provider text", "existing-cookie"):
            assert secret not in caplog.text and secret not in str(result)
    finally:
        client.close()


def test_qr_retries_only_with_a_fresh_proof_for_same_attempt(tmp_path, monkeypatch, caplog):
    config = Settings(_env_file=None, data_dir=tmp_path)
    now = [100.0]
    calls = []
    old_cookie, new_cookie = "prior-login-cookie", "new-login-cookie"
    secret = "fixture-real-user-proof"
    device = "fixture-device-proof"
    fake_key = "upstream-private-qr-key"
    monkeypatch.setattr(netease_client, "monotonic", lambda: now[0])
    monkeypatch.setattr(netease_client, "qr_unikey", lambda **_: {"code": 200, "unikey": fake_key})

    def check(attempt, *, session, proof, device_token):
        assert session is client._pending.session
        assert not session.cookies.get("MUSIC_U")
        calls.append((attempt, proof, device_token))
        if proof != "second-distinct-proof":
            session.cookies.set("MUSIC_U", new_cookie, domain=".music.163.com", path="/")
            return {"code": "8821", "message": "ignore untrusted data", "cookie": f"MUSIC_U={new_cookie}"}
        session.cookies.set("MUSIC_U", new_cookie, domain=".music.163.com", path="/")
        return {"code": 803, "cookie": "__csrf=fixture-only-csrf; tracking=not-persisted"}

    def account(*, session):
        current = session.cookies.get("MUSIC_U")
        assert not session.cookies.get("tracking")
        if current == new_cookie:
            assert session.csrf_token == "fixture-only-csrf"
        assert current in (old_cookie, new_cookie)
        return {"code": 200, "account": {"id": 10 if current == old_cookie else 20}}

    monkeypatch.setattr(netease_client, "qr_check", check)
    monkeypatch.setattr(login, "GetCurrentLoginStatus", account)
    client = NeteaseClient(config)
    try:
        assert client.login_cookie(old_cookie)["user_id"] == "10"
        original = config.session_path.read_bytes()
        handle = client.qr_key()["key"]
        attempt = client._pending
        with pytest.raises(InvalidAuthInput, match="没有等待"):
            client.qr_verify(handle, secret, device)
        pending = client.qr_poll(handle)
        assert pending["code"] == 8821 and pending["can_verify"] and pending["stage"] == "qr_poll"
        assert client.qr_poll(handle) == pending
        assert client.qr_verify(fake_key, secret, device) == {"code": 800}
        with pytest.raises(InvalidAuthInput, match="格式不正确"):
            client.qr_verify(handle, "bad\nproof", device)
        assert calls == [(attempt, None, None)]

        still_pending = client.qr_verify(handle, secret, device)
        assert still_pending["stage"] == "qr_verify" and still_pending["can_verify"]
        assert config.session_path.read_bytes() == original
        now[0] += config.qr_poll_seconds
        assert "已提交" in client.qr_verify(handle, secret, device)["detail"]
        assert client.qr_poll(handle)["code"] == 8821 and len(calls) == 2
        approved = client.qr_verify(handle, "second-distinct-proof", device)
        assert approved["code"] == 803 and approved["account"]["user_id"] == "20"
        assert calls == [(attempt, None, None), (attempt, secret, device), (attempt, "second-distinct-proof", device)]
        assert client.qr_verify(handle, secret, device) == {"code": 800}
        assert config.session_path.read_bytes() != original
        for hidden in (secret, device, handle, fake_key, new_cookie, "ignore untrusted data"):
            assert hidden not in caplog.text and hidden not in str(pending) + str(still_pending) + str(approved)
    finally:
        client.close()


@pytest.mark.parametrize("terminal", ["expired", "verification_limit", "8830", "no_cookie"])
def test_qr_failed_or_expired_proof_never_activates_session(tmp_path, monkeypatch, terminal):
    cfg = Settings(_env_file=None, data_dir=tmp_path, qr_max_verifications=1)
    now = [100.0]
    check = Mock(side_effect=[{"code": 8821}, {"code": 8821 if terminal == "verification_limit" else
                 8830 if terminal == "8830" else 803}])
    monkeypatch.setattr(netease_client, "monotonic", lambda: now[0])
    monkeypatch.setattr(netease_client, "qr_unikey", lambda **_: {"code": 200, "unikey": "test-upstream-key"})
    monkeypatch.setattr(netease_client, "qr_check", check)
    client = NeteaseClient(cfg)
    try:
        handle = client.qr_key()["key"]
        assert client.qr_poll(handle)["can_verify"]
        if terminal == "expired":
            now[0] += cfg.qr_ttl_seconds
            assert client.qr_verify(handle, "unused-proof", "unused-device") == {"code": 800}
            assert check.call_count == 1
        elif terminal == "no_cookie":
            with pytest.raises(NotLoggedIn, match="没有收到有效"):
                client.qr_verify(handle, "new-proof", "verified-device")
        else:
            rejected = client.qr_verify(handle, "new-proof", "verified-device")
            assert rejected["code"] == (8830 if terminal == "8830" else 8821)
            assert not rejected.get("can_verify")
        assert client.qr_poll(handle) == {"code": 800}
        assert not cfg.session_path.exists()
    finally:
        client.close()


def test_qr_upstream_transport_preserves_chain_and_sends_actual_proof(monkeypatch):
    session = netease_client.ProviderSession(2)
    attempt = netease_client.QrAttempt("opaque-handle", "upstream-key", "trace-id", session, 200)
    encrypted_inputs = []
    def encrypt(payload):
        encrypted_inputs.append(json.loads(payload))
        return {"params": "encrypted-params", "encSecKey": "encrypted-key"}
    monkeypatch.setattr(netease_client, "WeapiEncrypt", encrypt)
    post = Mock()
    post.return_value.json.return_value = {"code": 801}
    monkeypatch.setattr(session, "post", post)
    try:
        assert netease_client.qr_unikey(session=session) == {"code": 801}
        post.assert_called_with("/weapi/login/qrcode/unikey", params={"csrf_token": ""},
                                data={"params": "encrypted-params", "encSecKey": "encrypted-key"}, headers=None)
        netease_client.qr_check(attempt, session=session)
        netease_client.qr_check(attempt, session=session, proof="human-proof", device_token="official-device")
        post.assert_called_with("/weapi/login/qrcode/client/login", params={"csrf_token": ""},
                                data={"params": "encrypted-params", "encSecKey": "encrypted-key"},
                                headers={"X-loginMethod": "QrCode", "x-login-chain-id": "trace-id"})
        assert encrypted_inputs == [
            {"type": 1, "csrf_token": ""},
            {"type": 1, "key": "upstream-key", "csrf_token": ""},
            {"type": 1, "key": "upstream-key", "csrf_token": "", "secureCaptcha": "human-proof",
             "ydDeviceToken": "official-device"},
        ]
    finally:
        session.close()


def test_cookie_is_not_persisted_until_verified_and_only_logged_in_can_download(tmp_path, monkeypatch):
    config = Settings(_env_file=None, data_dir=tmp_path)
    client = NeteaseClient(config)

    def status(*, session):
        if session.cookies.get("MUSIC_U") == "valid-test-cookie":
            return {"code": 200, "account": {"id": 81}, "profile": {"nickname": "已登录"}}
        return {"code": 200, "account": None}

    def encrypt(payload):
        assert json.loads(payload) == {"id": "123", "level": "lossless", "csrf_token": ""}
        return {"params": "fixture-params", "encSecKey": "fixture-key"}

    def request(session, method, path, *, params, data):
        assert method == "POST" and path == "/weapi/song/enhance/download/url/v1"
        assert session.cookies.get("MUSIC_U") == "valid-test-cookie"
        assert params == {"csrf_token": ""}
        assert data == {"params": "fixture-params", "encSecKey": "fixture-key"}
        response = Response()
        response.status_code = 200
        response._content = b'{"code":200,"data":{"id":123,"code":200,"type":"flac","level":"lossless"}}'
        return response

    monkeypatch.setattr(login, "GetCurrentLoginStatus", status)
    monkeypatch.setattr(apis, "WeapiEncrypt", encrypt)
    monkeypatch.setattr(netease_client.ProviderSession, "request", request)
    try:
        with pytest.raises(NotLoggedIn):
            client.audio(123, "lossless")
        with pytest.raises(InvalidCookie):
            client.login_cookie("unsafe, cookie")
        with pytest.raises(NotLoggedIn):
            client.login_cookie("expired-test-cookie")
        assert not config.session_path.exists()
        assert client.login_cookie("other=123; MUSIC_U=valid-test-cookie; other2=xyz")["logged_in"]
        assert client.audio(123, "lossless")["data"]["level"] == "lossless"
        assert config.session_path.exists()
    finally:
        client.close()
