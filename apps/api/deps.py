"""请求上下文与权限依赖。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings, get_settings
from core.db.session import get_session
from core.gate.rules import require_capability
from core.ids import ulid


@dataclass
class RequestCtx:
    session: Session
    clock: DbClock
    settings: Settings
    actor: str
    role: str
    trace_id: str

    def require(self, capability: str) -> None:
        require_capability(self.role, capability)


def get_db() -> Session:
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_trace(request: Request, x_trace_id: Annotated[str | None, Header()] = None) -> str:
    return x_trace_id or getattr(request.state, "trace_id", None) or ulid()


def get_ctx(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    x_actor_id: Annotated[str | None, Header()] = None,
    x_role: Annotated[str | None, Header()] = None,
) -> RequestCtx:
    trace_id = getattr(request.state, "trace_id", None) or ulid()
    role = (x_role or "viewer").strip().lower()
    actor = (x_actor_id or "web").strip()
    return RequestCtx(
        session=session,
        clock=DbClock(session),
        settings=get_settings(),
        actor=actor,
        role=role,
        trace_id=trace_id,
    )


Ctx = Annotated[RequestCtx, Depends(get_ctx)]
