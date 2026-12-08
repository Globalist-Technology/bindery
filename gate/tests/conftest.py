import pytest

from fakes import FakeOdoo, MemoryInbox, make_settings
from bindery_gate.connectors.memory import MemoryConnector
from bindery_gate.schemas import BackendConfig
from bindery_gate.service import Gate

CONFIG = {
    'code': 'crm',
    'connector_type': 'memory',
    'model_maps': [
        {
            'id': 1, 'model': 'res.partner', 'remote_model': 'Contacts', 'direction': 'both',
            'field_maps': [
                {'field': 'name', 'field_type': 'char', 'remote_field': 'Name'},
                {'field': 'email', 'field_type': 'char', 'remote_field': 'Email', 'is_key': True},
                {
                    'field': 'type', 'field_type': 'selection', 'remote_field': 'AddressType',
                    'converter': 'selection_map',
                    'options': {'map': {'contact': 'Contact', 'invoice': 'Invoice Address'}},
                },
                {
                    'field': 'parent_id', 'field_type': 'many2one', 'relation': 'res.partner',
                    'remote_field': 'Account_Name', 'converter': 'binding',
                    'options': {'remote_model': 'Accounts', 'wrap': 'id'},
                },
                {
                    'field': 'country_id', 'field_type': 'many2one', 'relation': 'res.country',
                    'remote_field': 'Address.Country', 'converter': 'lookup', 'options': {'field': 'code'},
                },
            ],
        },
        {
            'id': 2, 'model': 'res.partner', 'remote_model': 'Accounts', 'direction': 'odoo_to_remote',
            'field_maps': [{'field': 'name', 'field_type': 'char', 'remote_field': 'Account_Name'}],
        },
    ],
}


@pytest.fixture
def config():
    return BackendConfig(**CONFIG)


@pytest.fixture
def odoo(config):
    fake = FakeOdoo(config)
    fake.italy = fake.add_record('res.country', {'code': 'IT', 'name': 'Italy'})
    return fake


@pytest.fixture
def connector():
    return MemoryConnector('crm', {})


@pytest.fixture
def inbox():
    return MemoryInbox()


@pytest.fixture
def gate(odoo, connector, inbox):
    return Gate(odoo, make_settings(), connector_factory=lambda *args: connector, inbox=inbox)
