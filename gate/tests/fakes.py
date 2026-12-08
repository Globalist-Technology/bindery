import itertools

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
        self.inbound_log: list[dict] = []
        self.writes: list[tuple] = []
        self._ids = itertools.count(100)

    # helpers for tests
    def add_record(self, model, values) -> int:
        res_id = next(self._ids)
        self.records.setdefault(model, {})[res_id] = dict(values)
        return res_id

    def add_event(self, model_map_id, action, res_model, res_id, remote_model, remote_id=None, attempts=0) -> int:
        event_id = next(self._ids)
        self.events[event_id] = dict(
            id=event_id, backend_code=self.config.code, model_map_id=model_map_id, action=action,
            res_model=res_model, res_id=res_id, remote_model=remote_model, remote_id=remote_id,
            attempts=attempts, state='pending',
        )
        return event_id

    # OdooGateway
    def backend_config(self, code):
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

    def finish_event(self, event_id, state, message=None, payload=None):
        self.events[event_id].update(state=state, message=message, payload=payload)

    def retry_event(self, event_id, message):
        self.events[event_id].update(state='pending', message=message)

    def log_inbound(self, backend, values):
        self.inbound_log.append(values)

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
