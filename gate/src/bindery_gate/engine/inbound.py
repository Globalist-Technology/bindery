"""Remote -> Odoo: one change notified by the remote system."""
from ..connectors import Connector
from ..odoo import OdooGateway
from ..schemas import BackendConfig, Binding, InboundChange, ModelMap
from .mapping import payload_hash, project, to_odoo
from .outbound import Outcome
from .resolver import OdooResolver


def process_change(change: InboundChange, config: BackendConfig, odoo: OdooGateway, connector: Connector) -> Outcome:
    model_maps = config.inbound_maps(change.remote_model)
    if not model_maps:
        return Outcome('skipped', f'{change.remote_model} has no inbound model map.')
    model_map = model_maps[0]
    outcome, res_id = _apply(change, model_map, config, odoo, connector)
    odoo.log_inbound(config.code, {
        'model_map_id': model_map.id,
        'action': change.action,
        'res_model': model_map.model,
        'res_id': res_id or False,
        'remote_model': change.remote_model,
        'remote_id': change.remote_id,
        'state': outcome.state,
        'message': outcome.message or False,
        'payload': _json(outcome.payload),
    })
    return outcome


def _apply(change, model_map: ModelMap, config, odoo, connector) -> tuple[Outcome, int | None]:
    binding = odoo.find_binding(
        config.code, res_model=model_map.model, remote_model=change.remote_model, remote_id=change.remote_id,
    )
    if change.action == 'unlink':
        # Deleting Odoo records from outside is a decision to take per project: for now only logged.
        return Outcome('skipped', 'Remote deletion is not applied to Odoo.'), binding.res_id if binding else None

    remote = connector.get(change.remote_model, change.remote_id)
    if remote is None:
        return Outcome('skipped', 'The remote record no longer exists.'), None

    fields = model_map.inbound_fields()
    digest = payload_hash(project(remote, fields))
    if binding and binding.remote_hash == digest:
        return Outcome('skipped', 'No change since the last sync (or echo of an Odoo change).'), binding.res_id

    values = to_odoo(remote, fields, OdooResolver(odoo, config))
    message = None
    if binding:
        odoo.write(model_map.model, binding.res_id, values, skip_backend=config.code)
    else:
        res_id = _match_by_key(model_map, values, odoo)
        if res_id:
            odoo.write(model_map.model, res_id, values, skip_backend=config.code)
            message = f'Paired with existing Odoo record {res_id} by matching key.'
        else:
            res_id = odoo.create(model_map.model, values, skip_backend=config.code)
        binding = Binding(
            res_model=model_map.model, res_id=res_id,
            remote_model=change.remote_model, remote_id=change.remote_id,
        )
    binding.remote_hash = digest
    odoo.save_binding(config.code, binding)
    return Outcome('done', message, values), binding.res_id


def _match_by_key(model_map: ModelMap, values: dict, odoo: OdooGateway) -> int | None:
    keys = [fm.field for fm in model_map.key_fields()]
    if not keys or any(values.get(key) in (None, False, '') for key in keys):
        return None
    ids = odoo.search_ids(model_map.model, [(key, '=', values[key]) for key in keys], limit=2)
    return ids[0] if len(ids) == 1 else None


def _json(payload):
    import json
    return json.dumps(payload, default=str, indent=1) if payload is not None else False
