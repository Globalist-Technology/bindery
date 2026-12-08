"""The gate: configuration cache, connectors and per-record locking around the engine."""
import logging
import threading
import time
from contextlib import contextmanager
from typing import Callable, ContextManager

from .config import Settings
from .connectors import Connector, build_connector
from .engine.inbound import process_change
from .engine.outbound import Outcome, process_event
from .errors import GateError, RetryLater
from .odoo import OdooGateway
from .schemas import BackendConfig, InboundChange

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 10

Locker = Callable[[str], ContextManager[None]]


class LocalLocker:
    """Per-record lock inside one process. The worker uses Redis instead."""

    def __init__(self):
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @contextmanager
    def __call__(self, key: str):
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            raise RetryLater(f'{key} is being processed', countdown=10)
        try:
            yield
        finally:
            lock.release()


class Gate:
    def __init__(
        self,
        odoo: OdooGateway,
        settings: Settings,
        locker: Locker | None = None,
        connector_factory: Callable[[str, str, dict], Connector] = build_connector,
    ):
        self.odoo = odoo
        self.settings = settings
        self.locker = locker or LocalLocker()
        self.connector_factory = connector_factory
        self._configs: dict[str, tuple[float, BackendConfig]] = {}
        self._connectors: dict[str, Connector] = {}

    def config(self, code: str) -> BackendConfig:
        cached = self._configs.get(code)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        config = self.odoo.backend_config(code)
        self._configs[code] = (time.monotonic() + self.settings.config_ttl, config)
        return config

    def connector(self, code: str) -> Connector:
        if code not in self._connectors:
            config = self.config(code)
            self._connectors[code] = self.connector_factory(
                config.connector_type, code, self.settings.connector_settings(code),
            )
        return self._connectors[code]

    # --- Odoo -> remote

    def handle_events(self, event_ids: list[int]) -> dict[int, Outcome]:
        outcomes = {}
        for event in self.odoo.claim_events(event_ids):
            key = f'{event.backend_code}:{event.res_model}:{event.res_id}'
            try:
                with self.locker(key):
                    outcome = process_event(
                        event, self.config(event.backend_code), self.odoo, self.connector(event.backend_code),
                    )
            except RetryLater as error:
                if event.attempts >= MAX_ATTEMPTS:
                    outcome = Outcome('failed', f'Gave up after {event.attempts} attempts: {error}')
                else:
                    self.odoo.retry_event(event.id, str(error))
                    outcomes[event.id] = Outcome('pending', str(error))
                    continue
            except Exception as error:  # noqa: BLE001 - recorded on the event, visible in Odoo
                _logger.exception('Event %s failed', event.id)
                outcome = Outcome('failed', f'{type(error).__name__}: {error}')
            self.odoo.finish_event(event.id, outcome.state, outcome.message, outcome.payload)
            outcomes[event.id] = outcome
        return outcomes

    # --- remote -> Odoo

    def handle_change(self, code: str, change: InboundChange) -> Outcome:
        """RetryLater propagates: the caller (Celery task) schedules the retry."""
        key = f'{code}:remote:{change.remote_model}:{change.remote_id}'
        with self.locker(key):
            return process_change(change, self.config(code), self.odoo, self.connector(code))

    def parse_webhook(self, code: str, headers: dict[str, str], body: bytes) -> list[InboundChange]:
        try:
            return self.connector(code).parse_webhook(headers, body)
        except NotImplementedError as error:
            raise GateError(str(error)) from error
