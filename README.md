# Bindery

**A generic, configuration-driven synchronisation layer between Odoo and external systems.**

Bindery keeps records in Odoo and in any external system (a CRM, an e-commerce
platform, a PIM, a helpdesk, an IoT platform, another ERP) aligned. You describe
*what* to synchronise from inside Odoo: which models, which fields, in which
direction, under which filter. You do not write a new integration every time. The
part that talks to each external system is a small, swappable **connector**.
Everything else is shared by every integration: change detection, queuing, retries,
record pairing, loop prevention, logging.

> Status: foundation. The Odoo module, the gate with its inbound inbox, the mapping
> engine and a test connector (`memory`) are done and tested end to end against a
> real Odoo 17 and PostgreSQL. No production connector is included yet.

---

## Table of contents

1. [The idea](#1-the-idea)
2. [Architecture](#2-architecture)
3. [Data model](#3-data-model)
4. [Odoo → remote flow](#4-odoo--remote-flow)
5. [Remote → Odoo flow](#5-remote--odoo-flow)
6. [Field mapping and converters](#6-field-mapping-and-converters)
7. [Reliability: how the hard problems are handled](#7-reliability-how-the-hard-problems-are-handled)
8. [Writing a connector](#8-writing-a-connector)
9. [Configuration walkthrough](#9-configuration-walkthrough)
10. [Gate HTTP API](#10-gate-http-api)
11. [Installation and running](#11-installation-and-running)
12. [Testing](#12-testing)
13. [Potential use cases](#13-potential-use-cases)
14. [Current limitations and roadmap](#14-current-limitations-and-roadmap)
15. [Repository layout](#15-repository-layout)

---

## 1. The idea

Point-to-point integrations with Odoo tend to look alike. Every one of them ends up
re-implementing the same pieces:

- noticing that a record changed;
- deciding whether the change matters to the other side;
- converting values (selections, many2one, countries, users, tags...);
- remembering which Odoo record corresponds to which remote record;
- not creating duplicates when the record already exists on the other side;
- not looping forever, where A writes to B, B's webhook writes back to A, and so on;
- retrying when the remote API is down or rate-limited;
- respecting dependencies: a company must exist remotely before its contacts;
- leaving a trace that a functional user can read.

Only one thing really differs from one integration to another: **how you call the
remote API**. Bindery isolates that piece in a connector and makes everything else
generic and configurable.

The central concept is the **polymorphic binding**: one table that pairs *any* Odoo
record with *any* remote record.

```
(backend, res_model, res_id)  ⟷  (backend, remote_model, remote_id)
   e.g. res.partner, 42             e.g. Contacts, "6421730000022"
```

It works for `ir.attachment`-style references, so it applies to any model without a
dedicated table per pair. The configuration points at Odoo's own metadata:
`ir.model` and `ir.model.fields`. A mapping therefore stays valid as models evolve,
and an administrator can edit it from the Odoo UI.

### Design principles

- **Configuration lives in Odoo, execution lives outside.** The people who know the
  data configure the mapping where the data is. The slow, failure-prone work (remote
  APIs, rate limits, webhooks) runs in a separate service that can be restarted,
  scaled or upgraded without touching Odoo.
- **Odoo is the source of truth for sync state.** Bindings, events and their outcome
  are Odoo records: visible, searchable, re-queueable from the UI. The gate keeps only
  a transit buffer for incoming webhooks (the *inbox*), never a second copy of the
  sync state.
- **Nothing is acknowledged before it is stored.** An Odoo change is stored in the
  outbox before the gate hears of it; a webhook is stored in the inbox before the
  remote system gets its `202`.
- **Transactional emission.** A change that is rolled back never reaches the remote
  system.
- **Idempotent processing.** Processing an event twice, or receiving a webhook twice,
  does not create duplicates or useless writes.
- **No code per model.** Adding a model to the sync is configuration, not
  development, as long as the connector supports the remote object.

---

## 2. Architecture

```mermaid
flowchart TB
    subgraph ODOO["Odoo 17 + bindery module"]
        direction LR
        USER(["User / any business code"])
        BASE["Override on <b>base</b><br/>create / write / unlink"]
        CFG[("Configuration<br/>bindery.backend<br/>bindery.model.map<br/>bindery.field.map")]
        OUTBOX[("Outbox and log<br/>bindery.event")]
        BIND[("Bindings<br/>bindery.binding")]
        CRON["Cron<br/>re-notify every 2 min<br/>cleanup daily"]
        USER --> BASE
        BASE -- "reads (cached)" --> CFG
        BASE -- "same transaction" --> OUTBOX
        CRON --> OUTBOX
    end

    subgraph GATE["Bindery gate"]
        direction LR
        API["FastAPI<br/>/v1/events<br/>/v1/backends/{code}/changes<br/>/v1/backends/{code}/webhook"]
        INBOX[("PostgreSQL inbox<br/>raw webhooks, kept<br/>until delivered to Odoo")]
        REDIS[("Redis<br/>Celery broker<br/>per-record locks")]
        WORKER["Celery worker<br/>+ beat: inbox sweep"]
        ENGINE["Engine<br/>outbound / inbound<br/>mapping / resolver"]
        REG["Connector registry"]
        API -- "store first" --> INBOX
        API -- "enqueue task" --> REDIS
        REDIS --> WORKER
        WORKER -- "deliver" --> INBOX
        WORKER --> ENGINE
        ENGINE --> REG
    end

    subgraph REMOTE["External systems"]
        direction LR
        R1["CRM"]
        R2["E-commerce"]
        R3["Any REST API"]
    end

    OUTBOX -. "after commit:<br/>POST event ids" .-> API
    ENGINE <-- "JSON-RPC<br/>claim events, read records,<br/>write records, save bindings" --> BIND
    REG -- "connector A" --> R1
    REG -- "connector B" --> R2
    REG -- "connector C" --> R3
    R1 -. "webhook" .-> API
    R2 -. "webhook" .-> API
```

### Components

| Component | Where | Role |
|---|---|---|
| `bindery` module | `odoo/bindery` | Configuration UI, change detection, outbox, bindings, the RPC methods the gate calls |
| API | `gate/src/bindery_gate/api.py` | Receives notifications from Odoo and from remote systems, authenticates them, stores webhooks in the inbox, enqueues work. Never calls Odoo, never does the work itself |
| Inbox | `gate/src/bindery_gate/inbox.py` | PostgreSQL buffer for inbound changes: raw webhook kept until it is delivered to Odoo as a pending inbound event |
| Worker | `gate/src/bindery_gate/worker.py` | Celery tasks `bindery.events` (process events, both directions), `bindery.deliver_inbox` and the periodic `bindery.sweep_inbox`; the Redis lock per record |
| Service | `gate/src/bindery_gate/service.py` | `Gate`: configuration cache, connector instances, inbox reception and delivery, locking, mapping outcomes to event states |
| Engine | `gate/src/bindery_gate/engine/` | Pure sync logic: `outbound.py`, `inbound.py`, `mapping.py` (converters), `resolver.py` (bindings lookups) |
| Odoo access | `gate/src/bindery_gate/odoo.py` | `OdooGateway` protocol and its JSON-RPC implementation |
| Connectors | `gate/src/bindery_gate/connectors/` | `Connector` base class, registry, built-in `memory` connector |

### Why a separate gate rather than everything inside Odoo

Doing the whole job inside Odoo with `queue_job` is a legitimate alternative, and it
is what the OCA `connector` framework does. The gate was chosen for these reasons:

- **Isolation of slow and failing I/O.** Remote APIs time out, rate-limit and go down.
  Odoo workers are not tied up waiting for them.
- **One public endpoint for webhooks**, without exposing Odoo to the internet for
  third-party callbacks.
- **Independent lifecycle.** The gate can be deployed, restarted and scaled on its
  own, and one gate can serve several Odoo databases or versions.
- **Plain Python for connectors.** They are independent of Odoo's ORM and version and
  can be tested in isolation.

The cost is more services to run: gate API, worker, Redis and a small PostgreSQL
database for the inbox. The Odoo side stays small, and it keeps working (queuing
events) while the gate is down; the gate keeps accepting webhooks while Odoo is down.

---

## 3. Data model

```mermaid
erDiagram
    BINDERY_BACKEND ||--o{ BINDERY_MODEL_MAP : "has"
    BINDERY_MODEL_MAP ||--o{ BINDERY_FIELD_MAP : "has"
    BINDERY_BACKEND ||--o{ BINDERY_BINDING : "pairs records for"
    BINDERY_BACKEND ||--o{ BINDERY_EVENT : "logs"
    BINDERY_MODEL_MAP ||--o{ BINDERY_EVENT : "produces"
    IR_MODEL ||--o{ BINDERY_MODEL_MAP : "mapped by"
    IR_MODEL_FIELDS ||--o{ BINDERY_FIELD_MAP : "mapped by"
    IR_MODEL_FIELDS }o--o{ BINDERY_MODEL_MAP : "trigger fields"

    BINDERY_BACKEND {
        char name
        char code UK "used by the gate and in env variables"
        char connector_type "memory, zoho_crm, ..."
        char gate_url
        char gate_token "bearer token Odoo sends to the gate"
        bool active
    }
    BINDERY_MODEL_MAP {
        many2one backend_id
        many2one model_id "ir.model"
        char remote_model "e.g. Contacts"
        selection direction "odoo_to_remote, remote_to_odoo, both"
        char domain "filter on Odoo records"
        bool sync_create
        bool sync_write
        bool sync_unlink
        int sequence "dependency order"
    }
    BINDERY_FIELD_MAP {
        many2one field_id "ir.model.fields"
        char remote_field "dotted path, e.g. Owner.id"
        selection direction "both, odoo_to_remote, remote_to_odoo"
        selection converter "direct, selection_map, binding, lookup"
        text options "JSON"
        bool is_key "matching key for pairing"
    }
    BINDERY_BINDING {
        char res_model
        m2oref res_id
        char remote_model
        char remote_id
        char odoo_hash "values last sent"
        char remote_hash "remote values last seen"
        datetime sync_date
    }
    BINDERY_EVENT {
        selection direction "outbound, inbound"
        selection action "create, write, unlink"
        char res_model
        m2oref res_id
        char remote_model
        char remote_id
        char changed_fields
        selection state "pending, processing, done, skipped, failed"
        int attempts
        text payload
        text message
        char inbox_ref "gate inbox row, inbound only"
    }
```

### `bindery.backend`: one external system

A backend is one instance of one external system, for example "Zoho CRM of company
X". `code` is the stable identifier the gate uses. `connector_type` selects the
connector implementation. `gate_url` and `gate_token` tell Odoo where and how to
notify the gate. The credentials of the external system are **not** stored in Odoo:
they live in the gate's environment (see [§11](#11-installation-and-running)).

### `bindery.model.map`: one Odoo model ⟷ one remote model

A model map pairs an Odoo model (`ir.model`) with a remote object type, for example
`res.partner` ⟷ `Contacts`. Its fields:

- **`direction`**: which way data flows.
- **`domain`**: which Odoo records take part, e.g. `[('is_company', '=', False)]`.
- **`sync_create` / `sync_write` / `sync_unlink`**: which operations emit events.
- **`trigger_field_ids`**: which field changes justify an update. If empty, any field
  mapped towards the remote counts.
- **`sequence`**: dependency order, parents before children.

The same Odoo model can be mapped several times, to different remote models or
different backends. For example `res.partner` companies → `Accounts` and
`res.partner` people → `Contacts`, each with its own domain.

### `bindery.field.map`: one field ⟷ one remote field

A field map pairs an Odoo field (`ir.model.fields`) with a remote field path, a
direction, a **converter** and JSON options (see [§6](#6-field-mapping-and-converters)).
`is_key` marks the fields used to recognise a record that already exists on the
other side.

### `bindery.binding`: the pairing table

There is one row per synchronised pair of records. Two unique constraints guarantee
that an Odoo record is bound at most once per remote model, and a remote record at
most once per backend. The two hashes make processing idempotent and break echo
loops (see [§7](#7-reliability-how-the-hard-problems-are-handled)).

### `bindery.event`: outbox and audit log in one

Every outbound change is an event, written **in the same database transaction** as
the change. Every inbound change becomes an event too (`direction = inbound`), created
`pending` by the gate when it delivers a row of its inbox, and processed exactly like
an outbound one. Functional users read the result of both directions from
*Sync → Events*, filter the failures and re-queue them with one click.

```mermaid
stateDiagram-v2
    [*] --> pending: Odoo change committed, or inbound change delivered
    pending --> processing: claimed by the gate
    processing --> done: remote updated, binding saved
    processing --> skipped: nothing to do
    processing --> pending: transient error or missing dependency
    processing --> failed: mapping error, unexpected error, 10 attempts
    processing --> pending: stuck over 30 min, reset by cron
    pending --> skipped: record deleted before sync
    failed --> pending: Queue Again button
    skipped --> pending: Queue Again button
    done --> [*]: deleted by cleanup cron after 30 days
    skipped --> [*]: deleted by cleanup cron after 30 days
```

`skipped` covers every case where there is nothing to do: the payload did not change
since the last sync, the record no longer exists, or the model map was removed.

---

## 4. Odoo → remote flow

```mermaid
sequenceDiagram
    autonumber
    actor U as User or code
    participant O as Odoo (bindery)
    participant DB as PostgreSQL
    participant A as Gate API
    participant W as Worker
    participant C as Connector
    participant R as Remote system

    U->>O: res.partner.write(vals)
    O->>O: base.write: does the model have outbound maps? (ormcache)
    O->>O: per map: backend active, not skipped by context,<br/>record in domain, a trigger field changed
    O->>DB: INSERT bindery.event (pending)<br/>or merge into the pending one
    O->>DB: COMMIT
    O-->>A: post-commit: POST /v1/events with event ids
    A->>W: enqueue bindery.events(event_ids)
    W->>O: bindery.event.gate_claim(ids)
    O-->>W: events, now in processing
    W->>W: Redis lock on backend, model, id
    W->>O: read(record, mapped fields)
    W->>W: to_remote(): apply converters
    W->>O: find binding (and bindings of related records)
    alt binding exists and odoo_hash unchanged
        W->>O: gate_finish(skipped)
    else binding exists
        W->>C: update(remote_model, remote_id, values)
        C->>R: API call
    else no binding, one remote record matches the key fields
        W->>C: update(...) and bind
    else no binding
        W->>C: create(remote_model, values)
        C->>R: API call
        R-->>C: new remote id
    end
    W->>O: save binding (odoo_hash, remote_hash)
    W->>O: gate_finish(done, payload)
```

Step by step:

1. **Detection.** `models/base.py` overrides `create`, `write` and `unlink` on the
   abstract `base` model, so it sees every model. It first asks a cached lookup
   (`ormcache`) whether the model has any outbound model map. For unmapped models
   that lookup is the only cost. It never runs on `bindery.*`, `ir.*` or `bus.*`
   models, nor while the registry is loading (module install or update).
2. **Filtering.** For each outbound model map, `bindery.event._emit` checks:
   - the backend is active, and the context does not say `bindery_skip` for it;
   - the operation is enabled on the map;
   - the record matches the map's domain;
   - for a write, at least one changed field is a trigger field.
3. **Coalescing.** A write on a record that already has a *pending* write merges
   the changed fields into it. A write on a record with a *pending* create adds
   nothing, because the create will send the whole record anyway. A deletion before
   the create was processed turns the create into `skipped`.
4. **Notification.** After the transaction commits, Odoo POSTs the new event ids to
   the gate, grouped per gate URL. The call has a 3 second timeout and never blocks
   or breaks the user's transaction. If it fails, the cron re-notifies pending
   events older than 2 minutes.
5. **Claiming.** The worker calls `gate_claim`, which locks the rows with
   `SELECT ... FOR UPDATE SKIP LOCKED` and moves them to `processing`. Events
   already claimed by another worker are skipped. Events of a record that already
   has an event in `processing` are left for later. Several notifications of the
   same event therefore produce one processing only.
6. **Processing.** The engine reads only the mapped fields, converts them, and
   either updates the bound remote record, pairs with an existing one through the
   key fields, or creates a new one. A deletion uses the `remote_id` stored on the
   event, because by then the binding and the Odoo record are gone.
7. **Recording.** The binding is created or updated with both hashes, and the event
   is closed with its state, a message and the payload actually sent.

---

## 5. Remote → Odoo flow

An inbound change goes through two stages. First it is **received**: stored in the
gate's PostgreSQL inbox and turned into a pending event in Odoo. Then it is
**processed**: claimed and applied exactly like an outbound event. The two stages are
decoupled, so a webhook is safe as soon as the remote system gets its `202`, even if
Redis restarts or Odoo is down for hours.

```mermaid
sequenceDiagram
    autonumber
    participant R as Remote system
    participant A as Gate API
    participant I as Inbox (PostgreSQL)
    participant C as Connector
    participant W as Worker
    participant O as Odoo (bindery)

    R->>A: POST /v1/backends/{code}/webhook (native payload)
    A->>I: INSERT raw headers and body (received)
    alt configuration of the backend already cached
        A->>C: parse_webhook(headers, body)
        Note over C: verifies signature or secret
        alt not authentic or malformed
            A->>I: mark rejected
            A-->>R: 401, and the flow stops here
        else authentic
            A->>I: store parsed changes (parsed)
            A-->>R: 202 Accepted
        end
    else configuration not loaded yet
        A-->>R: 202 Accepted (the worker authenticates it)
    end
    A->>W: enqueue bindery.deliver_inbox(row)
    W->>I: lock the row (FOR UPDATE SKIP LOCKED)
    opt not parsed yet
        W->>C: parse_webhook(headers, body)
    end
    W->>O: bindery.event.gate_enqueue_inbound(code, changes, row)
    Note over O: one pending inbound event per remote record,<br/>duplicates merged into the pending one
    O-->>W: event ids
    W->>I: mark delivered (event ids)
    W->>W: enqueue bindery.events(event ids)
    W->>O: gate_claim(event ids)
    W->>W: Redis lock on backend, remote model, remote id
    W->>C: get(remote_model, remote_id)
    C->>R: API call
    R-->>C: current remote record
    W->>W: hash of the inbound fields
    alt binding exists and remote_hash unchanged
        W->>O: gate_finish(skipped: no change or echo)
    else binding exists
        W->>O: write(values) with context bindery_skip=code
    else no binding, one Odoo record matches the key fields
        W->>O: write(...) and bind
    else no binding
        W->>O: create(values) with context bindery_skip=code
    end
    W->>O: save binding (remote_hash)
    W->>O: gate_finish(done, record)
```

Details:

- **Two entry points, one path.** `/v1/backends/{code}/webhook` receives the remote
  system's native webhook; the connector authenticates and parses it.
  `/v1/backends/{code}/changes` is a generic, token-protected endpoint that accepts
  a list of `{remote_model, remote_id, action}`. Use it from a poller, a script or a
  system that cannot sign its webhooks. Both are stored in the inbox first.
- **The API never calls Odoo.** It must answer fast and keep working while Odoo is
  down. If the backend's configuration is already cached in the gate, the webhook is
  authenticated on the spot and a forged one gets `401`. Otherwise (first webhook
  after a restart, for example) it is stored as `received` and the worker
  authenticates it; a forged one is then marked `rejected` instead of being answered
  with `401`.
- **Delivery is retried without limit.** If Odoo is unreachable, the row stays in the
  inbox with its error and number of attempts. The periodic sweep (Celery beat,
  every `BINDERY_INBOX_SWEEP_SECONDS`) retries rows older than that interval. Only an
  unauthentic or malformed payload, or an unknown backend code, ends as `rejected`.
- **Duplicates collapse in Odoo.** `gate_enqueue_inbound` reuses the pending inbound
  event of the same remote record and action instead of creating another one. A burst
  of webhooks for one record is processed once. A redelivered inbox row is harmless
  for the same reason.
- **The webhook is only a hint.** The worker always re-reads the current remote
  record. Webhooks arriving out of order or duplicated are therefore harmless:
  they all converge to the latest state.
- **Writes into Odoo carry `bindery_skip=<backend code>` in the context**, so
  `base.write` emits no event towards *the same* backend. Other backends still
  receive the change. A record coming from system A is therefore still propagated
  to system B: Odoo works as a hub.
- **The Odoo event records which record was touched.** An inbound event is created
  without an Odoo record; `gate_finish` fills in `res_model`, `res_id` and the model
  map once the change is applied, and `inbox_ref` points back to the inbox row.
- **Remote deletions are logged, not applied.** Deleting Odoo records from outside
  is a business decision; see [§14](#14-current-limitations-and-roadmap).

### The inbox

One table, `bindery_inbox`, created by the gate at start-up:

| Column | Content |
|---|---|
| `backend_code`, `source` | backend, and `webhook` or `api` |
| `received_at` | arrival time |
| `headers`, `body` | the request as received (cookies dropped), so the connector can authenticate it later |
| `changes` | the parsed changes, once known |
| `state` | `received` → `parsed` → `delivered`, or `rejected` |
| `attempts`, `last_error`, `last_attempt_at` | delivery attempts |
| `delivered_at`, `odoo_event_ids` | the Odoo events it became |

Delivered and rejected rows are deleted after `BINDERY_INBOX_RETENTION_DAYS` (default
14). Until then they are the raw record of what each remote system actually sent,
which is what you need to debug a connector.

The inbox is a transit area, not a second source of truth. It knows nothing of
bindings or outcomes: those are in Odoo. Losing the gate database loses only
webhooks not yet delivered.

---

## 6. Field mapping and converters

The mapping engine (`engine/mapping.py`) is a set of pure functions:
`to_remote(record, field_maps, resolver)` and `to_odoo(remote, field_maps, resolver)`.
Everything that needs Odoo or the bindings goes through a `Resolver`, so converters
are easy to unit-test.

**Remote field paths** use dots for nested values. `Address.Country` writes
`{"Address": {"Country": "IT"}}` and reads it back. Inbound, a path missing from
the remote payload leaves the Odoo field untouched, so partial payloads are safe.

**Empty values.** Odoo's `False` for an empty non-boolean field becomes `null`
remotely, and `null` becomes `False` in Odoo. Booleans keep `False`.

| Converter | For | Odoo → remote | Remote → Odoo | Options |
|---|---|---|---|---|
| `direct` | char, text, integer, float, boolean, date, selection... | value as is | value as is | none |
| `selection_map` | non-relational fields with different vocabularies | looks the Odoo value up in `map`; unknown value is an error | reverse lookup | `{"map": {"invoice": "Invoice Address", "delivery": "Shipping Address"}}` |
| `binding` | many2one / many2many to a model that is itself synced on this backend | the related record's `remote_id`, optionally wrapped: `{"id": "..."}` | the related Odoo id found through its binding | `{"remote_model": "Accounts", "wrap": "id"}` |
| `lookup` | many2one / many2many to reference data that is *not* synced (countries, currencies, UoM, tags...) | the value of one field of the related record | searches the related model by that field | `{"field": "code", "required": false}` |

Constraints enforced in Odoo: relational fields must use `binding` or `lookup`,
non-relational fields must not, and `options` must be a JSON object.

For `binding`, the remote model of the related record comes from
`options.remote_model`. If that option is absent, the engine uses the model map of
the related Odoo model on the same backend. If the related record is not bound yet,
the engine raises `MissingDependency` and the event is retried later (see
[§7](#7-reliability-how-the-hard-problems-are-handled)).

Many2one values are converted to a single value or `null`. Many2many values become
a list outbound and `[(6, 0, ids)]` inbound.

**Example.** A contact with a parent company, a selection and a country:

```text
Odoo record                                   Remote payload
-----------                                   --------------
name       = "Mario Rossi"                    Name         = "Mario Rossi"
email      = False                      →     Email        = null
type       = "invoice"                        AddressType  = "Invoice Address"
parent_id  = (7, "ACME")  [bound to A1]       Account_Name = {"id": "A1"}
country_id = (110, "Italy")                   Address      = {"Country": "IT"}
```

---

## 7. Reliability: how the hard problems are handled

### Transactional outbox: no lost and no phantom events

The event is an ordinary row inserted by the same transaction as the business
change. If the transaction rolls back, the event disappears with it. If it commits,
the event exists even when the gate is unreachable. The notification is sent only
after commit (`cr.postcommit`) and carries ids only. The gate then *pulls* the
current state of the record, so it never acts on stale data.

### Inbound durability: the inbox

The outbox protects changes made in Odoo. The inbox protects changes made elsewhere.
A webhook is written to PostgreSQL before the gate answers `202`. If the write fails,
the gate answers `503` and the remote system is expected to retry. Once stored, the
change survives a Redis restart, a worker crash or an Odoo outage, and the sweep
delivers it when Odoo is back. See [§5](#the-inbox).

### Delivery: at least once, processing exactly once

Notifications can be lost or duplicated, and both are harmless:

- **Lost:** the cron re-notifies pending events every 2 minutes.
- **Duplicated:** `gate_claim` hands an event to one worker only.
- **Worker died while processing:** after 30 minutes in `processing` the cron
  puts the event back to `pending`.

### Ordering and concurrency on the same record

Two events of the same record must not run in parallel. Otherwise both could see
"no binding" and create two remote records. Two mechanisms prevent this:

1. `gate_claim` does not hand out an event if another event of the same record is
   in `processing`. Claimed events are processed in id order, so a create runs
   before its writes.
2. The worker takes a Redis lock per record (`bindery:lock:<backend>:<model>:<id>`,
   with a TTL). If the lock is taken, the event goes back to `pending`.

### Dependencies between records

A contact whose company is not synced yet cannot be sent with a valid reference.
The `binding` converter raises `MissingDependency`. The event goes back to
`pending` with that message and is retried at the next cron notification, by which
time the company's own event has normally been processed. Model map `sequence`
documents the intended order. After 10 attempts the event becomes `failed`, and it
is visible in the UI.

### Echo loops

Without protection, a bidirectional sync loops forever: Odoo → remote → webhook →
Odoo → ... Bindery breaks the loop at two independent levels:

1. **Context flag.** The gate writes into Odoo with
   `context={'bindery_skip': '<code>'}`. The override on `base` emits no event
   towards that backend. (`bindery_skip=True` silences every backend, which is
   useful for imports.)
2. **Hashes on the binding.**
   - `odoo_hash` is the hash of the values last sent. When an outbound event
     produces the same payload, nothing is sent, and the event is `skipped`.
   - `remote_hash` is the hash of the remote values of the inbound-mapped fields.
     After *sending*, the gate also sets `remote_hash` to what it just wrote. When
     the remote system's webhook echoes that write back, the hash matches and the
     inbound change is `skipped`.

```mermaid
sequenceDiagram
    participant O as Odoo
    participant G as Gate
    participant R as Remote system
    O->>G: event: name changed to "ACME Ltd"
    G->>R: update(name = "ACME Ltd")
    G->>O: binding.odoo_hash = H1, binding.remote_hash = H1'
    R-->>G: webhook: record changed
    G->>R: get(record)
    G->>G: hash of inbound fields = H1' (same as stored)
    G->>O: inbound event finished as skipped, nothing written
```

If a remote system normalises values (a reformatted phone number, for example), the
hashes differ once. The normalised value is written back to Odoo *with* the skip
flag, so nothing is re-emitted, and the loop ends after one round.

### Duplicates on first contact

When an Odoo record has no binding yet, the engine looks for an existing remote
record using the field maps marked `is_key`, through `connector.search`. The same
happens inbound, through an Odoo search. The engine pairs the two only when
**exactly one** record matches; otherwise it creates a new one. This prevents
duplicates when connecting two systems that already share data, for example by
email or VAT number.

### Failure classes

| Error | Meaning | Outcome |
|---|---|---|
| `RetryLater`, `TransientRemoteError` | timeout, rate limit, 5xx, Odoo unreachable, record locked | back to `pending`, retried |
| `MissingDependency` | related record not synced yet | back to `pending`, retried |
| `MappingError` | the configuration cannot convert a value | `failed` immediately, message on the event |
| anything else | bug or unexpected remote answer | `failed`, exception type and message on the event |

Inbound events follow the same rules once they are in Odoo. Before that, a failed
delivery of an inbox row is retried by the sweep without limit; only a payload the
connector rejects, or an unknown backend code, is set aside as `rejected`.

---

## 8. Writing a connector

A connector is one class that turns the five generic operations into calls to one
external API. Values are plain dicts keyed by remote field names. The engine already
handles mapping, bindings, retries and logging.

```python
# gate/src/bindery_gate/connectors/acme_crm.py
import httpx

from .base import Connector, TransientRemoteError
from .registry import register_connector
from ..schemas import InboundChange


@register_connector('acme_crm')          # = bindery.backend.connector_type
class AcmeCrmConnector(Connector):

    def __init__(self, backend_code, settings):
        # settings come from BINDERY_CONNECTORS__<CODE>__<KEY>, e.g. ..._API_KEY
        super().__init__(backend_code, settings)
        self.http = httpx.Client(
            base_url=settings['base_url'],
            headers={'Authorization': f"Bearer {settings['api_key']}"},
            timeout=30,
        )

    def _call(self, method, url, **kwargs):
        response = self.http.request(method, url, **kwargs)
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientRemoteError(f'{response.status_code} on {url}', countdown=120)
        response.raise_for_status()
        return response.json() if response.content else None

    def get(self, model, remote_id):
        try:
            return self._call('GET', f'/{model}/{remote_id}')
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise

    def create(self, model, values):
        return str(self._call('POST', f'/{model}', json=values)['id'])

    def update(self, model, remote_id, values):
        self._call('PATCH', f'/{model}/{remote_id}', json=values)

    def delete(self, model, remote_id):
        self._call('DELETE', f'/{model}/{remote_id}')

    def search(self, model, criteria):            # optional: enables key pairing
        return [str(r['id']) for r in self._call('GET', f'/{model}', params=criteria)]

    def parse_webhook(self, headers, body):        # optional: enables inbound webhooks
        if headers.get('x-acme-secret') != self.settings['webhook_secret']:
            raise ValueError('bad webhook secret')
        ...
        return [InboundChange(remote_model='Contacts', remote_id='123', action='write')]
```

Then import the module in `connectors/__init__.py` and create a backend in Odoo
with `connector_type = acme_crm`.

Contract summary:

| Method | Required | Must |
|---|---|---|
| `get(model, remote_id)` | yes | return the record as a dict, or `None` if it does not exist |
| `create(model, values)` | yes | return the new remote id as a string |
| `update(model, remote_id, values)` | yes | apply the values; full payload of the mapped fields |
| `delete(model, remote_id)` | yes | delete, or archive if that is the remote system's convention |
| `search(model, criteria)` | no | return the ids whose fields equal `criteria`; default `[]` disables pairing |
| `parse_webhook(headers, body)` | no | authenticate (raise `ValueError` if not authentic) and return `InboundChange`s |

Raise `TransientRemoteError` (or `RetryLater`) for anything worth retrying. Any
other exception marks the event `failed`.

The built-in **`memory`** connector keeps records in a dict. Its `parse_webhook`
accepts a JSON list of changes **without authentication**, so it is meant for tests
and dry runs only and must never be used on an exposed gate.

---

## 9. Configuration walkthrough

All configuration lives in Odoo under **Sync → Configuration**, which is visible to
`base.group_system`.

1. **Create a technical user** in Odoo for the gate, with the access rights the sync
   needs, and generate an **API key** for it (*Preferences → Account Security*).
2. **Create a backend.**
   - Name: `ACME CRM`
   - Code: `acme_crm`
   - Connector type: `acme_crm`
   - Gate URL: `https://sync.example.com`
   - Gate token: a long random string, also set in the gate as `BINDERY_TOKENS__ODOO`
3. **Add model maps**, parents first:

   | Seq | Odoo model | Remote model | Direction | Domain |
   |---|---|---|---|---|
   | 10 | `res.partner` | `Accounts` | Both | `[('is_company', '=', True)]` |
   | 20 | `res.partner` | `Contacts` | Both | `[('is_company', '=', False)]` |

4. **Add field maps** to each model map, e.g. for `Contacts`:

   | Odoo field | Remote field | Converter | Options | Key |
   |---|---|---|---|---|
   | `name` | `Full_Name` | direct | | |
   | `email` | `Email` | direct | | ✓ |
   | `phone` | `Phone` | direct | | |
   | `type` | `Address_Type` | selection_map | `{"map": {"contact": "Main", "invoice": "Billing"}}` | |
   | `parent_id` | `Account` | binding | `{"remote_model": "Accounts", "wrap": "id"}` | |
   | `country_id` | `Address.Country` | lookup | `{"field": "code"}` | |
   | `user_id` | `Owner` | lookup | `{"field": "login"}` | |

5. Optionally restrict **trigger fields**, so that only changes to `name`, `email`
   and `phone` send an update.
6. **Configure the remote system's webhook** to call
   `https://sync.example.com/v1/backends/acme_crm/webhook`.
7. Watch **Sync → Events**. Failures are highlighted in red, and *Queue Again*
   re-processes them once the cause is fixed.

The gate caches each backend's configuration for `BINDERY_CONFIG_TTL` seconds
(default 60). A configuration change is therefore picked up within a minute,
without restarts.

---

## 10. Gate HTTP API

| Method and path | Auth | Body | Purpose |
|---|---|---|---|
| `GET /health` | none | | Liveness probe |
| `POST /v1/events` | Bearer token | `{"event_ids": [1, 2]}` | Odoo notifies pending events (both directions). Returns `202 {"queued": n}` |
| `POST /v1/backends/{code}/changes` | Bearer token | `[{"remote_model": "Contacts", "remote_id": "42", "action": "write"}]` | Generic inbound entry (pollers, scripts). `action` ∈ `create`, `write`, `unlink`. Returns `202 {"inbox_id", "queued"}` |
| `POST /v1/backends/{code}/webhook` | done by the connector | native payload of the remote system | Remote system's own webhook. Returns `202 {"inbox_id", "state", "queued"}`; `401` if rejected on the spot; `413` above `BINDERY_INBOX_MAX_BYTES`; `503` if the inbox cannot store it |

Bearer tokens are configured as `BINDERY_TOKENS__<NAME>=<token>`. Several names can
coexist, one per caller, so a token can be rotated without downtime. Tokens are
compared in constant time.

The endpoints only validate, store and enqueue, and answer in milliseconds. They never
call Odoo. All the work happens in the worker.

### Odoo RPC methods used by the gate

| Model | Method | Purpose |
|---|---|---|
| `bindery.backend` | `gate_config()` | Full configuration of a backend: model maps and field maps |
| `bindery.event` | `gate_claim()` | Atomically move pending events to processing and return them |
| `bindery.event` | `gate_enqueue_inbound(code, changes, inbox_ref)` | Turn delivered inbox changes into pending inbound events, merging duplicates |
| `bindery.event` | `gate_finish(state, message, payload, record)` | Close an event; for inbound events `record` gives the Odoo record that was touched |
| `bindery.event` | `gate_retry(message)` | Send an event back to pending |
| `bindery.binding` | `search_read` / `create` / `write` | Bindings |
| any mapped model | `read` / `search` / `create` / `write` | Business records, with `bindery_skip` in the context on writes |

---

## 11. Installation and running

### Odoo module

Requirements: Odoo 17 (Community or Enterprise). The module depends only on `base`.

```sh
# add <repo>/odoo to addons_path, then
odoo-bin -d <db> -i bindery
```

### Gate

Requirements: Python ≥ 3.12, Redis, PostgreSQL (any recent version; a small
dedicated database, the gate creates its table on start-up).

```sh
cd gate
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp .env.example .env        # then fill it in
```

`.env` (all variables are prefixed `BINDERY_`; `__` separates nested keys):

| Variable | Meaning |
|---|---|
| `BINDERY_ODOO__URL` | Odoo base URL |
| `BINDERY_ODOO__DATABASE` | database name |
| `BINDERY_ODOO__LOGIN` | technical user login |
| `BINDERY_ODOO__API_KEY` | technical user API key |
| `BINDERY_TOKENS__<NAME>` | accepted bearer tokens (at least the one set on the Odoo backends) |
| `BINDERY_REDIS_URL` | e.g. `redis://localhost:6379/0` |
| `BINDERY_CONNECTORS__<CODE>__<KEY>` | connector settings and secrets, per backend code |
| `BINDERY_CONFIG_TTL` | seconds the backend configuration is cached (default 60) |
| `BINDERY_LOCK_TTL` | seconds a per-record lock lives at most (default 300) |
| `BINDERY_DATABASE_URL` | PostgreSQL DSN of the inbox, e.g. `postgresql://bindery:…@localhost/bindery_gate` |
| `BINDERY_INBOX_RETENTION_DAYS` | days delivered and rejected rows are kept (default 14) |
| `BINDERY_INBOX_MAX_BYTES` | largest webhook body accepted (default 1 000 000) |
| `BINDERY_INBOX_SWEEP_SECONDS` | period of the inbox sweep, and minimum age of a row it retries (default 60) |

Run the two processes:

```sh
.venv/bin/uvicorn bindery_gate.api:app --host 0.0.0.0 --port 8000
.venv/bin/celery -A bindery_gate.worker worker -B -l info
```

`-B` embeds the Celery beat scheduler that runs the inbox sweep. With several
workers, run beat once, as its own process (`celery -A bindery_gate.worker beat`),
and start the workers without `-B`.

The inbox stores webhook headers and bodies as received. Some remote systems put a
shared secret in a header, so treat the gate database as sensitive.

Put the API behind HTTPS (a reverse proxy) when Odoo or the remote systems reach it
over the internet.

---

## 12. Testing

```sh
# gate: engine, mapping, inbox, API, with an in-memory fake of Odoo
# the PostgreSQL tests use BINDERY_TEST_DATABASE_URL (default postgresql:///bindery_gate_test,
# created if missing) and are skipped when PostgreSQL is not reachable
cd gate && .venv/bin/pytest -q

# Odoo module: event emission, filtering, coalescing, claiming
odoo-bin --addons-path=<odoo>/addons,<repo>/odoo -d <throwaway_db> \
    -i bindery --test-tags /bindery --stop-after-init
```

| Suite | What it covers |
|---|---|
| `odoo/bindery/tests/test_bindery_event.py` | create emits one event; domain filter; writes coalesce; untouched fields ignored; trigger fields; skip context per backend; unlink of bound and unbound records; inactive backend; exclusive claim; `gate_config`; inbound events: duplicates merged, unknown backend, claim waits for the same remote record, record filled in on finish |
| `gate/tests/test_mapping.py` | every converter in both directions, nested paths, missing dependency, unknown selection value, partial payloads, hash stability |
| `gate/tests/test_outbound.py` | create then update; unchanged record skipped; pairing by key; missing parent retried then succeeding; giving up after max attempts; mapping error; unlink; single claim |
| `gate/tests/test_inbound.py` | creation in Odoo with skip context; echo ignored; remote change written; pairing by key; remote deletion only logged; webhook kept while Odoo is down and delivered by the sweep; rejection on the spot or later; unknown backend; duplicates merged; cookies not stored |
| `gate/tests/test_inbox_postgres.py` | the real PostgreSQL inbox: storage of raw bytes, delivery, failed attempts, rollback on crash, exclusive claim across connections, due rows, purge, a gate surviving an Odoo outage |
| `gate/tests/test_odoo_gateway.py` | the JSON-RPC gateway: Odoo's `False` for empty fields, skip context on writes |
| `gate/tests/test_api.py` | token check, dispatch of events, webhook stored and delivered, `401` and `413`, changes endpoint |

The engine talks to Odoo only through the `OdooGateway` protocol, so
`gate/tests/fakes.py` provides an in-memory Odoo and an in-memory inbox. The same
scenarios have also been run end to end against a real Odoo 17 over JSON-RPC, a real
PostgreSQL inbox and the `memory` connector, including an Odoo outage during
delivery.

---

## 13. Potential use cases

Bindery fits wherever Odoo must stay aligned with another system that owns part of
the same data.

- **CRM ⟷ ERP.** Sales teams work in an external CRM (Zoho, HubSpot, Salesforce,
  Pipedrive) while operations and accounting run on Odoo. Companies and contacts
  flow both ways. Quotations and orders flow from Odoo to the CRM for visibility.
  Users are paired with the `lookup` converter on login or email.
- **E-commerce.** Products, prices and stock levels go from Odoo to Shopify,
  WooCommerce, PrestaShop or Magento. Orders and customers come back into Odoo
  through webhooks.
- **PIM / catalogue.** A product information system owns descriptions and media,
  and Odoo owns prices and stock. Each field map has its own direction, so each
  side stays the master of its own fields.
- **Helpdesk and field service.** Tickets opened in an external tool are mirrored
  to Odoo helpdesk or project tasks, and status updates go back.
- **IoT platforms (e.g. ThingsBoard).** Devices, customers and assets are created in
  Odoo (sold, installed, under contract) and provisioned automatically on the IoT
  platform. Alarms or readings come back as Odoo records: tickets, maintenance
  requests, meter readings.
- **Coexistence during an ERP migration (e.g. SAP → Odoo).** During a phased
  migration both systems run in parallel. Master data (partners, products) is kept
  aligned while modules move over one at a time, and the bindings table becomes the
  cross-reference between old and new codes.
- **Odoo ⟷ Odoo.** Two Odoo databases, for example a franchise and its headquarters,
  or two companies of a group on different versions. Here the "remote" side is
  another Odoo reached through a connector built on the same JSON-RPC client.
- **Hub between third-party systems.** Inbound writes only silence the backend they
  came from, so a change arriving from system A is propagated to system B. Odoo
  becomes the hub without A and B knowing about each other.
- **Marketing, mailing and support tools.** Contacts and segments are exported to a
  mailing platform, and unsubscribes or bounces come back.

The same building blocks serve all of these. A new case needs a connector (if the
system is new) and configuration, not a new architecture.

---

## 14. Current limitations and roadmap

Known limitations, by design for now:

- **Conflict policy: the last writer wins, per mapped field.** There is no per-field
  master side yet. A `master` attribute on the field map would let each side own
  some fields.
- **Remote deletions are only logged.** Applying them (archive or delete) should be
  an explicit per-model-map option.
- **One inbound model map per remote model.** If several model maps share the same
  `remote_model` inbound, the first one is used. Routing by a remote discriminator
  field would lift this.
- **Webhooks are stored before they are authenticated** when the gate has not yet
  loaded the backend's configuration (typically right after a restart). They are
  size-limited, rejected by the worker and purged after the retention period, but
  rate limiting belongs to the reverse proxy in front of the gate.
- **No schema migration tool for the inbox.** The gate creates its single table with
  `CREATE TABLE IF NOT EXISTS`; a future change of that table will need a migration.
- **One RPC per binding lookup.** The resolver does not batch yet. That is fine for
  event-driven traffic but slow for bulk loads.
- **No bulk initial load or reconciliation command yet.** Today existing records are
  paired lazily, when they are first changed, through the key fields.
- **Odoo 17 only.** The module uses standard APIs (`registry.clear_cache`,
  `cr.postcommit`, `Many2oneReference`), so porting to 16 and 18 should be small.
- **No production connector yet.** Only `memory` ships.

Roadmap:

1. First production connector (Zoho CRM: OAuth2 with refresh token kept in Redis,
   notification API for webhooks).
2. Initial reconciliation: a bulk pairing and export command per model map, with a
   dry run.
3. Batched resolver and batched reads.
4. Per-field master side; configurable handling of remote deletions.
5. `docker-compose` for API + worker + Redis + PostgreSQL; metrics (events per state,
   inbox backlog, latency).
6. Ports to Odoo 16 and 18.

---

## 15. Repository layout

```text
bindery/
├── README.md
├── odoo/
│   └── bindery/                          Odoo 17 module
│       ├── __manifest__.py
│       ├── models/
│       │   ├── base.py                   override of create/write/unlink on every model
│       │   ├── bindery_backend.py        external system + gate_config()
│       │   ├── bindery_model_map.py      model ⟷ remote model, domain, triggers, cache
│       │   ├── bindery_field_map.py      field ⟷ remote field, converter, options
│       │   ├── bindery_binding.py        record ⟷ remote record, hashes
│       │   └── bindery_event.py          outbox, log, post-commit notify, cron, gate API
│       ├── views/                        one file per model + menus
│       ├── data/ir_cron_data.xml         re-notify (2 min), cleanup (daily)
│       ├── security/ir.model.access.csv
│       └── tests/test_bindery_event.py
└── gate/
    ├── pyproject.toml
    ├── .env.example
    ├── src/bindery_gate/
    │   ├── api.py                        FastAPI endpoints
    │   ├── worker.py                     Celery tasks, beat schedule, Redis lock
    │   ├── service.py                    Gate: config cache, connectors, outcomes
    │   ├── config.py                     settings from environment
    │   ├── odoo.py                       OdooGateway protocol + JSON-RPC client
    │   ├── schemas.py                    configuration, events, bindings, changes
    │   ├── inbox.py                      PostgreSQL inbox for inbound changes
    │   ├── errors.py                     RetryLater, MissingDependency, MappingError, ...
    │   ├── engine/
    │   │   ├── outbound.py               Odoo → remote
    │   │   ├── inbound.py                remote → Odoo
    │   │   ├── mapping.py                converters, paths, hashes
    │   │   └── resolver.py               related records through bindings
    │   └── connectors/
    │       ├── base.py                   Connector contract
    │       ├── registry.py               @register_connector
    │       └── memory.py                 in-memory connector for tests
    └── tests/                            pytest suites, in-memory fakes, PostgreSQL inbox tests
```

---

## Author

Bindery is developed and maintained by **Globalist Technology**
([gb-technology.com](https://gb-technology.com), info@gb-technology.com).

## License

Bindery, both the Odoo module and the gate, is released under the
**GNU Lesser General Public License v3.0** (LGPL-3), the same license as Odoo
Community. See [`LICENSE`](LICENSE). The LGPL-3 adds permissions to the GNU General
Public License v3.0, whose text is in [`COPYING`](COPYING).

In short: you can use Bindery in proprietary deployments and write closed-source
connectors and Odoo modules on top of it, but changes to Bindery itself must be
released under the same license.
