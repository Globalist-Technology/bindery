import json

import pytest

from bindery_gate.errors import WebhookRejected
from bindery_gate.schemas import InboundChange

# The gate fixture runs everything inline: inbox -> Odoo inbound event -> processing.


def receive(gate, remote_id, action='write'):
    return gate.receive_changes('crm', [InboundChange(remote_model='Contacts', remote_id=remote_id, action=action)])


def webhook(*changes):
    return json.dumps([{'remote_model': 'Contacts', 'remote_id': rid} for rid in changes]).encode()


def test_new_remote_record_is_created_in_odoo(gate, odoo, connector, inbox):
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'Email': 'anna@example.com', 'AddressType': 'Contact'})
    received = receive(gate, remote_id)
    kind, model, values, skip = odoo.writes[-1]
    assert (kind, model, skip) == ('create', 'res.partner', 'crm')
    assert values['name'] == 'Anna'
    assert odoo.find_binding('crm', remote_id=remote_id).res_model == 'res.partner'
    [event] = odoo.inbound_events(remote_id)
    assert (event['state'], event['res_model'], event['inbox_ref']) == ('done', 'res.partner', received.inbox_id)
    assert event['res_id'] == odoo.find_binding('crm', remote_id=remote_id).res_id
    assert inbox.rows[received.inbox_id]['state'] == 'delivered'


def test_echo_of_an_odoo_change_is_ignored(gate, odoo, connector):
    partner = odoo.add_record('res.partner', {
        'name': 'Mario', 'email': 'm@example.com', 'type': 'contact', 'parent_id': False, 'country_id': False,
    })
    gate.handle_events([odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')])
    remote_id = odoo.find_binding('crm', res_id=partner, remote_model='Contacts').remote_id

    receive(gate, remote_id)  # the remote system notifies the record we just wrote
    assert odoo.inbound_events(remote_id)[0]['state'] == 'skipped'
    assert odoo.writes == []


def test_remote_change_is_written_with_skip_context(gate, odoo, connector):
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'AddressType': 'Contact'})
    receive(gate, remote_id)
    connector.update('Contacts', remote_id, {'Name': 'Anna Bianchi'})
    receive(gate, remote_id)
    kind, model, res_id, values, skip = odoo.writes[-1]
    assert (kind, values['name'], skip) == ('write', 'Anna Bianchi', 'crm')


def test_pairs_with_existing_odoo_record_by_key(gate, odoo, connector):
    partner = odoo.add_record('res.partner', {'name': 'old', 'email': 'anna@example.com'})
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'Email': 'anna@example.com', 'AddressType': 'Contact'})
    receive(gate, remote_id)
    assert 'Paired' in odoo.inbound_events(remote_id)[0]['message']
    assert odoo.records['res.partner'][partner]['name'] == 'Anna'


def test_remote_deletion_is_only_logged(gate, odoo):
    receive(gate, 'X', action='unlink')
    assert odoo.inbound_events('X')[0]['state'] == 'skipped'
    assert odoo.writes == []


# --- inbox behaviour

def test_webhook_kept_while_odoo_is_down_then_delivered_by_sweep(gate, odoo, connector, inbox):
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'AddressType': 'Contact'})
    odoo.down = True
    received = gate.receive_webhook('crm', {'Content-Type': 'application/json'}, webhook(remote_id))
    assert received.state == 'received'  # no configuration yet: authenticated later
    row = inbox.rows[received.inbox_id]
    assert (row['state'], row['attempts']) == ('received', 1)
    assert 'unreachable' in row['last_error']
    assert odoo.inbound_events() == []

    odoo.down = False
    assert gate.sweep_inbox() == {'due': 1, 'delivered': 1, 'purged': 0}
    assert row['state'] == 'delivered'
    assert odoo.inbound_events(remote_id)[0]['state'] == 'done'


def test_webhook_parsed_at_once_when_configuration_is_known(gate, odoo, connector, inbox):
    gate.config('crm')
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'AddressType': 'Contact'})
    received = gate.receive_webhook('crm', {}, webhook(remote_id))
    assert (received.state, received.changes) == ('parsed', 1)
    assert inbox.rows[received.inbox_id]['state'] == 'delivered'


def test_bad_webhook_rejected_at_once_when_configuration_is_known(gate, inbox):
    gate.config('crm')
    with pytest.raises(WebhookRejected):
        gate.receive_webhook('crm', {}, b'not json')
    [row] = inbox.rows.values()
    assert row['state'] == 'rejected'
    assert row['body'] == b'not json'


def test_bad_webhook_rejected_later_when_configuration_is_unknown(gate, inbox):
    received = gate.receive_webhook('crm', {}, b'not json')
    assert received.state == 'received'
    assert inbox.rows[received.inbox_id]['state'] == 'rejected'


def test_unknown_backend_is_rejected(gate, inbox):
    received = gate.receive_webhook('nope', {}, webhook('1'))
    assert inbox.rows[received.inbox_id]['state'] == 'rejected'
    assert 'UnknownBackend' in inbox.rows[received.inbox_id]['last_error']


def test_duplicate_webhooks_become_one_pending_event(gate, odoo, inbox):
    # deliveries only, processing held back
    gate.dispatch_events = lambda ids: None
    receive(gate, 'R1')
    receive(gate, 'R1')
    assert len(odoo.inbound_events('R1')) == 1
    assert len(inbox.rows) == 2


def test_cookies_are_not_stored(gate, inbox):
    received = gate.receive_webhook('crm', {'Cookie': 'session=x', 'X-Signature': 'abc'}, webhook('1'))
    assert inbox.rows[received.inbox_id]['headers'] == {'x-signature': 'abc'}
