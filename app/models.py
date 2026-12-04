from typing import Annotated

from pydantic import BaseModel, Field, SecretStr, StringConstraints

from app.config import Quality

ResourceId = Annotated[int, Field(gt=0, le=2**63 - 1)]


class BatchIn(BaseModel):
    song_ids: list[ResourceId] = Field(min_length=1, max_length=1000)
    playlist: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)] = "网易云"
    quality: Quality | None = None


class CookieIn(BaseModel):
    cookie: SecretStr = Field(min_length=8, max_length=8192)


class QrPollIn(BaseModel):
    key: SecretStr = Field(min_length=1, max_length=256)


class QrVerifyIn(QrPollIn):
    proof: SecretStr = Field(min_length=1, max_length=8192)
    device_token: SecretStr = Field(min_length=1, max_length=8192)


class RetryIn(BaseModel):
    task_id: ResourceId
