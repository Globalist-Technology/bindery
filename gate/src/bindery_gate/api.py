"""HTTP entry points: uvicorn bindery_gate.api:app"""
import secrets
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from .config import Settings, get_settings
from .errors import GateError, WebhookRejected
from .schemas import InboundChange

bearer = HTTPBearer()


class EventsNotice(BaseModel):
    event_ids: list[int]


def create_app(settings: Settings | None = None, gate=None) -> FastAPI:
    app = FastAPI(title='Bindery gate')

    def get_gate():
        nonlocal gate
        if gate is None:
            from .worker import get_gate as worker_gate
            gate = worker_gate()
        return gate

    def current_settings() -> Settings:
        return settings or get_settings()

    def caller(credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]) -> str:
        for name, token in current_settings().tokens.items():
            if secrets.compare_digest(credentials.credentials, token.get_secret_value()):
                return name
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, 'Invalid token', headers={'WWW-Authenticate': 'Bearer'})

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.post('/v1/events', status_code=status.HTTP_202_ACCEPTED)
    def events(notice: EventsNotice, _caller: Annotated[str, Depends(caller)]):
        """Odoo notifies pending bindery.event ids; the worker claims and processes them."""
        if notice.event_ids:
            get_gate().dispatch_events(notice.event_ids)
        return {'queued': len(notice.event_ids)}

    @app.post('/v1/backends/{code}/changes', status_code=status.HTTP_202_ACCEPTED)
    def changes(code: str, changes: list[InboundChange], _caller: Annotated[str, Depends(caller)]):
        """Generic inbound entry: anything that can tell which remote records changed."""
        try:
            received = get_gate().receive_changes(code, changes)
        except (GateError, psycopg.Error) as error:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, 'Inbox unavailable') from error
        return {'inbox_id': received.inbox_id, 'queued': received.changes}

    @app.post('/v1/backends/{code}/webhook', status_code=status.HTTP_202_ACCEPTED)
    async def webhook(code: str, request: Request):
        """Native webhook of the remote system: stored in the inbox, then authenticated and parsed."""
        max_bytes = current_settings().inbox_max_bytes
        if int(request.headers.get('content-length') or 0) > max_bytes:
            raise HTTPException(413, 'Payload too large')
        body = await request.body()
        if len(body) > max_bytes:
            raise HTTPException(413, 'Payload too large')
        try:
            received = await run_in_threadpool(get_gate().receive_webhook, code, dict(request.headers), body)
        except WebhookRejected as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error
        except (GateError, psycopg.Error) as error:
            # Not stored: the remote system must see a failure and send it again.
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, 'Inbox unavailable') from error
        return {'inbox_id': received.inbox_id, 'state': received.state, 'queued': received.changes}

    return app


app = create_app()
