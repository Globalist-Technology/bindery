"""Celery worker and scheduler:

    celery -A bindery_gate.worker worker -B -l info
"""
from contextlib import contextmanager
from functools import lru_cache

import redis
from celery import Celery

from .config import get_settings
from .errors import RetryLater
from .inbox import Inbox
from .odoo import OdooRpc, RpcOdooGateway
from .service import Gate

settings = get_settings()
celery_app = Celery('bindery_gate', broker=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        'bindery-sweep-inbox': {
            'task': 'bindery.sweep_inbox',
            'schedule': float(settings.inbox_sweep_seconds),
        },
    },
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
def get_inbox() -> Inbox | None:
    if not settings.database_url:
        return None
    inbox = Inbox(settings.database_url)
    inbox.init_schema()
    return inbox


@lru_cache
def get_gate() -> Gate:
    return Gate(
        RpcOdooGateway(OdooRpc(settings.odoo)),
        settings,
        locker=RedisLocker(redis.Redis.from_url(settings.redis_url), settings.lock_ttl),
        inbox=get_inbox(),
        dispatch_events=lambda event_ids: process_events.delay(event_ids),
        dispatch_delivery=lambda inbox_id: deliver_inbox.delay(inbox_id),
    )


@celery_app.task(name='bindery.events')
def process_events(event_ids: list[int]):
    # Transient failures go back to pending in Odoo; its cron notifies them again.
    return {event_id: outcome.state for event_id, outcome in get_gate().handle_events(event_ids).items()}


@celery_app.task(name='bindery.deliver_inbox')
def deliver_inbox(inbox_id: int):
    # Failures stay in the inbox; the sweep retries them.
    return get_gate().deliver_inbox(inbox_id)


@celery_app.task(name='bindery.sweep_inbox')
def sweep_inbox():
    return get_gate().sweep_inbox(min_age_seconds=settings.inbox_sweep_seconds)
