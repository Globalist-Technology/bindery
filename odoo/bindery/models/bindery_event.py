import json
import logging
from datetime import timedelta

import requests

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

NOTIFY_TIMEOUT = 3
POSTCOMMIT_KEY = 'bindery.notify'


class BinderyEvent(models.Model):
    """Outbox and log in one table.

    Events are written in the same transaction as the change that causes them,
    so a rolled back change never reaches the remote system. The gate is
    notified after commit; events it never heard about are re-notified by cron.
    """
    _name = 'bindery.event'
    _description = 'Sync Event'
    _order = 'id desc'

    backend_id = fields.Many2one(
        comodel_name='bindery.backend',
        required=True,
        ondelete='cascade',
        index=True
    )
    model_map_id = fields.Many2one(
        comodel_name='bindery.model.map',
        ondelete='set null',
        index=True
    )
    direction = fields.Selection(
        selection=[
            ('outbound', 'Odoo → Remote'),
            ('inbound', 'Remote → Odoo'),
        ],
        required=True,
        default='outbound'
    )
    action = fields.Selection(
        selection=[
            ('create', 'Create'),
            ('write', 'Write'),
            ('unlink', 'Delete'),
        ],
        required=True
    )
    res_model = fields.Char(
        string='Odoo Model',
        index=True
    )
    res_id = fields.Many2oneReference(
        string='Odoo Record ID',
        model_field='res_model',
        index=True
    )
    remote_model = fields.Char()
    remote_id = fields.Char(
        string='Remote Record ID'
    )
    changed_fields = fields.Char(
        help='Comma separated Odoo fields whose change produced the event.'
    )
    state = fields.Selection(
        selection=[
            ('pending', 'Pending'),
            ('processing', 'Processing'),
            ('done', 'Done'),
            ('skipped', 'Skipped'),
            ('failed', 'Failed'),
        ],
        required=True,
        default='pending',
        index=True
    )
    attempts = fields.Integer()
    notified_date = fields.Datetime(
        string='Gate Notified'
    )
    started_date = fields.Datetime()
    done_date = fields.Datetime()
    payload = fields.Text(
        help='Values sent or received, as JSON.'
    )
    message = fields.Text()
    inbox_ref = fields.Char(
        string='Gate Inbox Ref',
        help='Row of the gate inbox (bindery_inbox.id) the inbound change was received in.'
    )

    # ------------------------------------------------------------------
    # Emission, called by the overrides on `base`

    @api.model
    def _emit(self, records, action, changed_fields=None):
        skip = self.env.context.get('bindery_skip')
        if skip is True:
            return
        skipped_backends = {skip} if isinstance(skip, str) else set(skip or ())
        model_maps = self.env['bindery.model.map'].sudo().browse(
            self.env['bindery.model.map']._outbound_map_ids(records._name)
        )
        for model_map in model_maps:
            if not model_map.backend_id.active or model_map.backend_id.code in skipped_backends:
                continue
            if action == 'create' and model_map.sync_create:
                self._emit_create(model_map, model_map._filter_records(records))
            elif action == 'write' and model_map.sync_write:
                triggers = model_map._write_triggers(changed_fields or ())
                if triggers:
                    self._emit_write(model_map, model_map._filter_records(records), triggers)
            elif action == 'unlink' and model_map.sync_unlink:
                self._emit_unlink(model_map, records)

    def _emit_create(self, model_map, records):
        if records:
            self.sudo().create([self._event_vals(model_map, record.id, 'create') for record in records])

    def _emit_write(self, model_map, records, triggers):
        if not records:
            return
        pending = self.sudo().search([
            ('direction', '=', 'outbound'),
            ('model_map_id', '=', model_map.id),
            ('res_id', 'in', records.ids),
            ('state', '=', 'pending'),
            ('action', 'in', ('create', 'write')),
        ])
        pending_by_res = {event.res_id: event for event in pending}
        new_vals = []
        for record in records:
            event = pending_by_res.get(record.id)
            if event is None:
                new_vals.append(self._event_vals(model_map, record.id, 'write', triggers))
            elif event.action == 'write':
                # Coalesce: one pending write per record, with the union of the changed fields.
                merged = set((event.changed_fields or '').split(',')) | triggers
                event.changed_fields = ','.join(sorted(f for f in merged if f))
            # A pending create sends the whole record anyway: nothing to add.
        if new_vals:
            self.sudo().create(new_vals)

    def _emit_unlink(self, model_map, records):
        bindings = self.env['bindery.binding'].sudo().search([
            ('backend_id', '=', model_map.backend_id.id),
            ('res_model', '=', records._name),
            ('res_id', 'in', records.ids),
            ('remote_model', '=', model_map.remote_model),
        ])
        bound = {binding.res_id: binding.remote_id for binding in bindings}
        unsent = self.sudo().search([
            ('direction', '=', 'outbound'),
            ('model_map_id', '=', model_map.id),
            ('res_id', 'in', records.ids),
            ('state', '=', 'pending'),
        ])
        unsent.write({'state': 'skipped', 'message': 'Record deleted before the event was processed.'})
        in_flight = set(self.sudo().search([
            ('direction', '=', 'outbound'),
            ('model_map_id', '=', model_map.id),
            ('res_id', 'in', records.ids),
            ('state', '=', 'processing'),
        ]).mapped('res_id'))
        vals_list = []
        for res_id in records.ids:
            # Nothing exists on the remote side unless it is bound or being created right now.
            if res_id in bound or res_id in in_flight:
                vals = self._event_vals(model_map, res_id, 'unlink')
                vals['remote_id'] = bound.get(res_id)
                vals_list.append(vals)
        if vals_list:
            self.sudo().create(vals_list)
        bindings.unlink()

    def _event_vals(self, model_map, res_id, action, changed_fields=()):
        return {
            'backend_id': model_map.backend_id.id,
            'model_map_id': model_map.id,
            'direction': 'outbound',
            'action': action,
            'res_model': model_map.model_name,
            'res_id': res_id,
            'remote_model': model_map.remote_model,
            'changed_fields': ','.join(sorted(changed_fields)) or False,
        }

    @api.model_create_multi
    def create(self, vals_list):
        events = super().create(vals_list)
        events.filtered(lambda e: e.state == 'pending' and e.direction == 'outbound')._notify_after_commit()
        return events

    # ------------------------------------------------------------------
    # Notification to the gate

    def _notify_after_commit(self):
        if not self:
            return
        postcommit = self.env.cr.postcommit
        queued = postcommit.data.get(POSTCOMMIT_KEY)
        if queued is None:
            queued = postcommit.data[POSTCOMMIT_KEY] = {}

            @postcommit.add
            def notify():
                for (url, token), ids in queued.items():
                    self._post_to_gate(url, token, sorted(ids))

        for event in self:
            backend = event.backend_id.sudo()
            if not backend.gate_url:
                continue
            queued.setdefault((backend.gate_url, backend.gate_token), set()).add(event.id)

    @api.model
    def _post_to_gate(self, url, token, event_ids):
        """Only plain values here: it runs after commit, outside the transaction."""
        try:
            response = requests.post(
                f"{url.rstrip('/')}/v1/events",
                json={'event_ids': event_ids},
                headers={'Authorization': f'Bearer {token}'},
                timeout=NOTIFY_TIMEOUT,
            )
            response.raise_for_status()
            return True
        except requests.RequestException as error:
            _logger.warning('bindery: gate %s not notified of events %s: %s', url, event_ids, error)
            return False

    @api.model
    def _cron_notify_pending(self, age_minutes=2, stuck_minutes=30):
        now = fields.Datetime.now()
        stuck = self.search([
            ('state', '=', 'processing'),
            ('started_date', '<', now - timedelta(minutes=stuck_minutes)),
        ])
        stuck.write({'state': 'pending', 'message': 'Processing timed out, queued again.'})
        pending = self.search([
            ('state', '=', 'pending'),
            ('create_date', '<', now - timedelta(minutes=age_minutes)),
        ], limit=1000)
        for backend in pending.backend_id.sudo():
            events = pending.filtered(lambda e: e.backend_id == backend)
            if backend.gate_url and self._post_to_gate(backend.gate_url, backend.gate_token, events.ids):
                events.write({'notified_date': now})

    @api.model
    def _cron_cleanup(self, keep_days=30):
        limit_date = fields.Datetime.now() - timedelta(days=keep_days)
        self.search([('state', 'in', ('done', 'skipped')), ('create_date', '<', limit_date)]).unlink()

    # ------------------------------------------------------------------
    # API used by the gate (JSON-RPC, technical user)

    def gate_claim(self):
        """Mark pending events as processing and return them. Already claimed events are left out."""
        self.flush_model(['state'])
        # Events of a record that is being processed wait: they would race on its binding.
        self.env.cr.execute("""
            SELECT e.id FROM bindery_event e
             WHERE e.id IN %s AND e.state = 'pending'
               AND NOT EXISTS (
                   SELECT 1 FROM bindery_event p
                    WHERE p.state = 'processing'
                      AND p.backend_id = e.backend_id
                      AND (
                           (e.direction = 'outbound' AND p.direction = 'outbound'
                            AND p.res_model = e.res_model AND p.res_id = e.res_id)
                        OR (e.direction = 'inbound' AND p.direction = 'inbound'
                            AND p.remote_model = e.remote_model AND p.remote_id = e.remote_id)
                      )
               )
             ORDER BY e.id
               FOR UPDATE OF e SKIP LOCKED
        """, (tuple(self.ids) or (0,),))
        claimed = self.browse([row[0] for row in self.env.cr.fetchall()])
        now = fields.Datetime.now()
        for event in claimed:
            event.write({'state': 'processing', 'started_date': now, 'attempts': event.attempts + 1})
        return [{
            'id': event.id,
            'backend_code': event.backend_id.code,
            'direction': event.direction,
            'model_map_id': event.model_map_id.id or None,
            'action': event.action,
            'res_model': event.res_model or None,
            'res_id': event.res_id or None,
            'remote_model': event.remote_model,
            'remote_id': event.remote_id or None,
            'changed_fields': [f for f in (event.changed_fields or '').split(',') if f],
            'attempts': event.attempts,
        } for event in claimed]

    def gate_finish(self, state, message=None, payload=None, record=None):
        """`record`: {'res_model', 'res_id', 'model_map_id'} the inbound change was applied to."""
        vals = {
            'state': state,
            'message': message or False,
            'payload': json.dumps(payload, default=str, indent=1) if payload is not None else False,
            'done_date': fields.Datetime.now(),
        }
        allowed = {'res_model', 'res_id', 'model_map_id'}
        vals.update({key: value for key, value in (record or {}).items() if key in allowed and value})
        self.write(vals)
        return True

    @api.model
    def gate_enqueue_inbound(self, backend_code, changes, inbox_ref=None):
        """Record remote changes as pending inbound events and return their ids.

        A change for a remote record that already has a pending inbound event with the
        same action is merged into it: the gate reads the current remote state anyway.
        """
        backend = self.env['bindery.backend'].search([('code', '=', backend_code)], limit=1)
        if not backend:
            raise UserError(f'No active backend with code {backend_code}')
        event_ids = []
        for change in changes:
            domain = [
                ('backend_id', '=', backend.id),
                ('direction', '=', 'inbound'),
                ('state', '=', 'pending'),
                ('remote_model', '=', change['remote_model']),
                ('remote_id', '=', str(change['remote_id'])),
                ('action', '=', change.get('action', 'write')),
            ]
            event = self.search(domain, limit=1)
            if not event:
                model_map = backend.model_map_ids.filtered(
                    lambda m: m.active and m.remote_model == change['remote_model']
                    and m.direction in ('remote_to_odoo', 'both')
                )[:1]
                event = self.create({
                    'backend_id': backend.id,
                    'direction': 'inbound',
                    'action': change.get('action', 'write'),
                    'remote_model': change['remote_model'],
                    'remote_id': str(change['remote_id']),
                    'model_map_id': model_map.id or False,
                    'res_model': model_map.model_name or False,
                    'inbox_ref': str(inbox_ref) if inbox_ref else False,
                })
            event_ids.append(event.id)
        return event_ids

    def gate_retry(self, message=None):
        """Back to pending: the gate failed for a transient reason and the cron will notify again."""
        self.write({'state': 'pending', 'message': message or False})
        return True

    def action_requeue(self):
        self.write({'state': 'pending', 'message': False})
        self._notify_after_commit()
