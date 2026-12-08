from odoo import fields, models


class BinderyBackend(models.Model):
    _name = 'bindery.backend'
    _description = 'Sync Backend'
    _order = 'name'

    name = fields.Char(
        required=True
    )
    code = fields.Char(
        required=True,
        help='Identifier of the backend in the gate configuration, e.g. zoho_crm.'
    )
    connector_type = fields.Char(
        required=True,
        help='Connector implementation used by the gate, e.g. zoho_crm, memory.'
    )
    active = fields.Boolean(
        default=True
    )
    gate_url = fields.Char(
        string='Gate URL',
        help='Base URL of the gate, e.g. https://sync.example.com'
    )
    gate_token = fields.Char(
        string='Gate Token',
        groups='base.group_system',
        help='Bearer token Odoo uses to notify the gate.'
    )
    model_map_ids = fields.One2many(
        comodel_name='bindery.model.map',
        inverse_name='backend_id',
        string='Model Maps'
    )

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'The backend code must be unique.'),
    ]

    def gate_config(self):
        """Full configuration of the backend, as the gate consumes it."""
        self.ensure_one()
        return {
            'code': self.code,
            'connector_type': self.connector_type,
            'model_maps': [model_map._gate_config() for model_map in self.model_map_ids.filtered('active')],
        }
