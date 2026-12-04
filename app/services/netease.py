"""Policy for interpreting authenticated provider responses, independent of SDK transport."""

import re
from typing import get_args

from app.config import Quality

QUALITY = get_args(Quality)


class RateLimited(Exception):
    pass


class TrialOnly(Exception):
    pass


def check_code(code):
    if str(code) in {"429", "403", "-460", "-462", "-445"}:
        raise RateLimited(str(code))


async def resolve_audio(fetch, song_id, requested):
    unavailable_codes = []
    for level in QUALITY[QUALITY.index(requested):]:
        response = await fetch(song_id, level)
        code = response.get("code")
        check_code(code)
        if str(code) != "200":
            raise ValueError("音质查询未成功")
        items = response.get("data")
        if isinstance(items, dict):
            items = [{"id": song_id, **items}]
        elif not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or str(item.get("id")) not in {str(song_id), f"{song_id}_0"}:
                continue
            if item.get("freeTrialInfo") not in (None, {}):
                raise TrialOnly()
            item_code = str(item.get("code", 200))
            check_code(item_code)
            if item_code == "200" and isinstance(item.get("url"), str) and item["url"]:
                return item, item.get("level") or level
            if item_code != "200" and re.fullmatch(r"-?[0-9]{1,8}", item_code) and item_code not in unavailable_codes:
                unavailable_codes.append(item_code)
    detail = f"（曲目代码 {', '.join(unavailable_codes)}）" if unavailable_codes else ""
    raise ValueError(f"网易云下载接口未返回完整音频{detail}")
