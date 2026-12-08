"""The PostgreSQL inbox, against a real database.

Uses BINDERY_TEST_DATABASE_URL (default: postgresql:///bindery_gate_test, created if missing).
Skipped when PostgreSQL is not reachable.
"""
import os
import threading

import psycopg
import pytest

from fakes import FakeOdoo, make_settings
from bindery_gate.inbox import Inbox
from bindery_gate.schemas import InboundChange
from bindery_gate.service import Gate

DSN = os.environ.get('BINDERY_TEST_DATABASE_URL', 'postgresql:///bindery_gate_test')


@pytest.fixture
def pg_inbox():
    try:
        try:
            psycopg.connect(DSN).close()
        except psycopg.OperationalError:
            dbname = psycopg.conninfo.conninfo_to_dict(DSN)['dbname']
            with psycopg.connect(psycopg.conninfo.make_conninfo(DSN, dbname='postgres'), autocommit=True) as conn:
                conn.execute(f'CREATE DATABASE "{dbname}"')
    except psycopg.Error as error:
        pytest.skip(f'PostgreSQL not available: {error}')
    inbox = Inbox(DSN)
    inbox.init_schema()
    inbox.init_schema()  # idempotent
    with psycopg.connect(DSN) as conn:
        conn.execute('TRUNCATE bindery_inbox RESTART IDENTITY')
    return inbox


def test_add_and_deliver(pg_inbox):
    inbox_id = pg_inbox.add('crm', 'webhook', {'x-signature': 'abc'}, b'\x00raw body')
    row = pg_inbox.get(inbox_id)
    assert (row['state'], bytes(row['body']), row['headers']) == ('received', b'\x00raw body', {'x-signature': 'abc'})

    with pg_inbox.claim(inbox_id) as claimed:
        assert claimed.body == b'\x00raw body'
        claimed.save_changes([{'remote_model': 'Contacts', 'remote_id': '1', 'action': 'write'}])
        claimed.deliver([10, 11])
    row = pg_inbox.get(inbox_id)
    assert (row['state'], row['odoo_event_ids'], row['attempts']) == ('delivered', [10, 11], 1)
    with pg_inbox.claim(inbox_id) as claimed:
        assert claimed is None


def test_failed_attempt_is_kept_and_rolled_back_on_exception(pg_inbox):
    inbox_id = pg_inbox.add('crm', 'api', {}, None, [{'remote_model': 'Contacts', 'remote_id': '1'}])
    with pg_inbox.claim(inbox_id) as claimed:
        claimed.fail('Odoo unreachable')
    row = pg_inbox.get(inbox_id)
    assert (row['state'], row['attempts'], row['last_error']) == ('parsed', 1, 'Odoo unreachable')

    with pytest.raises(RuntimeError):
        with pg_inbox.claim(inbox_id) as claimed:
            claimed.deliver([1])
            raise RuntimeError('crash before commit')
    assert pg_inbox.get(inbox_id)['state'] == 'parsed'


def test_claim_is_exclusive(pg_inbox):
    inbox_id = pg_inbox.add('crm', 'api', {}, None, [])
    holding, release, seen = threading.Event(), threading.Event(), []

    def first():
        with pg_inbox.claim(inbox_id) as claimed:
            seen.append(claimed is not None)
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=first)
    thread.start()
    holding.wait(5)
    with pg_inbox.claim(inbox_id) as claimed:
        seen.append(claimed is not None)
    release.set()
    thread.join()
    assert seen == [True, False]


def test_due_and_purge(pg_inbox):
    old = pg_inbox.add('crm', 'api', {}, None, [])
    new = pg_inbox.add('crm', 'api', {}, None, [])
    done = pg_inbox.add('crm', 'api', {}, None, [])
    with pg_inbox.claim(done) as claimed:
        claimed.deliver([])
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE bindery_inbox SET received_at = now() - interval '30 days' WHERE id IN (%s, %s)",
                     (old, done))
    assert pg_inbox.due(60, 100) == [old]
    assert pg_inbox.purge(14) == 1
    assert pg_inbox.get(done) is None
    assert pg_inbox.get(new) is not None


def test_gate_with_real_inbox_survives_odoo_outage(pg_inbox, config, connector):
    odoo = FakeOdoo(config)
    gate = Gate(odoo, make_settings(), connector_factory=lambda *a: connector, inbox=pg_inbox)
    remote_id = connector.create('Contacts', {'Name': 'Anna', 'AddressType': 'Contact'})
    odoo.down = True
    received = gate.receive_changes('crm', [InboundChange(remote_model='Contacts', remote_id=remote_id)])
    assert pg_inbox.get(received.inbox_id)['state'] == 'parsed'
    odoo.down = False
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE bindery_inbox SET received_at = now() - interval '5 minutes',"
                     " last_attempt_at = now() - interval '5 minutes'")
    assert gate.sweep_inbox()['delivered'] == 1
    assert pg_inbox.get(received.inbox_id)['state'] == 'delivered'
    assert odoo.inbound_events(remote_id)[0]['state'] == 'done'
