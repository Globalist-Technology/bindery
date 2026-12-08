from abc import ABC, abstractmethod
from typing import Any

from ..errors import RetryLater
from ..schemas import InboundChange


class TransientRemoteError(RetryLater):
    """Rate limit, timeout, 5xx: the remote system will probably accept the call later."""


class Connector(ABC):
    """One external system. Values are plain dicts keyed by remote field names."""

    def __init__(self, backend_code: str, settings: dict[str, str]):
        self.backend_code = backend_code
        self.settings = settings

    @abstractmethod
    def get(self, model: str, remote_id: str) -> dict[str, Any] | None:
        """The remote record, or None if it does not exist."""

    @abstractmethod
    def create(self, model: str, values: dict[str, Any]) -> str:
        """Create a record and return its remote id."""

    @abstractmethod
    def update(self, model: str, remote_id: str, values: dict[str, Any]) -> None: ...

    @abstractmethod
    def delete(self, model: str, remote_id: str) -> None: ...

    def search(self, model: str, criteria: dict[str, Any]) -> list[str]:
        """Remote ids whose fields equal `criteria`. Used to pair records by matching key."""
        return []

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> list[InboundChange]:
        """Turn a webhook call of the remote system into changes. Raise ValueError if not authentic."""
        raise NotImplementedError(f'{type(self).__name__} does not receive webhooks')
