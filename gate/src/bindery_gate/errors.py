class GateError(Exception):
    """Base error of the gate."""


class RetryLater(GateError):
    """Transient condition: the event goes back to pending and is processed again."""

    def __init__(self, message: str, countdown: int = 60):
        super().__init__(message)
        self.countdown = countdown


class MissingDependency(RetryLater):
    """A related record is not synced yet (e.g. the company of a contact)."""

    def __init__(self, model: str, record_id, countdown: int = 30):
        super().__init__(f'{model},{record_id} is not synced yet', countdown)
        self.model = model
        self.record_id = record_id


class MappingError(GateError):
    """The configuration cannot map this value. Not retried."""


class UnknownBackend(GateError):
    """No active backend with this code in Odoo. Not retried."""


class WebhookRejected(GateError):
    """The connector refused the webhook: not authentic or malformed. Not retried."""
