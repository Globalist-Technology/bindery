from .base import Connector

_CONNECTORS: dict[str, type[Connector]] = {}


def register_connector(connector_type: str):
    def decorator(cls: type[Connector]) -> type[Connector]:
        _CONNECTORS[connector_type] = cls
        return cls
    return decorator


def build_connector(connector_type: str, backend_code: str, settings: dict[str, str]) -> Connector:
    try:
        cls = _CONNECTORS[connector_type]
    except KeyError:
        raise LookupError(f'Unknown connector type {connector_type!r}; known: {sorted(_CONNECTORS)}') from None
    return cls(backend_code, settings)
