from bindery_gate.schemas import InboundChange


def test_new_remote_record_is_created_in_odoo(gate, odoo, connector):
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'Email': 'anna@example.com', 'AddressType': 'Contact'})
    outcome = gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id=remote_id))
    assert outcome.state == 'done'
    kind, model, values, skip = odoo.writes[-1]
    assert (kind, model, skip) == ('create', 'res.partner', 'crm')
    assert values['name'] == 'Anna'
    assert odoo.find_binding('crm', remote_id=remote_id).res_model == 'res.partner'
    assert odoo.inbound_log[-1]['state'] == 'done'


def test_echo_of_an_odoo_change_is_ignored(gate, odoo, connector):
    partner = odoo.add_record('res.partner', {
        'name': 'Mario', 'email': 'm@example.com', 'type': 'contact', 'parent_id': False, 'country_id': False,
    })
    gate.handle_events([odoo.add_event(1, 'create', 'res.partner', partner, 'Contacts')])
    remote_id = odoo.find_binding('crm', res_id=partner, remote_model='Contacts').remote_id

    # the remote system notifies the record we just wrote
    outcome = gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id=remote_id))
    assert outcome.state == 'skipped'
    assert odoo.writes == []


def test_remote_change_is_written_with_skip_context(gate, odoo, connector):
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'AddressType': 'Contact'})
    gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id=remote_id))
    connector.update('Contacts', remote_id, {'Name': 'Anna Bianchi'})
    gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id=remote_id))
    kind, model, res_id, values, skip = odoo.writes[-1]
    assert (kind, values['name'], skip) == ('write', 'Anna Bianchi', 'crm')


def test_pairs_with_existing_odoo_record_by_key(gate, odoo, connector):
    partner = odoo.add_record('res.partner', {'name': 'old', 'email': 'anna@example.com'})
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'Email': 'anna@example.com', 'AddressType': 'Contact'})
    outcome = gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id=remote_id))
    assert 'Paired' in outcome.message
    assert odoo.records['res.partner'][partner]['name'] == 'Anna'


def test_remote_deletion_is_only_logged(gate, odoo):
    outcome = gate.handle_change('crm', InboundChange(remote_model='Contacts', remote_id='X', action='unlink'))
    assert outcome.state == 'skipped'
    assert odoo.writes == []
