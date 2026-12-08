from odoo import api, fields, models, tools
from odoo.exceptions import ValidationError
from odoo.tools.safe_eval import safe_eval


class BinderyModelMap(models.Model):
    _name = 'bindery.model.map'
    _description = 'Sync Model Map'
    _order = 'backend_id, sequence, id'

    backend_id = fields.Many2one(
        comodel_name='bindery.backend',
        required=True,
        ondelete='cascade',
        index=True
    )
    sequence = fields.Integer(
        default=10,
        help='Dependency order: parents (e.g. companies) before children (e.g. contacts).'
    )
    active = fields.Boolean(
        default=True
    )
    model_id = fields.Many2one(
        comodel_name='ir.model',
        string='Odoo Model',
        required=True,
        ondelete='cascade'
    )
    model_name = fields.Char(
        related='model_id.model',
        store=True,
        index=True
    )
    remote_model = fields.Char(
        required=True,
        help='Name of the model on the remote system, e.g. Contacts.'
    )
    direction = fields.Selection(
        selection=[
            ('odoo_to_remote', 'Odoo → Remote'),
            ('remote_to_odoo', 'Remote → Odoo'),
            ('both', 'Both'),
        ],
        required=True,
        default='odoo_to_remote'
    )
    domain = fields.Char(
        default='[]',
        help='Only Odoo records matching this domain are sent to the remote system.'
    )
    sync_create = fields.Boolean(
        default=True
    )
    sync_write = fields.Boolean(
        default=True
    )
    sync_unlink = fields.Boolean(
        default=False
    )
    trigger_field_ids = fields.Many2many(
        comodel_name='ir.model.fields',
        string='Trigger Fields',
        domain="[('model_id', '=', model_id)]",
        help='A write emits an event only when one of these fields changes. '
             'Empty: any field mapped towards the remote system.'
    )
    field_map_ids = fields.One2many(
        comodel_name='bindery.field.map',
        inverse_name='model_map_id',
        string='Field Maps'
    )

    _sql_constraints = [
        (
            'backend_model_remote_uniq',
            'unique(backend_id, model_id, remote_model)',
            'This Odoo model is already mapped to this remote model on this backend.',
        ),
    ]

    @api.constrains('domain')
    def _check_domain(self):
        for model_map in self:
            try:
                domain = safe_eval(model_map.domain or '[]')
                self.env[model_map.model_name].sudo().search(domain, limit=1)
            except Exception as error:
                raise ValidationError(f'Invalid domain on {model_map.display_name}: {error}') from error

    @api.depends('backend_id', 'model_id', 'remote_model')
    def _compute_display_name(self):
        for model_map in self:
            model_map.display_name = f'{model_map.backend_id.name}: {model_map.model_name} ↔ {model_map.remote_model}'

    # --- cache of the outbound maps, read on every create/write/unlink of every model

    @api.model
    @tools.ormcache('model_name')
    def _outbound_map_ids(self, model_name):
        return tuple(self.sudo().search([
            ('model_name', '=', model_name),
            ('direction', 'in', ('odoo_to_remote', 'both')),
        ]).ids)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        self.env.registry.clear_cache()
        return records

    def write(self, vals):
        result = super().write(vals)
        self.env.registry.clear_cache()
        return result

    def unlink(self):
        result = super().unlink()
        self.env.registry.clear_cache()
        return result

    # --- event emission

    def _outbound_field_names(self):
        self.ensure_one()
        return set(self.field_map_ids.filtered(lambda f: f.direction in ('odoo_to_remote', 'both')).mapped('field_name'))

    def _write_triggers(self, changed_fields):
        """Changed fields that justify an event for this map."""
        self.ensure_one()
        watched = set(self.trigger_field_ids.mapped('name')) or self._outbound_field_names()
        return watched & set(changed_fields)

    def _filter_records(self, records):
        self.ensure_one()
        domain = safe_eval(self.domain or '[]')
        return records.filtered_domain(domain) if domain else records

    def _gate_config(self):
        self.ensure_one()
        return {
            'id': self.id,
            'model': self.model_name,
            'remote_model': self.remote_model,
            'direction': self.direction,
            'sequence': self.sequence,
            'field_maps': [field_map._gate_config() for field_map in self.field_map_ids],
        }
