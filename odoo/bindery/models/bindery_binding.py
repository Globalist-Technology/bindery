from odoo import api, fields, models


class BinderyBinding(models.Model):
    _name = 'bindery.binding'
    _description = 'Sync Binding'
    _order = 'sync_date desc, id desc'

    backend_id = fields.Many2one(
        comodel_name='bindery.backend',
        required=True,
        ondelete='cascade',
        index=True
    )
    res_model = fields.Char(
        string='Odoo Model',
        required=True,
        index=True
    )
    res_id = fields.Many2oneReference(
        string='Odoo Record ID',
        model_field='res_model',
        required=True,
        index=True
    )
    remote_model = fields.Char(
        required=True,
        index=True
    )
    remote_id = fields.Char(
        string='Remote Record ID',
        required=True,
        index=True
    )
    odoo_hash = fields.Char(
        help='Hash of the values last sent to the remote system. Equal hash, nothing to send.'
    )
    remote_hash = fields.Char(
        help='Hash of the values last received from the remote system. Equal hash, nothing to write.'
    )
    sync_date = fields.Datetime(
        string='Last Sync'
    )

    _sql_constraints = [
        (
            'odoo_side_uniq',
            'unique(backend_id, res_model, res_id, remote_model)',
            'This Odoo record is already bound to a record of this remote model.',
        ),
        (
            'remote_side_uniq',
            'unique(backend_id, remote_model, remote_id)',
            'This remote record is already bound to an Odoo record.',
        ),
    ]

    @api.depends('res_model', 'res_id', 'remote_model', 'remote_id')
    def _compute_display_name(self):
        for binding in self:
            binding.display_name = f'{binding.res_model},{binding.res_id} ↔ {binding.remote_model},{binding.remote_id}'

    def action_open_record(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.res_model,
            'res_id': self.res_id,
            'view_mode': 'form',
        }
