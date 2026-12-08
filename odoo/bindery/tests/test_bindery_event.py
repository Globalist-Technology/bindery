from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestBinderyEvent(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.backend = cls.env['bindery.backend'].create({
            'name': 'Test',
            'code': 'test',
            'connector_type': 'memory',
        })
        partner_model = cls.env['ir.model']._get('res.partner')
        cls.model_map = cls.env['bindery.model.map'].create({
            'backend_id': cls.backend.id,
            'model_id': partner_model.id,
            'remote_model': 'Contacts',
            'domain': "[('is_company', '=', True)]",
            'sync_unlink': True,
            'field_map_ids': [
                (0, 0, {'field_id': cls._field('name').id, 'remote_field': 'Name'}),
                (0, 0, {'field_id': cls._field('email').id, 'remote_field': 'Email'}),
            ],
        })
        cls.Event = cls.env['bindery.event']

    @classmethod
    def _field(cls, name):
        return cls.env['ir.model.fields']._get('res.partner', name)

    def _events(self, partner, **filters):
        domain = [('backend_id', '=', self.backend.id), ('res_model', '=', 'res.partner'), ('res_id', '=', partner.id)]
        domain += [(key, '=', value) for key, value in filters.items()]
        return self.Event.search(domain)

    def _company(self, **vals):
        return self.env['res.partner'].create(dict({'name': 'ACME', 'is_company': True}, **vals))

    def _flush_pending(self, partner):
        self._events(partner).write({'state': 'done'})

    def test_create_emits_one_event(self):
        partner = self._company()
        events = self._events(partner)
        self.assertEqual(events.mapped('action'), ['create'])
        self.assertEqual(events.state, 'pending')
        self.assertEqual(events.remote_model, 'Contacts')

    def test_domain_filters_records(self):
        person = self.env['res.partner'].create({'name': 'Not a company'})
        self.assertFalse(self._events(person))

    def test_write_on_pending_create_adds_nothing(self):
        partner = self._company()
        partner.email = 'info@example.com'
        self.assertEqual(self._events(partner).mapped('action'), ['create'])

    def test_writes_coalesce(self):
        partner = self._company()
        self._flush_pending(partner)
        partner.name = 'ACME 2'
        partner.email = 'info@example.com'
        write_events = self._events(partner, action='write')
        self.assertEqual(len(write_events), 1)
        self.assertEqual(write_events.changed_fields, 'email,name')

    def test_write_on_unmapped_field_is_ignored(self):
        partner = self._company()
        self._flush_pending(partner)
        partner.comment = 'internal note'
        self.assertFalse(self._events(partner, state='pending'))

    def test_trigger_fields_override_field_maps(self):
        self.model_map.trigger_field_ids = self._field('phone')
        partner = self._company()
        self._flush_pending(partner)
        partner.name = 'renamed'
        self.assertFalse(self._events(partner, state='pending'))
        partner.phone = '123'
        self.assertEqual(self._events(partner, state='pending').changed_fields, 'phone')

    def test_skip_context_for_this_backend(self):
        partner = self._company()
        self._flush_pending(partner)
        partner.with_context(bindery_skip='test').name = 'written by the gate'
        self.assertFalse(self._events(partner, state='pending'))
        partner.with_context(bindery_skip='another_backend').name = 'written for another backend'
        self.assertTrue(self._events(partner, state='pending'))

    def test_unlink_bound_record(self):
        partner = self._company()
        self._flush_pending(partner)
        self.env['bindery.binding'].create({
            'backend_id': self.backend.id,
            'res_model': 'res.partner',
            'res_id': partner.id,
            'remote_model': 'Contacts',
            'remote_id': 'R-1',
        })
        partner_id = partner.id
        partner.unlink()
        event = self.Event.search([
            ('backend_id', '=', self.backend.id), ('res_id', '=', partner_id), ('action', '=', 'unlink'),
        ])
        self.assertEqual(event.remote_id, 'R-1')
        self.assertFalse(self.env['bindery.binding'].search([('res_id', '=', partner_id), ('res_model', '=', 'res.partner')]))

    def test_unlink_before_sync_skips_create(self):
        partner = self._company()
        partner_id = partner.id
        partner.unlink()
        events = self.Event.search([
            ('backend_id', '=', self.backend.id), ('res_model', '=', 'res.partner'), ('res_id', '=', partner_id),
        ])
        self.assertEqual(events.mapped('action'), ['create'])
        self.assertEqual(events.state, 'skipped')

    def test_inactive_backend_emits_nothing(self):
        self.backend.active = False
        partner = self._company()
        self.assertFalse(self._events(partner))

    def test_gate_claim_is_exclusive(self):
        partner = self._company()
        event = self._events(partner)
        claimed = event.gate_claim()
        self.assertEqual([row['id'] for row in claimed], event.ids)
        self.assertEqual(event.state, 'processing')
        self.assertEqual(event.attempts, 1)
        self.assertEqual(event.gate_claim(), [])

    def test_gate_config(self):
        config = self.backend.gate_config()  # only this backend's maps
        self.assertEqual(config['code'], 'test')
        field_maps = config['model_maps'][0]['field_maps']
        self.assertEqual([f['field'] for f in field_maps], ['name', 'email'])

    # --- inbound events, created by the gate from its inbox

    def test_enqueue_inbound_merges_duplicates(self):
        self.model_map.direction = 'both'
        change = {'remote_model': 'Contacts', 'remote_id': 'R-9', 'action': 'write'}
        first = self.Event.gate_enqueue_inbound('test', [change], inbox_ref=1)
        second = self.Event.gate_enqueue_inbound('test', [change, dict(change, remote_id='R-10')], inbox_ref=2)
        self.assertEqual(second[0], first[0])
        self.assertNotEqual(second[1], first[0])
        event = self.Event.browse(first[0])
        self.assertEqual(
            (event.direction, event.state, event.model_map_id, event.res_model, event.inbox_ref),
            ('inbound', 'pending', self.model_map, 'res.partner', '1'),
        )

    def test_enqueue_inbound_unknown_backend(self):
        with self.assertRaises(UserError):
            self.Event.gate_enqueue_inbound('nope', [{'remote_model': 'Contacts', 'remote_id': '1'}])

    def test_inbound_claim_waits_for_same_remote_record(self):
        change = {'remote_model': 'Contacts', 'remote_id': 'R-9', 'action': 'write'}
        first = self.Event.browse(self.Event.gate_enqueue_inbound('test', [change]))
        claimed = first.gate_claim()
        self.assertEqual(claimed[0]['direction'], 'inbound')
        self.assertIsNone(claimed[0]['res_id'])
        # a new change for the same remote record arrives while the first is processing
        second = self.Event.browse(self.Event.gate_enqueue_inbound('test', [change]))
        self.assertNotEqual(second, first)
        self.assertEqual(second.gate_claim(), [])
        first.gate_finish('done')
        self.assertEqual(len(second.gate_claim()), 1)

    def test_finish_records_the_odoo_record_of_inbound_events(self):
        partner = self._company()
        event = self.Event.browse(self.Event.gate_enqueue_inbound(
            'test', [{'remote_model': 'Contacts', 'remote_id': 'R-1'}],
        ))
        event.gate_finish('done', record={'res_model': 'res.partner', 'res_id': partner.id, 'state': 'hacked'})
        self.assertEqual((event.state, event.res_id), ('done', partner.id))
