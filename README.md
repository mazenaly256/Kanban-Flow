# Kanban-Flow

A real-time collaborative Kanban backend (Boards → Columns → Tasks) built with FastAPI, PostgreSQL, Redis and WebSockets. It focuses on the problems a real-time system actually has: lost updates, read load, and reliable side effects (cache invalidation and live broadcasts) via event-driven architecture after a database write.

## Tech stack

Python, FastAPI, SQLAlchemy 2.0 (async), PostgreSQL, Alembic, PyJWT, bcrypt, Redis (Cache and Streams), WebSockets, Docker Compose, pytest, pytest-asyncio, testcontainers, k6.

## Highlights

| Problem | Solution | Measured result |
|---|---|---|
| N+1 queries on board load | Batch-loading with `selectinload` | 3 queries per board load, regardless of size |
| Lost updates in concurrent edits | Optimistic concurrency (`version` column, atomic `UPDATE ... WHERE version`) | 20 simultaneous edits of one task: 1 accepted, 19 rejected with `409` |
| Read load on PostgreSQL | Redis cache-aside for `GET /boards/{id}` | 76.7% hit ratio, P99 714 ms → 136 ms (−81%) |
| Side effects slowing or breaking writes | Transactional outbox + Redis Streams consumers | Create P95 40 ms → 35 ms (−13%); 39 ms during a Redis outage |

## Features

- **Auth and roles:** JWT (HS256, 15-minute expiry), bcrypt password hashing, board roles `owner`, `manager`, `assignee`, `viewer`, and board membership management. Task writes require `manager` or higher.
- **Boards, columns, tasks:** full CRUD with cascading deletes and fractional indexing for task ordering.
- **Real time:** WebSocket subscriptions per board, with live task events.
- **Concurrency control:** optimistic locking on task details edits.
- **Caching:** Redis cache-aside for the board detail endpoint.
- **Event-driven side effects:** transactional outbox, relay, and Redis Streams consumer groups.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|REST| API[FastAPI]
    API -->|one transaction| PG[(PostgreSQL<br/>task write + outbox row)]
    R[Relay<br/>background task] -->|poll pending rows| PG
    R -->|XADD| S[[Redis Stream<br/>task:events]]
    S --> G1[Cache consumer group] -->|DEL board:id| RC[(Redis cache)]
    S --> G2[WebSocket consumer group] -->|broadcast| WS[Subscribed clients]
    C <-->|WebSocket| API
```

**Write path** (task create, edit, move, delete):

1. The endpoint saves the change and an `outbox_events` row in **one transaction**, then returns. It does not touch Redis or WebSockets.
2. A **relay** (background task) reads pending outbox rows through a partial index, adds each one to the `task:events` stream, then marks the row published.
3. Two independent **consumer groups** each read every event: one deletes the cached board, the other broadcasts to the board's WebSocket subscribers. Each acknowledges only after its work succeeded, and retries its own unacknowledged messages.

Delivery is **at-least-once**: a crash can repeat an event but never skip one. Deleting a cache key is naturally idempotent, and clients ignore repeated task updates using `version`.

**Read path:** `GET /boards/{id}` checks Redis first and falls back to PostgreSQL on a miss. Writes delete the key and a TTL (300s) bounds staleness.

## Design decisions

| Decision | Why | Rejected alternative |
|---|---|---|
| WebSocket auth via a first frame with a 3 s timeout | Browsers cannot set headers on the WebSocket handshake | Cookie-based JWT: sent automatically by the browser, which opens CSRF and cross-site WebSocket hijacking |
| Fractional indexing for task order | A move updates one row instead of renumbering the column | Integer positions (renumbering on every move). Columns use plain integers because reordering them is rare |
| Optimistic concurrency on edits only | Prevent lost updates and let two users edit the task concurrently and rejects only writes whose request contains a stale version with `409`. Moves are last-write-wins | Pessimistic locking, which blocks concurrent editors |
| Cache-aside with delete-on-write and a TTL | Simple, and staleness is bounded | Write-through; compare-and-set logic for cache races |
| Transactional outbox | The data change and its event commit together, so a crash between commit and side effects cannot lose the event | Commit, then cache delete, then broadcast inline (a dual write with no shared transaction) |
| Redis Streams for events | Already part of the stack, keeps messages after they are read, supports consumer groups | Pub/Sub (drops messages when nobody listens); Kafka and RabbitMQ (another system to run for two consumers) |
| Independent consumer groups | A failing consumer no longer blocks the other (verified by fault injection) | One handler doing both steps in order, where a stuck step blocks the other |
| Clients apply the delta in each event | No refetch after a broadcast, so the stale window of the independent consumers does not matter on that path | Refetching the board after every event |
| Modular monolith | One deployable until a concrete reason to split | Early microservices |

## Performance

| Change | Metric | Before | After |
|---|---|---|---|
| Redis cache | Board load P99 | 714 ms | 136 ms (−81%); hit ratio 76.7% |
| Outbox, Redis healthy | Create P95 | 40.4 ms | 35.2 ms (−13%); median 29.6 → 21.6 ms |
| Outbox, Redis down | Create P95 | about 4.2 s (inline path) | 38.6 ms |

**Method:** k6 on one laptop (Docker, one uvicorn worker), results are medians over 3 or more runs per set.
- **Cache test:** open-model load, 20 sessions/s peak, about 20% writes, skewed board access, benchmark TTL 30 s (production default is 300 s).
- **Outbox test:** 2 creates per second for 60 s on a single board and column. The same script ran against the inline implementation and the outbox implementation, with Redis healthy and with Redis stopped. Numbers come from per-iteration duration, which excludes the login request.
- **Redis down, before:** every inline write waited about 4 s on a Redis client timeout and still returned success. The exact figure depends on client timeout settings. What the outbox changes is that write latency no longer depends on Redis at all.

Full test results are in [benchmarks](/tests/benchmarks).

## Getting started

RESTful API endpoints:
[Swagger API Documentation](https://kanban-flow-backend-production.up.railway.app/docs)

Login with these credentials to get a JWT:
Email: `dummy_email_for_seeding@gmail.com`
Password: `dummy_password_for_seeding`


## WebSocket protocol

For real-time behavior, open an new WebSockets request on Postman and access `wss://kanban-flow-backend-production.up.railway.app/ws`

1. Connect, then send the JWT in the first frame within 10 seconds, or the server closes the connection (`{ "token": "string" }`).
2. Subscribe to a board. Membership is checked, and subscribing to another board unsubscribes from the previous one `{ "type": "string", "board_id": 1 }`. Where the "type" can be either "subscribe" or "unsubscribe", this determines the board that the client (which is a tab browser) will receive the board updates on that connection
3. Receive events. A per-user token bucket limits message rate, and a violation closes the connection with code `1008`.

| Event `type` | `details` |
|---|---|
| `new_task_added` | the created task details |
| `task_details_updated` | `id`, `title`, `description`, `version` |
| `task_position_updated` | `id`, `old_column_id`, `updated_column_id`, `updated_task_index` |
| `task_deleted` | `id` |
