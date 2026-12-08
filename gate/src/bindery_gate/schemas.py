from typing import Any, Literal

from pydantic import BaseModel

Direction = Literal['odoo_to_remote', 'remote_to_odoo', 'both']


class FieldMap(BaseModel):
    field: str
    field_type: str
    relation: str | None = None
    remote_field: str
    direction: Direction = 'both'
    converter: Literal['direct', 'selection_map', 'binding', 'lookup'] = 'direct'
    options: dict[str, Any] = {}
    is_key: bool = False

    @property
    def outbound(self) -> bool:
        return self.direction in ('odoo_to_remote', 'both')

    @property
    def inbound(self) -> bool:
        return self.direction in ('remote_to_odoo', 'both')


class ModelMap(BaseModel):
    id: int
    model: str
    remote_model: str
    direction: Direction
    sequence: int = 10
    field_maps: list[FieldMap] = []

    @property
    def outbound(self) -> bool:
        return self.direction in ('odoo_to_remote', 'both')

    @property
    def inbound(self) -> bool:
        return self.direction in ('remote_to_odoo', 'both')

    def outbound_fields(self) -> list[FieldMap]:
        return [f for f in self.field_maps if f.outbound]

    def inbound_fields(self) -> list[FieldMap]:
        return [f for f in self.field_maps if f.inbound]

    def key_fields(self) -> list[FieldMap]:
        return [f for f in self.field_maps if f.is_key]


class BackendConfig(BaseModel):
    code: str
    connector_type: str
    model_maps: list[ModelMap] = []

    def model_map(self, model_map_id: int) -> ModelMap | None:
        return next((m for m in self.model_maps if m.id == model_map_id), None)

    def inbound_maps(self, remote_model: str) -> list[ModelMap]:
        return [m for m in self.model_maps if m.remote_model == remote_model and m.inbound]

    def remote_model_for(self, odoo_model: str) -> str | None:
        """Remote model a related Odoo model is synced to, for binding conversions."""
        return next((m.remote_model for m in self.model_maps if m.model == odoo_model), None)


class Event(BaseModel):
    """An event as claimed from Odoo (bindery.event). Inbound events have no Odoo record yet."""
    id: int
    backend_code: str
    direction: Literal['outbound', 'inbound'] = 'outbound'
    model_map_id: int | None
    action: Literal['create', 'write', 'unlink']
    res_model: str | None = None
    res_id: int | None = None
    remote_model: str
    remote_id: str | None = None
    changed_fields: list[str] = []
    attempts: int = 0


class Binding(BaseModel):
    id: int | None = None
    res_model: str
    res_id: int
    remote_model: str
    remote_id: str
    odoo_hash: str | None = None
    remote_hash: str | None = None


class InboundChange(BaseModel):
    """A change on the remote system, from a webhook or a poll."""
    remote_model: str
    remote_id: str
    action: Literal['create', 'write', 'unlink'] = 'write'
