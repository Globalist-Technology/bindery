"""Celery worker: celery -A bindery_gate.worker worker -l info"""
from contextlib import contextmanager
from functools import lru_cache

import redis
from celery import Celery

from .config import get_settings
from .errors import RetryLater
from .odoo import OdooRpc, RpcOdooGateway
from .schemas import InboundChange
from .service import Gate

settings = get_settings()
celery_app = Celery('bindery_gate', broker=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
)


class RedisLocker:
    def __init__(self, client: redis.Redis, ttl: int):
        self.client = client
        self.ttl = ttl

    @contextmanager
    def __call__(self, key: str):
        lock = self.client.lock(f'bindery:lock:{key}', timeout=self.ttl, blocking=False)
        if not lock.acquire():
            raise RetryLater(f'{key} is being processed', countdown=10)
        try:
            yield
        finally:
            lock.release()


@lru_cache
def get_gate() -> Gate:
    return Gate(
        RpcOdooGateway(OdooRpc(settings.odoo)),
        settings,
        locker=RedisLocker(redis.Redis.from_url(settings.redis_url), settings.lock_ttl),
    )


@celery_app.task(name='bindery.outbound')
def outbound(event_ids: list[int]):
    # Transient failures go back to pending in Odoo; its cron notifies them again.
    return {event_id: outcome.state for event_id, outcome in get_gate().handle_events(event_ids).items()}


@celery_app.task(name='bindery.inbound', bind=True, max_retries=10)
def inbound(self, backend_code: str, change: dict):
    try:
        return get_gate().handle_change(backend_code, InboundChange(**change)).state
    except RetryLater as error:
        raise self.retry(countdown=error.countdown * (self.request.retries + 1)) from error


class CeleryDispatcher:
    def outbound(self, event_ids: list[int]) -> None:
        outbound.delay(event_ids)

    def inbound(self, backend_code: str, change: InboundChange) -> None:
        inbound.delay(backend_code, change.model_dump())
