from fastapi.testclient import TestClient

from bindery_gate.api import create_app


def client(gate):
    return TestClient(create_app(gate.settings, gate))


def test_rejects_bad_token(gate):
    response = client(gate).post('/v1/events', json={'event_ids': [1]}, headers={'Authorization': 'Bearer nope'})
    assert response.status_code == 401


def test_events_are_dispatched(gate):
    calls = []
    gate.dispatch_events = calls.append
    response = client(gate).post('/v1/events', json={'event_ids': [1, 2]}, headers={'Authorization': 'Bearer secret'})
    assert response.status_code == 202
    assert calls == [[1, 2]]


def test_webhook_is_stored_and_delivered(gate, inbox, odoo):
    response = client(gate).post('/v1/backends/crm/webhook', json=[{'remote_model': 'Contacts', 'remote_id': '9'}])
    assert response.status_code == 202
    assert inbox.rows[response.json()['inbox_id']]['state'] == 'delivered'
    assert odoo.inbound_events('9')


def test_bad_webhook_gets_401_once_configuration_is_known(gate):
    gate.config('crm')
    assert client(gate).post('/v1/backends/crm/webhook', content=b'garbage').status_code == 401


def test_oversized_webhook(gate):
    gate.settings.inbox_max_bytes = 10
    response = client(gate).post('/v1/backends/crm/webhook', content=b'x' * 11)
    assert response.status_code == 413


def test_changes_endpoint(gate, odoo):
    response = client(gate).post(
        '/v1/backends/crm/changes', json=[{'remote_model': 'Contacts', 'remote_id': '5'}],
        headers={'Authorization': 'Bearer secret'},
    )
    assert response.status_code == 202
    assert odoo.inbound_events('5')
