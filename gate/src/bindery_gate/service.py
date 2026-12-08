"""The gate: configuration cache, connectors, inbox and per-record locking around the engine."""
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, ContextManager

from .config import Settings
from .connectors import Connector, build_connector
from .engine.inbound import process_change
from .engine.outbound import Outcome, process_event
from .errors import GateError, RetryLater, UnknownBackend, WebhookRejected
from .inbox import InboxStore, keep_headers
from .odoo import OdooGateway
from .schemas import BackendConfig, Event, InboundChange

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


@dataclass
class Received:
    inbox_id: int
    state: str  # parsed: authenticated now; received: checked later by the worker
    changes: int = 0


class Gate:
    def __init__(
        self,
        odoo: OdooGateway,
        settings: Settings,
        locker: Locker | None = None,
        connector_factory: Callable[[str, str, dict], Connector] = build_connector,
        inbox: InboxStore | None = None,
        dispatch_events: Callable[[list[int]], None] | None = None,
        dispatch_delivery: Callable[[int], None] | None = None,
    ):
        self.odoo = odoo
        self.settings = settings
        self.locker = locker or LocalLocker()
        self.connector_factory = connector_factory
        self.inbox = inbox
        # Default: run inline. The worker passes Celery's .delay instead.
        self.dispatch_events = dispatch_events or self.handle_events
        self.dispatch_delivery = dispatch_delivery or self.deliver_inbox
        self._configs: dict[str, tuple[float, BackendConfig]] = {}
        self._connectors: dict[str, Connector] = {}

    # --- configuration and connectors

    def config(self, code: str) -> BackendConfig:
        cached = self._configs.get(code)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            config = self.odoo.backend_config(code)
        except RetryLater:
            if cached:
                _logger.warning('Odoo unreachable: using the last known configuration of %s', code)
                return cached[1]
            raise
        self._configs[code] = (time.monotonic() + self.settings.config_ttl, config)
        return config

    def connector(self, code: str) -> Connector:
        if code not in self._connectors:
            config = self.config(code)
            self._connectors[code] = self.connector_factory(
                config.connector_type, code, self.settings.connector_settings(code),
            )
        return self._connectors[code]

    def _ready_connector(self, code: str) -> Connector | None:
        """The connector, only if it can be had without calling Odoo."""
        if code in self._connectors:
            return self._connectors[code]
        if code in self._configs:
            return self.connector(code)
        return None

    # --- events claimed from Odoo, both directions

    def handle_events(self, event_ids: list[int]) -> dict[int, Outcome]:
        outcomes = {}
        for event in self.odoo.claim_events(event_ids):
            record = None
            try:
                with self.locker(self._lock_key(event)):
                    outcome, record = self._process(event)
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
            self.odoo.finish_event(event.id, outcome.state, outcome.message, outcome.payload, record)
            outcomes[event.id] = outcome
        return outcomes

    @staticmethod
    def _lock_key(event: Event) -> str:
        if event.direction == 'inbound':
            return f'{event.backend_code}:remote:{event.remote_model}:{event.remote_id}'
        return f'{event.backend_code}:{event.res_model}:{event.res_id}'

    def _process(self, event: Event) -> tuple[Outcome, dict | None]:
        config = self.config(event.backend_code)
        connector = self.connector(event.backend_code)
        if event.direction == 'inbound':
            change = InboundChange(remote_model=event.remote_model, remote_id=event.remote_id, action=event.action)
            return process_change(change, config, self.odoo, connector)
        return process_event(event, config, self.odoo, connector), None

    # --- inbound changes: inbox first, then Odoo

    def _require_inbox(self) -> InboxStore:
        if self.inbox is None:
            raise GateError('No inbox configured: set BINDERY_DATABASE_URL')
        return self.inbox

    def receive_webhook(self, code: str, headers: dict[str, str], body: bytes) -> Received:
        """Store first, answer after. Never calls Odoo: it must stay fast and work while Odoo is down."""
        inbox = self._require_inbox()
        inbox_id = inbox.add(code, 'webhook', keep_headers(headers), body)
        connector = self._ready_connector(code)
        if connector is None:
            # Configuration not loaded yet: the worker authenticates and parses it.
            self.dispatch_delivery(inbox_id)
            return Received(inbox_id, 'received')
        try:
            changes = connector.parse_webhook(headers, body)
        except (ValueError, NotImplementedError) as error:
            inbox.reject(inbox_id, f'{type(error).__name__}: {error}')
            raise WebhookRejected(str(error)) from error
        inbox.save_changes(inbox_id, [change.model_dump() for change in changes])
        self.dispatch_delivery(inbox_id)
        return Received(inbox_id, 'parsed', len(changes))

    def receive_changes(self, code: str, changes: list[InboundChange]) -> Received:
        inbox = self._require_inbox()
        inbox_id = inbox.add(code, 'api', {}, None, [change.model_dump() for change in changes])
        self.dispatch_delivery(inbox_id)
        return Received(inbox_id, 'parsed', len(changes))

    def deliver_inbox(self, inbox_id: int) -> list[int] | None:
        """Turn one inbox row into pending inbound events in Odoo. None if there was nothing to deliver."""
        event_ids = None
        with self._require_inbox().claim(inbox_id) as row:
            if row is None:
                return None  # delivered, rejected, or held by another worker
            try:
                changes = row.changes
                if changes is None:
                    parsed = self.connector(row.backend_code).parse_webhook(row.headers, row.body or b'')
                    changes = [change.model_dump() for change in parsed]
                    row.save_changes(changes)
                event_ids = self.odoo.enqueue_inbound(row.backend_code, changes, row.id) if changes else []
            except (ValueError, NotImplementedError, UnknownBackend) as error:
                row.reject(f'{type(error).__name__}: {error}')
                return None
            except Exception as error:  # noqa: BLE001 - kept in the inbox, retried by the sweep
                _logger.warning('Inbox %s not delivered: %s', inbox_id, error)
                row.fail(f'{type(error).__name__}: {error}')
                return None
            row.deliver(event_ids)
        if event_ids:
            self.dispatch_events(event_ids)
        return event_ids

    def sweep_inbox(self, min_age_seconds: int = 60, limit: int = 500) -> dict[str, int]:
        """Retry undelivered rows and purge old ones. Run periodically."""
        inbox = self._require_inbox()
        due = inbox.due(min_age_seconds, limit)
        delivered = sum(1 for inbox_id in due if self.deliver_inbox(inbox_id) is not None)
        purged = inbox.purge(self.settings.inbox_retention_days)
        return {'due': len(due), 'delivered': delivered, 'purged': purged}
