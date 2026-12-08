import json

from odoo import api, fields, models
from odoo.exceptions import ValidationError

RELATIONAL_TYPES = ('many2one', 'many2many', 'one2many')


class BinderyFieldMap(models.Model):
    _name = 'bindery.field.map'
    _description = 'Sync Field Map'
    _order = 'model_map_id, sequence, id'

    model_map_id = fields.Many2one(
        comodel_name='bindery.model.map',
        required=True,
        ondelete='cascade',
        index=True
    )
    sequence = fields.Integer(
        default=10
    )
    model_id = fields.Many2one(
        related='model_map_id.model_id'
    )
    field_id = fields.Many2one(
        comodel_name='ir.model.fields',
        string='Odoo Field',
        required=True,
        ondelete='cascade',
        domain="[('model_id', '=', model_id)]"
    )
    field_name = fields.Char(
        related='field_id.name',
        store=True
    )
    field_type = fields.Selection(
        related='field_id.ttype'
    )
    relation = fields.Char(
        related='field_id.relation'
    )
    remote_field = fields.Char(
        required=True,
        help='Field on the remote record. Dots address nested values, e.g. Owner.id.'
    )
    direction = fields.Selection(
        selection=[
            ('both', 'Both'),
            ('odoo_to_remote', 'Odoo → Remote'),
            ('remote_to_odoo', 'Remote → Odoo'),
        ],
        required=True,
        default='both'
    )
    converter = fields.Selection(
        selection=[
            ('direct', 'Direct'),
            ('selection_map', 'Value Map'),
            ('binding', 'Binding (related record synced on this backend)'),
            ('lookup', 'Lookup (related record found by a field value)'),
        ],
        required=True,
        default='direct'
    )
    options = fields.Text(
        default='{}',
        help='JSON. Value Map: {"map": {"odoo": "remote"}}. '
             'Lookup: {"field": "code"}. Binding: {"remote_model": "Accounts", "wrap": "id"}.'
    )
    is_key = fields.Boolean(
        string='Matching Key',
        help='Used to pair existing records on both sides during the initial reconciliation.'
    )

    @api.constrains('options')
    def _check_options(self):
        for field_map in self:
            try:
                options = json.loads(field_map.options or '{}')
            except ValueError as error:
                raise ValidationError(f'Options of {field_map.field_name} are not valid JSON: {error}') from error
            if not isinstance(options, dict):
                raise ValidationError(f'Options of {field_map.field_name} must be a JSON object.')

    @api.constrains('converter', 'field_id')
    def _check_converter(self):
        for field_map in self:
            relational = field_map.field_type in RELATIONAL_TYPES
            if relational and field_map.converter in ('direct', 'selection_map'):
                raise ValidationError(
                    f'{field_map.field_name} is relational: use the Binding or Lookup converter.'
                )
            if not relational and field_map.converter in ('binding', 'lookup'):
                raise ValidationError(
                    f'{field_map.field_name} is not relational: Binding and Lookup do not apply.'
                )

    def _gate_config(self):
        self.ensure_one()
        return {
            'field': self.field_name,
            'field_type': self.field_type,
            'relation': self.relation or None,
            'remote_field': self.remote_field,
            'direction': self.direction,
            'converter': self.converter,
            'options': json.loads(self.options or '{}'),
            'is_key': self.is_key,
        }
