from fastapi.testclient import TestClient

from fakes import make_settings
from bindery_gate.api import create_app


class RecordingDispatcher:
    def __init__(self):
        self.outbound_calls, self.inbound_calls = [], []

    def outbound(self, event_ids):
        self.outbound_calls.append(event_ids)

    def inbound(self, code, change):
        self.inbound_calls.append((code, change))


def client(gate=None):
    dispatcher = RecordingDispatcher()
    return TestClient(create_app(make_settings(), dispatcher, gate)), dispatcher


def test_rejects_bad_token():
    http, _ = client()
    assert http.post('/v1/events', json={'event_ids': [1]}, headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_events_are_dispatched():
    http, dispatcher = client()
    response = http.post('/v1/events', json={'event_ids': [1, 2]}, headers={'Authorization': 'Bearer secret'})
    assert response.status_code == 202
    assert dispatcher.outbound_calls == [[1, 2]]


def test_webhook_goes_through_the_connector(gate):
    http, dispatcher = client(gate)
    response = http.post('/v1/backends/crm/webhook', json=[{'remote_model': 'Contacts', 'remote_id': '9'}])
    assert response.status_code == 202
    assert dispatcher.inbound_calls[0][1].remote_id == '9'
