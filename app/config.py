import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Quality = Literal["jymaster", "hires", "lossless", "exhigh", "standard"]
QR_VERIFICATION_PATH = "/auth/qr/verification"
LOOPBACK_CONSOLE_HOSTS = ("localhost", "127.0.0.1")
WEB_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")


def web_origin(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https") or not host or not WEB_HOST.fullmatch(host)
        or parts.username is not None or port == 0
    ):
        return None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default_port else "")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    data_dir: Path = Path("/data")
    music_dir: Path = Path("/music")
    ncm_inbox_dir: Path = Path("/ncm_inbox")
    default_quality: Quality = "lossless"
    folder_structure: Literal["playlist", "artist_album"] = "playlist"
    download_concurrency: int = Field(1, ge=1, le=2)
    request_delay_min: float = Field(2.5, ge=0, allow_inf_nan=False)
    request_delay_max: float = Field(5, ge=0, allow_inf_nan=False)
    save_lyrics: bool = True
    merge_tlrc: bool = True
    watch_inbox_enabled: bool = True
    delete_ncm_after_decrypt: bool = False
    cover_timeout: float = Field(5, gt=0, allow_inf_nan=False)
    max_cover_bytes: int = Field(16 * 1024 * 1024, gt=0)
    provider_timeout: float = Field(10, gt=0, allow_inf_nan=False)
    download_timeout: float = Field(60, gt=0, allow_inf_nan=False)
    qr_ttl_seconds: int = Field(180, gt=0)
    qr_poll_seconds: float = Field(2, ge=2, allow_inf_nan=False)
    qr_max_verifications: int = Field(3, ge=1, le=5)
    # The verification host serves only the frame, never the console or API.
    qr_verification_host: str = "qr.localhost"
    # Public site identifiers, not account credentials.
    qr_captcha_id: str = Field("73a18dc827b24b18ad0783701a75277d", pattern=r"^[a-f0-9]{32}$")
    qr_device_app_id: str = Field("9d0ef7e0905d422cba1ecf7e73d77e67", pattern=r"^[a-f0-9]{32}$")
    inbox_poll_seconds: float = Field(1, gt=0, allow_inf_nan=False)
    inbox_stable_seconds: float = Field(3, gt=0, allow_inf_nan=False)
    max_upload_bytes: int = Field(512 * 1024 * 1024, gt=0)
    allowed_hosts: str = "localhost,127.0.0.1"

    @model_validator(mode="after")
    def validate_delays(self):
        if self.request_delay_min > self.request_delay_max:
            raise ValueError("REQUEST_DELAY_MIN exceeds REQUEST_DELAY_MAX")
        host = self.qr_verification_host
        if host and (not WEB_HOST.fullmatch(host) or host in self.web_hosts):
            raise ValueError("QR_VERIFICATION_HOST must be a distinct hostname")
        return self

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "session.json"

    @property
    def processed_dir(self) -> Path:
        return self.ncm_inbox_dir / "processed"

    @property
    def web_hosts(self) -> list[str]:
        return list(dict.fromkeys(
            [*LOOPBACK_CONSOLE_HOSTS, *(host.strip().lower() for host in self.allowed_hosts.split(",") if host.strip())]
        ))

    def qr_frame_origin(self, console_origin: str | None) -> str | None:
        if not self.qr_verification_host or not console_origin or web_origin(console_origin) != console_origin:
            return None
        parts = urlsplit(console_origin)
        if parts.hostname not in self.web_hosts or parts.hostname == self.qr_verification_host:
            return None
        if self.qr_verification_host.endswith(".localhost") and parts.hostname not in LOOPBACK_CONSOLE_HOSTS:
            return None
        port = f":{parts.port}" if parts.port is not None else ""
        return f"{parts.scheme}://{self.qr_verification_host}{port}"
