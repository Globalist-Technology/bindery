import pytest

from bindery_gate.engine.mapping import get_path, payload_hash, set_path, to_odoo, to_remote
from bindery_gate.engine.resolver import OdooResolver
from bindery_gate.errors import MappingError, MissingDependency
from bindery_gate.schemas import Binding


def contact_fields(config):
    return config.model_map(1).field_maps


def test_paths():
    data = {}
    set_path(data, 'Address.Country', 'IT')
    assert data == {'Address': {'Country': 'IT'}}
    assert get_path(data, 'Address.Country') == 'IT'
    assert get_path(data, 'Address.City', None) is None


def test_to_remote_all_converters(config, odoo):
    odoo.bindings.append(Binding(id=1, res_model='res.partner', res_id=7, remote_model='Accounts', remote_id='A1'))
    record = {
        'name': 'Mario', 'email': False, 'type': 'invoice',
        'parent_id': [7, 'ACME'], 'country_id': [odoo.italy, 'Italy'],
    }
    values = to_remote(record, contact_fields(config), OdooResolver(odoo, config))
    assert values == {
        'Name': 'Mario', 'Email': None, 'AddressType': 'Invoice Address',
        'Account_Name': {'id': 'A1'}, 'Address': {'Country': 'IT'},
    }


def test_to_remote_missing_parent(config, odoo):
    record = {'name': 'x', 'type': 'contact', 'parent_id': [7, 'ACME'], 'country_id': False}
    with pytest.raises(MissingDependency):
        to_remote(record, contact_fields(config), OdooResolver(odoo, config))


def test_to_remote_unknown_selection(config, odoo):
    record = {'name': 'x', 'type': 'delivery', 'parent_id': False, 'country_id': False}
    with pytest.raises(MappingError):
        to_remote(record, contact_fields(config), OdooResolver(odoo, config))


def test_to_odoo_reverses_and_skips_missing_paths(config, odoo):
    odoo.bindings.append(Binding(id=1, res_model='res.partner', res_id=7, remote_model='Accounts', remote_id='A1'))
    remote = {
        'Name': 'Mario', 'Email': None, 'AddressType': 'Contact',
        'Account_Name': {'id': 'A1', 'name': 'ACME'}, 'Address': {'Country': 'IT'},
    }
    values = to_odoo(remote, contact_fields(config), OdooResolver(odoo, config))
    assert values == {'name': 'Mario', 'email': False, 'type': 'contact', 'parent_id': 7, 'country_id': odoo.italy}
    assert to_odoo({'Name': 'only name'}, contact_fields(config), OdooResolver(odoo, config)) == {'name': 'only name'}


def test_hash_is_order_independent():
    assert payload_hash({'a': 1, 'b': 2}) == payload_hash({'b': 2, 'a': 1})
