from odoo import api, models


class Base(models.AbstractModel):
    """Emit sync events for any model that has an outbound model map.

    The cost on models without maps is one ormcache lookup per call.
    """
    _inherit = 'base'

    def _bindery_active(self):
        return (
            self.env.registry.ready
            and not self._abstract
            and not self._transient
            and not self._name.startswith(('bindery.', 'ir.', 'bus.'))
            and bool(self.env['bindery.model.map']._outbound_map_ids(self._name))
        )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if records and records._bindery_active():
            self.env['bindery.event']._emit(records, 'create')
        return records

    def write(self, vals):
        result = super().write(vals)
        if self and vals and self._bindery_active():
            self.env['bindery.event']._emit(self, 'write', changed_fields=set(vals))
        return result

    def unlink(self):
        if self and self._bindery_active():
            self.env['bindery.event']._emit(self, 'unlink')
        return super().unlink()
