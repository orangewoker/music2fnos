from typing import Annotated

from fastapi import Depends, Request

from app.service import AppService


def get_service(request: Request) -> AppService:
    return request.app.state.service


Service = Annotated[AppService, Depends(get_service)]
