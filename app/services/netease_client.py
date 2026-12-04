"""Bounded, cookie-isolated access to the pinned PyNCM SDK."""
import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass, field
from hashlib import sha256
from http.cookies import CookieError, SimpleCookie
from io import BytesIO
from secrets import randbelow, token_urlsafe
from threading import RLock
from time import monotonic, time
from urllib.parse import urlencode

import pyncm
import requests
import segno
from pyncm.apis import WeapiCryptoRequest, login, playlist, track, user
from pyncm.utils.crypto import WeapiEncrypt

from .atomic import atomic_target
from .netease import RateLimited, check_code

logger = logging.getLogger(__name__)
QR_CODES = (800, 801, 802, 803, 8821, 8830)


class ProviderError(RuntimeError):
    pass


class NotLoggedIn(ProviderError):
    pass


class VerificationRequired(ProviderError):
    code = 8821

    def __init__(self):
        super().__init__(
            f"网易云要求安全验证（代码 {self.code}）。请先在网易云官网完成登录验证。"
        )


class InvalidAuthInput(ValueError):
    pass


class InvalidCookie(InvalidAuthInput):
    pass


class ProviderSession(pyncm.Session):
    def __init__(self, timeout):
        super().__init__()
        self.timeout = timeout

    def request(self, method, url, *args, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("allow_redirects", False)
        result = super().request(method, url, *args, **kwargs)
        check_code(result.status_code)
        if result.status_code == 401:
            raise NotLoggedIn("请先登录网易云音乐")
        if not result.ok or result.is_redirect:
            raise ProviderError(f"网易云返回 HTTP {result.status_code}")
        return result


@dataclass(repr=False)
class QrAttempt:
    handle: str
    upstream_key: str
    chain_id: str
    session: ProviderSession
    expires: float
    code: int = 801
    next_poll: float = 0
    proofs: set[bytes] = field(default_factory=set)


def _qr_request(path, data, *, session, headers=None):
    # The SDK's decorated calls can log plaintext request data at DEBUG.
    # Send the official browser's user-completed proof without that wrapper.
    response = session.post(
        path,
        params={"csrf_token": session.csrf_token},
        data=WeapiEncrypt(json.dumps({**data, "csrf_token": session.csrf_token})),
        headers=headers,
    )
    try:
        return response.json()
    except requests.exceptions.JSONDecodeError:
        raise ProviderError("网易云返回了无法识别的扫码状态") from None


def qr_unikey(*, session):
    return _qr_request("/weapi/login/qrcode/unikey", {"type": 1}, session=session)


def qr_check(attempt, *, session, proof=None, device_token=None):
    payload = {"key": attempt.upstream_key, "type": 1}
    if proof is not None:
        payload.update(secureCaptcha=proof, ydDeviceToken=device_token)
    return _qr_request(
        "/weapi/login/qrcode/client/login", payload, session=session,
        headers={"X-loginMethod": "QrCode", "x-login-chain-id": attempt.chain_id},
    )


@WeapiCryptoRequest
def membership_info():
    return "/weapi/music-vip-membership/client/vip/info", {}


@WeapiCryptoRequest
def web_download_url(song_id: int, level: str):
    # Use the web download endpoint with the verified web session, not a playback URL.
    return "/weapi/song/enhance/download/url/v1", {"id": str(song_id), "level": level}


def mapping(value):
    return value if isinstance(value, dict) else {}


def _drop_pending_auth_cookie(session):
    for cookie in list(session.cookies):
        if cookie.name == "MUSIC_U":
            session.cookies.clear(cookie.domain, cookie.path, cookie.name)


class NeteaseClient:
    def __init__(self, settings):
        self.settings = settings
        self._lock = RLock()
        self.session = self._new()
        self._pending = None
        self._account = None

    def _new(self):
        return ProviderSession(self.settings.provider_timeout)

    @staticmethod
    def _request(api, session, *args, codes=(200,), **kwargs):
        try:
            result = api(*args, session=session, **kwargs)
        except requests.RequestException:
            raise ProviderError("无法连接网易云，请检查容器网络后重试") from None
        if not isinstance(result, dict):
            raise ProviderError("网易云返回了无法识别的数据")
        code = result.get("code")
        check_code(code)
        if isinstance(code, str) and re.fullmatch(r"-?[0-9]{1,8}", code):
            code = int(code)
            result = {**result, "code": code}
        if code == VerificationRequired.code and (codes is None or code not in codes):
            raise VerificationRequired()
        if codes is not None and (type(code) is not int or code not in codes):
            if code in (301, -101, 401):
                raise NotLoggedIn("请先登录网易云音乐")
            raise ProviderError(f"网易云请求未成功（代码 {code if isinstance(code, int) else '未知'}）")
        return result

    @staticmethod
    def _cookie_value(raw):
        raw = raw.strip()
        if "MUSIC_U=" in raw:
            raw = raw.partition("MUSIC_U=")[2].partition(";")[0].strip()
        if not re.fullmatch(r"""[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{8,4096}""", raw):
            raise InvalidCookie("MUSIC_U 格式不正确")
        return raw

    def _account_for(self, session):
        session.csrf_token = next((c.value for c in session.cookies if c.name == "__csrf"), "")
        result = self._request(login.GetCurrentLoginStatus, session)
        data = mapping(result.get("data")) or result
        account, profile = mapping(data.get("account")), mapping(data.get("profile"))
        uid = account.get("id") or profile.get("userId")
        if not isinstance(uid, int) or uid < 1:
            raise NotLoggedIn("登录已失效，请重新登录")
        vip = profile.get("vipType", account.get("vipType"))
        expires = None
        if vip:
            try:
                member = self._request(membership_info, session)
                member = mapping(member.get("data")) or member
                times = [
                    mapping(member.get(key)).get("expireTime")
                    for key in ("associator", "musicPackage", "redVipAnnual")
                ] + [member.get("vipExpireTime"), account.get("vipExpireTime")]
                expires = max((v for v in times if type(v) is int and v > 0), default=None)
            except (ProviderError, RateLimited):
                pass  # Membership status is optional; download permissions are checked by the provider.
        return {
            "logged_in": True,
            "user_id": str(uid),
            "nickname": profile.get("nickname") or str(uid),
            "vip_type": vip,
            "vip_expires_at_ms": expires,
            "vip_expired": expires < int(time() * 1000) if expires else None,
        }

    def _activate(self, session):
        if not any(c.name == "MUSIC_U" and c.value for c in session.cookies):
            raise NotLoggedIn("没有收到有效的登录凭据")
        status = self._account_for(session)
        with atomic_target(self.settings.session_path) as tmp:
            tmp.write_text(json.dumps({"pyncm_session": pyncm.DumpSessionAsString(session)}), encoding="utf-8")
            tmp.chmod(0o600)
        old, self.session = self.session, session
        self._account = status
        old.close()
        return status

    def restore(self):
        with self._lock:
            path = self.settings.session_path
            if not path.is_file():
                return
            text = path.read_text(encoding="utf-8").strip()
            dump = json.loads(text)["pyncm_session"] if text.startswith("{") else text
            saved = pyncm.LoadSessionFromString(dump)
            try:
                self.session.load(saved.dump())
            finally:
                saved.close()
            self._account = self._account_for(self.session)

    def status(self):
        with self._lock:
            if not any(c.name == "MUSIC_U" and c.value for c in self.session.cookies):
                return {"logged_in": False}
            try:
                self._account = self._account_for(self.session)
            except NotLoggedIn:
                self._account = None
            return self._account or {"logged_in": False}

    def login_cookie(self, raw):
        with self._lock:
            candidate = self._new()
            try:
                candidate.cookies.set("MUSIC_U", self._cookie_value(raw), domain=".music.163.com", path="/")
                account = self._activate(candidate)
                self._clear_pending()
                return account
            finally:
                if self.session is not candidate:
                    candidate.close()

    def _clear_pending(self):
        if self._pending:
            self._pending.session.close()
        self._pending = None

    def qr_key(self):
        with self._lock:
            self._clear_pending()
            session = self._new()
            try:
                result = self._request(qr_unikey, session)
                key = result.get("unikey") or mapping(result.get("data")).get("unikey")
                if not isinstance(key, str) or not key or len(key) > 256:
                    raise ProviderError("网易云未返回扫码令牌")
                _drop_pending_auth_cookie(session)
                chain_id = f"v1_unknown-{randbelow(1_000_000)}_web_login_{int(time() * 1000)}"
                url = "https://music.163.com/st/platform/scanlogin?" + urlencode({
                    "codekey": key, "chainId": chain_id, "hdw_device": "web",
                    "hdw_appid": "web", "hitExp": "1",
                })
                image = BytesIO()
                segno.make(url, error="m", micro=False).save(image, kind="png", scale=5)
                handle = token_urlsafe(24)
                self._pending = QrAttempt(handle, key, chain_id, session, monotonic() + self.settings.qr_ttl_seconds)
                return {
                    "key": handle,
                    "image": "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii"),
                    "expires_in": self.settings.qr_ttl_seconds,
                    "poll_after_seconds": self.settings.qr_poll_seconds,
                }
            except VerificationRequired as exc:
                logger.warning("NetEase QR verification required: stage=qr_key code=%d", exc.code)
                raise
            finally:
                if not self._pending:
                    session.close()

    @staticmethod
    def _apply_qr_cookies(candidate, temporary, result):
        # Promote only the auth cookies; never persist the verification context.
        cookies = {
            c.name: c.value for c in temporary.cookies
            if c.name in ("MUSIC_U", "__csrf") and c.value and not c.is_expired()
        }
        raw = result.get("cookie")
        if isinstance(raw, str) and any(name not in cookies for name in ("MUSIC_U", "__csrf")):
            try:
                jar = SimpleCookie(raw)
            except CookieError:
                raise ProviderError("网易云返回了无效的登录凭据") from None
            for name in ("MUSIC_U", "__csrf"):
                if name in jar:
                    cookies.setdefault(name, jar[name].value)
        for name in ("MUSIC_U", "__csrf"):
            if cookies.get(name):
                candidate.cookies.set(name, cookies[name], domain=".music.163.com", path="/")

    def qr_poll(self, key):
        return self._poll_qr(key)

    def qr_verify(self, key, proof, device_token):
        if not all(re.fullmatch(r"[\x21-\x7e]{1,8192}", v) for v in (proof, device_token)):
            raise InvalidAuthInput("安全验证回执格式不正确")
        return self._poll_qr(key, proof=proof, device_token=device_token)

    @staticmethod
    def _qr_verification_result(detail=None, *, can_verify=False, stage="qr_poll"):
        return {
            "code": 8821,
            "stage": stage,
            "can_verify": can_verify,
            "detail": detail or "网易云需要额外安全验证。请在此页面完成验证，不用重新扫码。",
        }

    def _poll_qr(self, key, *, proof=None, device_token=None):
        with self._lock:
            attempt = self._pending
            if not attempt or key != attempt.handle:
                return {"code": 800}
            now = monotonic()
            if now >= attempt.expires:
                self._clear_pending()
                return {"code": 800}
            if proof is None and attempt.code == 8821:
                return self._qr_verification_result(can_verify=True)
            stage = "qr_poll"
            if proof is not None:
                if attempt.code != 8821:
                    raise InvalidAuthInput("当前二维码没有等待安全验证")
                digest = sha256(proof.encode("ascii")).digest()
                if digest in attempt.proofs:
                    return self._qr_verification_result("这次验证已提交，请重新打开安全验证。", can_verify=True)
                if now < attempt.next_poll and attempt.proofs:
                    return self._qr_verification_result("验证提交过于频繁，请稍后重新验证。", can_verify=True)
                attempt.proofs.add(digest)
                stage = "qr_verify"
            elif now < attempt.next_poll:
                return {"code": attempt.code}
            attempt.next_poll = now + self.settings.qr_poll_seconds
            try:
                result = self._request(
                    qr_check, attempt.session, attempt, proof=proof, device_token=device_token, codes=QR_CODES,
                )
                code = result["code"]
                if code != 803:
                    _drop_pending_auth_cookie(attempt.session)
                if code == 8821:
                    logger.warning("NetEase QR verification required: stage=%s code=%d", stage, code)
                    if len(attempt.proofs) >= self.settings.qr_max_verifications:
                        self._clear_pending()
                        return self._qr_verification_result("本次安全验证未通过。请在网易云官网确认账号状态。", stage=stage)
                    attempt.code = code
                    return self._qr_verification_result(can_verify=True, stage=stage)
                if code == 803:
                    stage = "account_check"
                    candidate = self._new()
                    try:
                        self._apply_qr_cookies(candidate, attempt.session, result)
                        status = self._activate(candidate)
                    finally:
                        self._clear_pending()
                        if self.session is not candidate:
                            candidate.close()
                    logger.info("NetEase QR session validated: stage=%s code=%d", stage, code)
                    return {"code": 803, "account": status}
            except VerificationRequired as exc:
                self._clear_pending()
                logger.warning("NetEase QR verification required: stage=%s code=%d", stage, exc.code)
                return self._qr_verification_result(f"手机已确认，但账号校验未通过：{exc}", stage=stage)
            except (ProviderError, RateLimited):
                self._clear_pending()
                raise
            if code in (800, 8830):
                self._clear_pending()
                if code == 8830:
                    logger.warning("NetEase QR verification required: stage=%s code=%d", stage, code)
                    return {"code": code, "stage": stage, "detail": "网易云要求进一步安全验证，请在网易云官网操作。"}
            else:
                attempt.code = code
            return {"code": code}

    def logout(self):
        with self._lock:
            self.settings.session_path.unlink(missing_ok=True)
            self._clear_pending()
            self.session.close()
            self.session = self._new()
            self._account = None
            return {"logged_in": False}

    def close(self):
        with self._lock:
            self._clear_pending()
            self.session.close()

    def _query(self, api, *args, require_login=False, **kwargs):
        with self._lock:
            if require_login and not self._account:
                raise NotLoggedIn("请先登录网易云音乐")
            try:
                return self._request(api, self.session, *args, **kwargs)
            except NotLoggedIn:
                self._account = None
                raise

    def audio(self, song_id, level):
        return self._query(web_download_url, song_id, level=level, require_login=True)

    def detail(self, song_ids):
        return self._query(track.GetTrackDetail, song_ids)

    def playlists(self, offset=0, limit=100):
        with self._lock:
            if not self._account:
                raise NotLoggedIn("请先登录网易云音乐")
            return self._query(user.GetUserPlaylists, self._account["user_id"], offset=offset, limit=limit)

    def playlist(self, playlist_id, limit=1000):
        return self._query(playlist.GetPlaylistInfo, playlist_id, limit=limit)

    def lyrics(self, song_id):
        return self._query(track.GetTrackLyrics, song_id)


async def call(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)
