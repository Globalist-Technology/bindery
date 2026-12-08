"""Conversion of values between Odoo and a remote system, driven by the field maps.

Pure functions: everything that needs Odoo or the bindings goes through a `Resolver`.
"""
import hashlib
import json
from typing import Any, Iterable, Protocol

from ..errors import MappingError, MissingDependency
from ..schemas import FieldMap

MISSING = object()
NON_FALSY_TYPES = {'boolean'}


class Resolver(Protocol):
    def remote_id(self, odoo_model: str, odoo_id: int, remote_model: str | None = None) -> str | None: ...
    def odoo_id(self, odoo_model: str, remote_id: str, remote_model: str | None = None) -> int | None: ...
    def lookup(self, odoo_model: str, field: str, value: Any) -> int | None: ...
    def read_field(self, odoo_model: str, odoo_id: int, field: str) -> Any: ...


# --- dotted paths on nested dicts

def get_path(data: dict, path: str, default=MISSING):
    for part in path.split('.'):
        if not isinstance(data, dict) or part not in data:
            return default
        data = data[part]
    return data


def set_path(data: dict, path: str, value) -> None:
    *parents, leaf = path.split('.')
    for part in parents:
        data = data.setdefault(part, {})
    data[leaf] = value


def project(values: dict, field_maps: Iterable[FieldMap]) -> dict:
    """The remote values the field maps look at, flattened by path."""
    return {fm.remote_field: get_path(values, fm.remote_field, None) for fm in field_maps}


def payload_hash(values: Any) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


# --- Odoo -> remote

def to_remote(record: dict, field_maps: Iterable[FieldMap], resolver: Resolver) -> dict:
    values: dict = {}
    for fm in field_maps:
        set_path(values, fm.remote_field, _outbound_value(fm, record.get(fm.field), resolver))
    return values


def _relation_ids(value) -> list[int]:
    if not value:
        return []
    if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[1], str):
        return [value[0]]  # many2one as read() returns it: [id, display_name]
    if isinstance(value, int):
        return [value]
    return list(value)


def _outbound_value(fm: FieldMap, value, resolver: Resolver):
    if fm.converter == 'direct':
        return None if value is False and fm.field_type not in NON_FALSY_TYPES else value
    if fm.converter == 'selection_map':
        if value in (False, None):
            return None
        mapping = fm.options.get('map', {})
        if str(value) not in mapping:
            raise MappingError(f'{fm.field}: no remote value for {value!r} in the value map')
        return mapping[str(value)]

    remote_values = []
    for odoo_id in _relation_ids(value):
        if fm.converter == 'binding':
            remote_id = resolver.remote_id(fm.relation, odoo_id, fm.options.get('remote_model'))
            if remote_id is None:
                raise MissingDependency(fm.relation, odoo_id)
            wrap = fm.options.get('wrap')
            remote_values.append({wrap: remote_id} if wrap else remote_id)
        elif fm.converter == 'lookup':
            remote_values.append(resolver.read_field(fm.relation, odoo_id, _lookup_field(fm)))
    if fm.field_type == 'many2one':
        return remote_values[0] if remote_values else None
    return remote_values


def _lookup_field(fm: FieldMap) -> str:
    try:
        return fm.options['field']
    except KeyError:
        raise MappingError(f'{fm.field}: the lookup converter needs {{"field": ...}} in its options') from None


# --- remote -> Odoo

def to_odoo(remote: dict, field_maps: Iterable[FieldMap], resolver: Resolver) -> dict:
    values = {}
    for fm in field_maps:
        value = get_path(remote, fm.remote_field)
        if value is MISSING:
            continue  # partial payload: leave the Odoo field alone
        values[fm.field] = _inbound_value(fm, value, resolver)
    return values


def _inbound_value(fm: FieldMap, value, resolver: Resolver):
    if fm.converter == 'direct':
        return False if value is None and fm.field_type not in NON_FALSY_TYPES else value
    if fm.converter == 'selection_map':
        if value is None:
            return False
        reverse = {remote: odoo for odoo, remote in fm.options.get('map', {}).items()}
        if value not in reverse:
            raise MappingError(f'{fm.field}: no Odoo value for remote {value!r} in the value map')
        return reverse[value]

    items = value if isinstance(value, list) else ([] if value is None else [value])
    odoo_ids = []
    for item in items:
        if fm.converter == 'binding':
            wrap = fm.options.get('wrap')
            remote_id = item.get(wrap) if wrap and isinstance(item, dict) else item
            if remote_id is None:
                continue
            odoo_id = resolver.odoo_id(fm.relation, str(remote_id), fm.options.get('remote_model'))
            if odoo_id is None:
                raise MissingDependency(fm.relation, remote_id)
        else:
            odoo_id = resolver.lookup(fm.relation, _lookup_field(fm), item)
            if odoo_id is None and fm.options.get('required'):
                raise MappingError(f'{fm.field}: no {fm.relation} with {_lookup_field(fm)} = {item!r}')
        if odoo_id is not None:
            odoo_ids.append(odoo_id)
    if fm.field_type == 'many2one':
        return odoo_ids[0] if odoo_ids else False
    return [(6, 0, odoo_ids)]
