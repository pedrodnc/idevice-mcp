from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Error(BaseModel):
    code: str
    message: str
    retryable: bool = False


class Response(BaseModel):
    status: Literal['ok', 'error', 'requires_user_action', 'running']
    ecid: str | None = None
    build: str | None = None
    timestamp: str = Field(default_factory=utc_now)
    data: dict[str, Any] = Field(default_factory=dict)
    error: Error | None = None

