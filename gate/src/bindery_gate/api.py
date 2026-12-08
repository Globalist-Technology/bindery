"""HTTP entry points: uvicorn bindery_gate.api:app"""
import secrets
from typing import Annotated, Protocol

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from .config import Settings, get_settings
from .errors import GateError
from .schemas import InboundChange

bearer = HTTPBearer()


class Dispatcher(Protocol):
    def outbound(self, event_ids: list[int]) -> None: ...
    def inbound(self, backend_code: str, change: InboundChange) -> None: ...


class EventsNotice(BaseModel):
    event_ids: list[int]


def create_app(settings: Settings | None = None, dispatcher: Dispatcher | None = None, gate=None) -> FastAPI:
    app = FastAPI(title='Bindery gate')

    def get_dispatcher() -> Dispatcher:
        nonlocal dispatcher
        if dispatcher is None:
            from .worker import CeleryDispatcher
            dispatcher = CeleryDispatcher()
        return dispatcher

    def get_gate():
        nonlocal gate
        if gate is None:
            from .worker import get_gate as worker_gate
            gate = worker_gate()
        return gate

    def caller(credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]) -> str:
        tokens = (settings or get_settings()).tokens
        for name, token in tokens.items():
            if secrets.compare_digest(credentials.credentials, token.get_secret_value()):
                return name
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, 'Invalid token', headers={'WWW-Authenticate': 'Bearer'})

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.post('/v1/events', status_code=status.HTTP_202_ACCEPTED)
    def events(notice: EventsNotice, _caller: Annotated[str, Depends(caller)]):
        """Odoo notifies new bindery.event ids; the worker claims and processes them."""
        if notice.event_ids:
            get_dispatcher().outbound(notice.event_ids)
        return {'queued': len(notice.event_ids)}

    @app.post('/v1/backends/{code}/changes', status_code=status.HTTP_202_ACCEPTED)
    def changes(code: str, changes: list[InboundChange], _caller: Annotated[str, Depends(caller)]):
        """Generic inbound entry: anything that can tell which remote records changed."""
        for change in changes:
            get_dispatcher().inbound(code, change)
        return {'queued': len(changes)}

    @app.post('/v1/backends/{code}/webhook', status_code=status.HTTP_202_ACCEPTED)
    async def webhook(code: str, request: Request):
        """Native webhook of the remote system; the connector authenticates and parses it."""
        body = await request.body()
        try:
            parsed = get_gate().parse_webhook(code, dict(request.headers), body)
        except ValueError as error:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(error)) from error
        except GateError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
        for change in parsed:
            get_dispatcher().inbound(code, change)
        return {'queued': len(parsed)}

    return app


app = create_app()
