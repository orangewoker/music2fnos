from urllib.parse import urlencode

from fastapi import APIRouter, Request

from app.config import QR_VERIFICATION_PATH, web_origin
from app.models import CookieIn, QrPollIn, QrVerifyIn
from app.services.netease_client import call

from .deps import Service

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/qr")
async def qr(request: Request, service: Service):
    result = await call(service.client.qr_key)
    console_origin = web_origin(str(request.url))
    frame_origin = service.settings.qr_frame_origin(console_origin)
    if frame_origin and console_origin:
        result["verification_url"] = f"{frame_origin}{QR_VERIFICATION_PATH}?{urlencode({'parent': console_origin})}"
    return result


@router.post("/qr/poll")
async def poll(data: QrPollIn, service: Service):
    result = await call(service.client.qr_poll, data.key.get_secret_value())
    if result.get("code") == 803:
        await service.login_ready()
    return result


@router.post("/qr/verify")
async def verify(data: QrVerifyIn, service: Service):
    result = await call(
        service.client.qr_verify,
        data.key.get_secret_value(),
        data.proof.get_secret_value(),
        data.device_token.get_secret_value(),
    )
    if result.get("code") == 803:
        await service.login_ready()
    return result


@router.get("/status")
async def status(service: Service):
    result = await call(service.client.status)
    if result.get("logged_in"):
        await service.login_ready()
    return result


@router.post("/cookie")
async def cookie(data: CookieIn, service: Service):
    result = await call(service.client.login_cookie, data.cookie.get_secret_value())
    await service.login_ready()
    return result


@router.post("/logout")
async def logout(service: Service):
    result = await call(service.client.logout)
    if not service.downloader.paused:
        service.downloader.pause("login")
        await service.wake()
    return result
