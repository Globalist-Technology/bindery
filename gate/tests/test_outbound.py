def contact(odoo, **values):
    base = {'name': 'Mario', 'email': 'mario@example.com', 'type': 'contact', 'parent_id': False, 'country_id': False}
    return odoo.add_record('res.partner', dict(base, **values))


def test_create_then_update(gate, odoo, connector):
    partner = contact(odoo)
    event = odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')
    assert gate.handle_events([event])[event].state == 'done'
    binding = odoo.find_binding('crm', res_model='res.partner', res_id=partner, remote_model='Contacts')
    assert connector.get('Contacts', binding.remote_id)['Name'] == 'Mario'

    odoo.records['res.partner'][partner]['name'] = 'Mario Rossi'
    event = odoo.add_event(1, 'write', 'res.partner', partner, 'Contacts')
    gate.handle_events([event])
    assert connector.calls[-1][0] == 'update'
    assert connector.get('Contacts', binding.remote_id)['Name'] == 'Mario Rossi'


def test_unchanged_record_is_skipped(gate, odoo, connector):
    partner = contact(odoo)
    gate.handle_events([odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')])
    event = odoo.add_event(1, 'write', 'res.partner', partner, 'Contacts')
    assert gate.handle_events([event])[event].state == 'skipped'
    assert len(connector.calls) == 1


def test_pairs_by_matching_key_instead_of_duplicating(gate, odoo, connector):
    existing = connector.create('Contacts', {'Email': 'mario@example.com', 'Name': 'old'})
    partner = contact(odoo)
    event = odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')
    outcome = gate.handle_events([event])[event]
    assert 'Paired' in outcome.message
    assert len(connector.records['Contacts']) == 1
    assert odoo.find_binding('crm', res_model='res.partner', res_id=partner).remote_id == existing


def test_missing_parent_goes_back_to_pending_then_succeeds(gate, odoo, connector):
    company = odoo.add_record('res.partner', {'name': 'ACME'})
    partner = contact(odoo, parent_id=[company, 'ACME'])
    event = odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')
    assert gate.handle_events([event])[event].state == 'pending'
    assert odoo.events[event]['state'] == 'pending'

    gate.handle_events([odoo.add_event(2, 'create', 'res.partner', company, 'Accounts')])
    assert gate.handle_events([event])[event].state == 'done'
    remote = connector.get('Contacts', odoo.find_binding('crm', res_id=partner, remote_model='Contacts').remote_id)
    assert remote['Account_Name'] == {'id': 'Accounts-1'}


def test_gives_up_after_max_attempts(gate, odoo):
    company = odoo.add_record('res.partner', {'name': 'ACME'})
    partner = contact(odoo, parent_id=[company, 'ACME'])
    event = odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts', attempts=9)
    assert gate.handle_events([event])[event].state == 'failed'


def test_mapping_error_fails_the_event(gate, odoo):
    partner = contact(odoo, type='delivery')
    event = odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')
    outcome = gate.handle_events([event])[event]
    assert outcome.state == 'failed'
    assert 'MappingError' in outcome.message


def test_unlink(gate, odoo, connector):
    remote_id = connector.create('Contacts', {'Name': 'x'})
    event = odoo.add_event(1, 'unlink', 'res.partner', 999, 'Contacts', remote_id=remote_id)
    gate.handle_events([event])
    assert connector.get('Contacts', remote_id) is None


def test_event_claimed_once(gate, odoo, connector):
    event = odoo.add_event(1, 'create', 'res.partner', contact(odoo), 'Contacts')
    gate.handle_events([event])
    assert gate.handle_events([event]) == {}
    assert len(connector.calls) == 1
