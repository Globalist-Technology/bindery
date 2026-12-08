import itertools
import json
from typing import Any

from ..schemas import InboundChange
from .base import Connector
from .registry import register_connector


@register_connector('memory')
class MemoryConnector(Connector):
    """Remote system held in memory: for tests and dry runs."""

    def __init__(self, backend_code: str, settings: dict[str, str]):
        super().__init__(backend_code, settings)
        self.records: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple] = []
        self._ids = itertools.count(1)

    def get(self, model, remote_id):
        record = self.records.get(model, {}).get(remote_id)
        return dict(record, id=remote_id) if record is not None else None

    def create(self, model, values):
        remote_id = f'{model}-{next(self._ids)}'
        self.records.setdefault(model, {})[remote_id] = dict(values)
        self.calls.append(('create', model, remote_id, values))
        return remote_id

    def update(self, model, remote_id, values):
        self.records.setdefault(model, {}).setdefault(remote_id, {}).update(values)
        self.calls.append(('update', model, remote_id, values))

    def delete(self, model, remote_id):
        self.records.get(model, {}).pop(remote_id, None)
        self.calls.append(('delete', model, remote_id))

    def search(self, model, criteria):
        return [
            remote_id for remote_id, record in self.records.get(model, {}).items()
            if all(record.get(key) == value for key, value in criteria.items())
        ]

    def parse_webhook(self, headers, body):
        return [InboundChange(**change) for change in json.loads(body)]
