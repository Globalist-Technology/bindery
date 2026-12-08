"""Access to Odoo. The engine talks to the `OdooGateway` protocol, so tests can fake it."""
import itertools
import json
from typing import Any, Protocol

import httpx

from .config import OdooSettings
from .errors import GateError, RetryLater, UnknownBackend
from .schemas import BackendConfig, Binding, Event

BINDING_FIELDS = ['res_model', 'res_id', 'remote_model', 'remote_id', 'odoo_hash', 'remote_hash']


class OdooGateway(Protocol):
    def backend_config(self, code: str) -> BackendConfig: ...
    def claim_events(self, event_ids: list[int]) -> list[Event]: ...
    def finish_event(
        self, event_id: int, state: str, message: str | None = None, payload: Any = None, record: dict | None = None,
    ) -> None: ...
    def retry_event(self, event_id: int, message: str) -> None: ...
    def enqueue_inbound(self, backend: str, changes: list[dict], inbox_ref: int | None = None) -> list[int]: ...
    def read(self, model: str, res_id: int, fields: list[str]) -> dict | None: ...
    def search_ids(self, model: str, domain: list, limit: int = 0) -> list[int]: ...
    def create(self, model: str, values: dict, skip_backend: str) -> int: ...
    def write(self, model: str, res_id: int, values: dict, skip_backend: str) -> None: ...
    def find_binding(self, backend: str, **criteria) -> Binding | None: ...
    def save_binding(self, backend: str, binding: Binding) -> Binding: ...


class OdooRpcError(GateError):
    def __init__(self, error: dict):
        data = error.get('data') or {}
        super().__init__(data.get('message') or error.get('message') or json.dumps(error))
        self.name = data.get('name', '')


class OdooRpc:
    """JSON-RPC client on /jsonrpc, authenticated with login + API key."""

    def __init__(self, settings: OdooSettings, client: httpx.Client | None = None):
        self.settings = settings
        self.client = client or httpx.Client(base_url=settings.url, timeout=settings.timeout)
        self._ids = itertools.count(1)
        self._uid: int | None = None

    def _call(self, service: str, method: str, *args):
        body = {
            'jsonrpc': '2.0',
            'method': 'call',
            'id': next(self._ids),
            'params': {'service': service, 'method': method, 'args': list(args)},
        }
        try:
            response = self.client.post('/jsonrpc', json=body)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise RetryLater(f'Odoo unreachable: {error}') from error
        reply = response.json()
        if 'error' in reply:
            raise OdooRpcError(reply['error'])
        return reply['result']

    @property
    def uid(self) -> int:
        if self._uid is None:
            s = self.settings
            uid = self._call('common', 'login', s.database, s.login, s.api_key.get_secret_value())
            if not uid:
                raise GateError(f'Odoo refused the login of {s.login} on {s.database}')
            self._uid = uid
        return self._uid

    def execute(self, model: str, method: str, *args, **kwargs):
        s = self.settings
        return self._call(
            'object', 'execute_kw', s.database, self.uid, s.api_key.get_secret_value(),
            model, method, list(args), kwargs,
        )


class RpcOdooGateway:
    def __init__(self, rpc: OdooRpc):
        self.rpc = rpc
        self._backend_ids: dict[str, int] = {}

    def _backend_id(self, code: str) -> int:
        if code not in self._backend_ids:
            ids = self.rpc.execute('bindery.backend', 'search', [('code', '=', code)], limit=1)
            if not ids:
                raise UnknownBackend(f'No active backend with code {code} in Odoo')
            self._backend_ids[code] = ids[0]
        return self._backend_ids[code]

    def backend_config(self, code: str) -> BackendConfig:
        return BackendConfig(**self.rpc.execute('bindery.backend', 'gate_config', [self._backend_id(code)]))

    def claim_events(self, event_ids: list[int]) -> list[Event]:
        return [Event(**row) for row in self.rpc.execute('bindery.event', 'gate_claim', event_ids)]

    def finish_event(self, event_id, state, message=None, payload=None, record=None):
        self.rpc.execute('bindery.event', 'gate_finish', [event_id], state, message, payload, record)

    def retry_event(self, event_id, message):
        self.rpc.execute('bindery.event', 'gate_retry', [event_id], message)

    def enqueue_inbound(self, backend, changes, inbox_ref=None):
        self._backend_id(backend)  # UnknownBackend before anything is written
        return self.rpc.execute('bindery.event', 'gate_enqueue_inbound', backend, changes, inbox_ref)

    def read(self, model, res_id, fields):
        rows = self.rpc.execute(model, 'read', [res_id], fields, context={'active_test': False})
        return rows[0] if rows else None

    def search_ids(self, model, domain, limit=0):
        return self.rpc.execute(model, 'search', domain, limit=limit)

    def create(self, model, values, skip_backend):
        return self.rpc.execute(model, 'create', values, context={'bindery_skip': skip_backend})

    def write(self, model, res_id, values, skip_backend):
        self.rpc.execute(model, 'write', [res_id], values, context={'bindery_skip': skip_backend})

    def find_binding(self, backend, **criteria):
        domain = [('backend_id', '=', self._backend_id(backend))]
        domain += [(key, '=', value) for key, value in criteria.items()]
        rows = self.rpc.execute('bindery.binding', 'search_read', domain, ['id'] + BINDING_FIELDS, limit=1)
        return Binding(**_none_for_false(rows[0])) if rows else None

    def save_binding(self, backend, binding):
        values = binding.model_dump(exclude={'id'})
        values['sync_date'] = _now()
        if binding.id:
            self.rpc.execute('bindery.binding', 'write', [binding.id], values)
            return binding
        values['backend_id'] = self._backend_id(backend)
        binding.id = self.rpc.execute('bindery.binding', 'create', values)
        return binding


def _none_for_false(row: dict) -> dict:
    """Odoo returns False for empty non-boolean fields."""
    return {key: (None if value is False else value) for key, value in row.items()}


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
