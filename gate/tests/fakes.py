import itertools
from contextlib import contextmanager

from bindery_gate.config import OdooSettings, Settings
from bindery_gate.schemas import BackendConfig, Binding, Event


def make_settings(**overrides) -> Settings:
    values = dict(
        odoo=OdooSettings(url='http://odoo', database='db', login='bot', api_key='key'),
        tokens={'odoo': 'secret'},
        config_ttl=0,
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


class FakeOdoo:
    """In-memory stand-in for RpcOdooGateway."""

    def __init__(self, config: BackendConfig):
        self.config = config
        self.records: dict[str, dict[int, dict]] = {}
        self.bindings: list[Binding] = []
        self.events: dict[int, dict] = {}
        self.down = False  # simulate an unreachable Odoo
        self.writes: list[tuple] = []
        self._ids = itertools.count(100)

    # helpers for tests
    def add_record(self, model, values) -> int:
        res_id = next(self._ids)
        self.records.setdefault(model, {})[res_id] = dict(values)
        return res_id

    def add_event(self, model_map_id, action, res_model, res_id, remote_model, remote_id=None, attempts=0,
                  direction='outbound') -> int:
        event_id = next(self._ids)
        self.events[event_id] = dict(
            id=event_id, backend_code=self.config.code, direction=direction, model_map_id=model_map_id,
            action=action, res_model=res_model, res_id=res_id, remote_model=remote_model, remote_id=remote_id,
            attempts=attempts, state='pending',
        )
        return event_id

    def inbound_events(self, remote_id=None):
        return [e for e in self.events.values()
                if e['direction'] == 'inbound' and (remote_id is None or e['remote_id'] == remote_id)]

    def _check_up(self):
        if self.down:
            from bindery_gate.errors import RetryLater
            raise RetryLater('Odoo unreachable')

    # OdooGateway
    def backend_config(self, code):
        self._check_up()
        if code != self.config.code:
            from bindery_gate.errors import UnknownBackend
            raise UnknownBackend(code)
        return self.config

    def claim_events(self, event_ids):
        claimed = []
        for event_id in sorted(event_ids):
            event = self.events[event_id]
            if event['state'] == 'pending':
                event['state'] = 'processing'
                event['attempts'] += 1
                claimed.append(Event(**{k: v for k, v in event.items() if k != 'state'}))
        return claimed

    def finish_event(self, event_id, state, message=None, payload=None, record=None):
        self.events[event_id].update(state=state, message=message, payload=payload)
        self.events[event_id].update({k: v for k, v in (record or {}).items() if v})

    def retry_event(self, event_id, message):
        self.events[event_id].update(state='pending', message=message)

    def enqueue_inbound(self, backend, changes, inbox_ref=None):
        self._check_up()
        if backend != self.config.code:
            from bindery_gate.errors import UnknownBackend
            raise UnknownBackend(backend)
        ids = []
        for change in changes:
            pending = next((e for e in self.inbound_events(change['remote_id'])
                            if e['state'] == 'pending' and e['action'] == change['action']
                            and e['remote_model'] == change['remote_model']), None)
            if pending is None:
                event_id = self.add_event(None, change['action'], None, None, change['remote_model'],
                                          change['remote_id'], direction='inbound')
                self.events[event_id]['inbox_ref'] = inbox_ref
                pending = self.events[event_id]
            ids.append(pending['id'])
        return ids

    def read(self, model, res_id, fields):
        record = self.records.get(model, {}).get(res_id)
        if record is None:
            return None
        return {'id': res_id, **{f: record.get(f, False) for f in fields}}

    def search_ids(self, model, domain, limit=0):
        ids = [
            res_id for res_id, record in self.records.get(model, {}).items()
            if all(record.get(field) == value for field, _op, value in domain)
        ]
        return ids[:limit] if limit else ids

    def create(self, model, values, skip_backend):
        self.writes.append(('create', model, values, skip_backend))
        return self.add_record(model, values)

    def write(self, model, res_id, values, skip_backend):
        self.writes.append(('write', model, res_id, values, skip_backend))
        self.records[model][res_id].update(values)

    def find_binding(self, backend, **criteria):
        return next(
            (b.model_copy() for b in self.bindings if all(getattr(b, k) == v for k, v in criteria.items())),
            None,
        )

    def save_binding(self, backend, binding):
        if binding.id:
            self.bindings = [binding if b.id == binding.id else b for b in self.bindings]
        else:
            binding.id = next(self._ids)
            self.bindings.append(binding.model_copy())
        return binding


class _MemoryRow:
    def __init__(self, data):
        self._data = data
        self.id = data['id']
        self.backend_code = data['backend_code']
        self.headers = data['headers']
        self.body = data['body']
        self.changes = data['changes']

    def save_changes(self, changes):
        self.changes = changes
        self._data.update(changes=changes, state='parsed')

    def deliver(self, event_ids):
        self._data.update(state='delivered', odoo_event_ids=event_ids, last_error=None)
        self._data['attempts'] += 1

    def reject(self, error):
        self._data.update(state='rejected', last_error=error)
        self._data['attempts'] += 1

    def fail(self, error):
        self._data.update(last_error=error)
        self._data['attempts'] += 1


class MemoryInbox:
    """In-memory stand-in for the PostgreSQL inbox."""

    def __init__(self):
        self.rows: dict[int, dict] = {}
        self._ids = itertools.count(1)

    def add(self, backend_code, source, headers, body, changes=None):
        inbox_id = next(self._ids)
        self.rows[inbox_id] = dict(
            id=inbox_id, backend_code=backend_code, source=source, headers=headers, body=body,
            changes=changes, state='parsed' if changes is not None else 'received',
            attempts=0, last_error=None, odoo_event_ids=None,
        )
        return inbox_id

    def save_changes(self, inbox_id, changes):
        self.rows[inbox_id].update(changes=changes, state='parsed')

    def reject(self, inbox_id, error):
        self.rows[inbox_id].update(state='rejected', last_error=error)

    @contextmanager
    def claim(self, inbox_id):
        data = self.rows.get(inbox_id)
        yield _MemoryRow(data) if data and data['state'] in ('received', 'parsed') else None

    def due(self, min_age_seconds, limit):
        return [i for i, r in self.rows.items() if r['state'] in ('received', 'parsed')][:limit]

    def purge(self, retention_days):
        return 0
