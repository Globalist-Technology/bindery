"""Odoo -> remote: one claimed bindery.event."""
from dataclasses import dataclass
from typing import Any

from ..connectors import Connector
from ..odoo import OdooGateway
from ..schemas import BackendConfig, Binding, Event, ModelMap
from .mapping import payload_hash, project, to_remote
from .resolver import OdooResolver


@dataclass
class Outcome:
    state: str
    message: str | None = None
    payload: Any = None


def process_event(event: Event, config: BackendConfig, odoo: OdooGateway, connector: Connector) -> Outcome:
    model_map = config.model_map(event.model_map_id) if event.model_map_id else None
    if model_map is None:
        return Outcome('skipped', 'The model map was removed or archived.')

    if event.action == 'unlink':
        if not event.remote_id:
            return Outcome('skipped', 'No remote record is known for the deleted Odoo record.')
        connector.delete(event.remote_model, event.remote_id)
        return Outcome('done', payload={'deleted': event.remote_id})

    record = odoo.read(event.res_model, event.res_id, [f.field for f in model_map.outbound_fields()])
    if record is None:
        return Outcome('skipped', 'The Odoo record no longer exists.')

    values = to_remote(record, model_map.outbound_fields(), OdooResolver(odoo, config))
    digest = payload_hash(values)
    binding = odoo.find_binding(
        config.code, res_model=event.res_model, res_id=event.res_id, remote_model=model_map.remote_model,
    )
    if binding and binding.odoo_hash == digest:
        return Outcome('skipped', 'No change since the last sync.', values)

    if binding:
        connector.update(model_map.remote_model, binding.remote_id, values)
        message = None
    else:
        remote_id = _match_by_key(model_map, values, connector)
        if remote_id:
            connector.update(model_map.remote_model, remote_id, values)
            message = f'Paired with existing remote record {remote_id} by matching key.'
        else:
            remote_id = connector.create(model_map.remote_model, values)
            message = None
        binding = Binding(
            res_model=event.res_model, res_id=event.res_id,
            remote_model=model_map.remote_model, remote_id=remote_id,
        )
    binding.odoo_hash = digest
    # What the remote record now holds for the inbound fields: its webhook echo will be recognised.
    binding.remote_hash = payload_hash(project(values, model_map.inbound_fields()))
    odoo.save_binding(config.code, binding)
    return Outcome('done', message, values)


def _match_by_key(model_map: ModelMap, values: dict, connector: Connector) -> str | None:
    keys = model_map.key_fields()
    if not keys:
        return None
    criteria = project(values, keys)
    if any(value in (None, '', []) for value in criteria.values()):
        return None
    matches = connector.search(model_map.remote_model, criteria)
    return matches[0] if len(matches) == 1 else None
