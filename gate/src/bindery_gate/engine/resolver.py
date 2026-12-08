from ..errors import MappingError
from ..odoo import OdooGateway
from ..schemas import BackendConfig


class OdooResolver:
    """Resolves related records through the bindings of one backend."""

    def __init__(self, odoo: OdooGateway, config: BackendConfig):
        self.odoo = odoo
        self.config = config

    def _remote_model(self, odoo_model: str, remote_model: str | None) -> str:
        remote_model = remote_model or self.config.remote_model_for(odoo_model)
        if not remote_model:
            raise MappingError(
                f'{odoo_model} has no model map on backend {self.config.code}: '
                f'map it, or set "remote_model" in the field options'
            )
        return remote_model

    def remote_id(self, odoo_model, odoo_id, remote_model=None):
        binding = self.odoo.find_binding(
            self.config.code, res_model=odoo_model, res_id=odoo_id,
            remote_model=self._remote_model(odoo_model, remote_model),
        )
        return binding.remote_id if binding else None

    def odoo_id(self, odoo_model, remote_id, remote_model=None):
        binding = self.odoo.find_binding(
            self.config.code, res_model=odoo_model, remote_id=remote_id,
            remote_model=self._remote_model(odoo_model, remote_model),
        )
        return binding.res_id if binding else None

    def lookup(self, odoo_model, field, value):
        if value in (None, ''):
            return None
        ids = self.odoo.search_ids(odoo_model, [(field, '=', value)], limit=1)
        return ids[0] if ids else None

    def read_field(self, odoo_model, odoo_id, field):
        record = self.odoo.read(odoo_model, odoo_id, [field])
        return record.get(field) if record else None
