from base64 import b64encode
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import QR_VERIFICATION_PATH, Settings, web_origin
from app.routers import auth, ncm, playlists, tasks
from app.routers.deps import Service
from app.service import AppService
from app.services.netease import RateLimited
from app.services.netease_client import InvalidAuthInput, NotLoggedIn, ProviderError, VerificationRequired

INDEX = Path(__file__).with_name("static") / "index.html"
CLOUD_CAPTCHA_ASSETS = (
    "https://cstaticdun.126.net https://cstaticdun1.126.net https://acstatic-dun.126.net"
)
CLOUD_CAPTCHA_FRAMES = (
    "https://c.dun.163.com https://c.dun.163yun.com https://ac.dun.163.com https://ac.dun.163yun.com"
)


def inline_script(name, attributes=""):
    # Keep app and isolated verification frame code in the same front-end file.
    script = INDEX.read_text(encoding="utf-8").split(f'<script id="{name}"{attributes}>', 1)[1].split("</script>", 1)[0]
    digest = b64encode(sha256(script.encode()).digest()).decode()
    return script, f"'sha256-{digest}'"


def create_app(settings=None, *, provider=None, transport=None):
    settings = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.service = AppService(settings, provider=provider, transport=transport)
        try:
            await app.state.service.start()
            yield
        finally:
            await app.state.service.stop()

    app = FastAPI(title="fnOS NCM Downloader", lifespan=lifespan)
    for module in (auth, playlists, tasks, ncm):
        app.include_router(module.router)
    app.mount("/assets", StaticFiles(directory=INDEX.parent / "vendor"), name="assets")

    @app.middleware("http")
    async def protect_api(request: Request, call_next):
        path = request.url.path
        host = request.headers.get("host", "").partition(":")[0].lower()
        if settings.qr_verification_host and host == settings.qr_verification_host:
            # Isolation is enforced by the server, not merely the browser frame.
            if path != QR_VERIFICATION_PATH or request.method != "GET":
                return JSONResponse({"detail": "Not found"}, status_code=404)
        elif path == QR_VERIFICATION_PATH:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if path.startswith("/api/"):
            origin = request.headers.get("origin")
            expected_origin = web_origin(str(request.url))
            if (request.headers.get("sec-fetch-site") in ("same-site", "cross-site")
                    or (origin and origin != expected_origin)):
                return JSONResponse({"detail": "请从本服务的页面操作"}, status_code=403)
        response = await call_next(request)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    hosts = settings.web_hosts + ([settings.qr_verification_host] if settings.qr_verification_host else [])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request, exc):
        return JSONResponse({"detail": "请求参数格式不正确"}, status_code=422)

    @app.exception_handler(InvalidAuthInput)
    async def bad_auth_input(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(NotLoggedIn)
    async def unauthenticated(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=401)

    @app.exception_handler(RateLimited)
    async def rate_limited(request, exc):
        return JSONResponse({"detail": "网易云暂时限制请求，请稍后重试"}, status_code=429)

    @app.exception_handler(VerificationRequired)
    async def verification_required(request, exc):
        return JSONResponse({"code": exc.code, "detail": str(exc)}, status_code=403)

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.get("/api/settings")
    async def public_settings(service: Service):
        cfg = service.settings
        return cfg.model_dump(include={
            "default_quality", "folder_structure", "download_concurrency",
            "save_lyrics", "merge_tlrc", "watch_inbox_enabled",
            "delete_ncm_after_decrypt", "max_upload_bytes",
        })

    @app.get("/", include_in_schema=False)
    def index(request: Request):
        _, script_hash = inline_script("app-code")
        frame_origin = settings.qr_frame_origin(web_origin(str(request.url))) or "'none'"
        return FileResponse(INDEX, headers={
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'self' {script_hash}; "
                "style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; "
                f"frame-src {frame_origin}; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            ),
        })

    @app.get(QR_VERIFICATION_PATH, include_in_schema=False)
    def qr_verification_frame(request: Request, parent: str):
        frame_origin = settings.qr_frame_origin(parent)
        if frame_origin is None or frame_origin != web_origin(str(request.url)):
            raise HTTPException(403, detail="此地址不能打开扫码验证")
        code, script_hash = inline_script("qr-verification-code", ' type="text/plain"')
        # The provider SDK needs storage. The sandbox therefore retains its own
        # origin, on a host that has no console resources or API access.
        return HTMLResponse(
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>网易易盾安全验证</title>"
            "<style>body{font:15px system-ui,sans-serif;color:#182130;margin:0;"
            "padding:12px;background:#fff;min-height:410px;overflow:hidden}p{margin:0 0 8px}</style></head>"
            f'<body data-parent-origin="{parent}" data-captcha="{settings.qr_captcha_id}" '
            f'data-device="{settings.qr_device_app_id}">'
            '<p id="status" role="status">正在加载网易易盾安全验证…</p><div id="challenge"></div>'
            f"<script>{code}</script></body></html>",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "sandbox allow-scripts allow-same-origin; default-src 'none'; base-uri 'none'; "
                    f"frame-ancestors {parent}; form-action 'none'; upgrade-insecure-requests; "
                    f"script-src {script_hash} 'unsafe-eval' {CLOUD_CAPTCHA_ASSETS} {CLOUD_CAPTCHA_FRAMES} "
                    "https://st.music.163.com/device/signature/create/deviceid.js https://*.nstool.netease.com; "
                    f"style-src 'unsafe-inline' {CLOUD_CAPTCHA_ASSETS}; "
                    f"img-src data: {CLOUD_CAPTCHA_ASSETS} {CLOUD_CAPTCHA_FRAMES} "
                    "https://necaptcha.nosdn.127.net https://necaptcha1.nosdn.127.net "
                    "https://nos.netease.com https://da.dun.163.com; "
                    f"frame-src {CLOUD_CAPTCHA_FRAMES}; connect-src {CLOUD_CAPTCHA_FRAMES} "
                    "https://ac-v6.dun.163yun.com https://c-v6.dun.163.com https://da.dun.163.com "
                    "https://ir-sdk.dun.163.com/v4/j/up https://ir-sdk.dun.163yun.com/v4/j/up "
                    "https://interface.music.163.com https://fp-upload.dun.163.com"
                ),
            },
        )

    return app


app = create_app()
