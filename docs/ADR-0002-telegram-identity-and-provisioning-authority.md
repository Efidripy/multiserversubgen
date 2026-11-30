# ADR-0002: Telegram identity and provisioning authority

## Context

The control plane already owns node connections and stable subscription tokens.
The Telegram integration must link a person to an existing or newly approved
customer without allowing Telegram metadata, a callback payload, or one remote
node to become the authority for the customer lifecycle.

## Decision

- `telegram_identities.telegram_user_id` is the only Telegram identity key.
  Telegram username, names, chat text and callback data are untrusted display
  metadata, never authorization input.
- A Bot API token may be supplied by the root-owned environment or by the
  administrator through a write-only panel override. The override is encrypted
  locally, versioned, and returned only as configuration status plus its final
  four characters; no token is exposed through HTTP, audit or browser storage.
  Polling/outbox resolve it at call time. Changing a webhook bot still requires
  a separately controlled webhook registration for that bot.
- Bot API transport remains direct by default. An administrator may select
  `PROXY` only after entering a reachable loopback (`127.0.0.1` or `::1`)
  HTTP CONNECT endpoint and port. The non-secret endpoint is versioned in the
  local transport preference, no credentials are accepted through the panel,
  and selected proxy delivery fails closed instead of falling back to direct.
- `customers` is the local authority for approved service identity and lifecycle
  intent. Remote 3x-ui records are reconciled projections, not the source of
  access decisions.
- A bot-created remote client always uses `inbound_id=1` and
  `xtls-rprx-vision`. Per-node defaults are only traffic limit (`0` is
  unlimited), validity (`0` is unlimited) and initial enable state (`true`).
- `telegram_node_policies` is the single versioned policy source for both the
  panel `TG` control and Telegram administrator UI. A policy is independent of
  `nodes.enabled`; writes require both a valid enabled policy and a writable,
  compatible node.
- The Telegram node card has explicit, confirmation-gated bulk actions. Adding
  all eligible approved Telegram customers creates one local `node_backfill`
  job per exact customer; it never performs XUI I/O in the callback. Removing
  all removes only exact confirmed Telegram bindings on that one node through
  reconcile-first `delete_client` attempts, disables only its Telegram policy,
  and never changes the customer or bindings on other nodes. The destructive
  command is restricted to the primary administrator. In-flight remote work
  blocks the destructive preview instead of racing it.
- A customer may intentionally be on a subset of eligible nodes. Missing
  bindings on other eligible nodes mean `available_to_add`, never failure or
  drift.
- Admin approval of a new person is one SQLite transaction: it creates the
  canonical customer, changes the pending identity to `approved`, snapshots
  every currently eligible node policy, and creates one durable job with one
  attempt per node. It performs no remote I/O and creates no binding until a
  later worker has reconciled the remote client.
- The suggested customer email is derived from Telegram username, then display
  names, then a deterministic safe fallback. It is NFKC-normalized,
  transliterated, allowlisted and collision-checked. An administrator may
  replace it; the committed exact value becomes immutable remote `email`.
- The Telegram administrator flow opens an application as a read-only detail
  first. Its intermediate selected name, existing-customer lookup or typed
  delete acknowledgement is a bounded local SQLite draft keyed by the primary
  administrator, so a polling-worker restart cannot turn a lost message into
  an implicit approval. Only an explicit final confirmation calls the approval
  or lifecycle queue transaction.
- Approval fails closed when no eligible local policy target exists. It must
  not label a person as ready merely because the administrator pressed approve.
- Linking an existing customer uses one of two explicit admin-confirmed paths.
  A locally known customer is linked by its local `customer_id` and must
  already have an exact confirmed binding. A pre-Telegram remote-only customer
  may be adopted immediately only after the administrator enters an exact
  service username/email and a strict read-only adapter finds one unambiguous
  canonical match in `inbound_id=1` on every enabled node. Duplicate matches
  and final re-read mismatches fail closed. If one enabled node is unreadable,
  an administrator may explicitly choose deferred discovery instead: one
  SQLite transaction freezes all enabled node IDs, links the local identity
  with `remote_snapshot_ready=false`, and creates a separate read-only
  discovery job with one target per frozen node. Targets are `confirmed_match`,
  `confirmed_absent`, `deferred`, `blocked_after_retry_limit`, or `conflict`.
  Each retryable failure is bounded to five attempts; a terminal target needs
  an explicit, selected-target recovery command. The worker never adds a
  client, never infers absence from an error, and releases its lease after each
  target so one offline node cannot block another job. Links, QR/guest/public
  subscriptions remain denied until all active targets are resolved. ??? ???? ??
  ????? ??????? ???? ??????????? target ?? ???????????? ???????? ????????,
  ?? conflict ????????? ??; ?????? ???????? ???? ??????????? ? ??????? ???
  ????????? ??????????? ? ?????. Lifecycle-??????? ????????? ???? ????????.
- A Telegram preapproval is explicitly one of two non-interchangeable
  profiles. An `existing` profile points only to one already verified local
  customer and activates only if its exact confirmed bindings still prove
  safe. A `new` profile has no `customer_id`: it freezes the administrator's
  selected canonical email and every eligible node's policy, inbound and flow
  into an immutable snapshot before the first private `/start`. Activation of
  that new profile atomically creates the customer, the `approve_new` job and
  all attempts from that snapshot; it never re-reads mutable node policy to
  broaden, replace or silently remove a selected target. Current node safety
  still gates each later remote attempt.
- High-risk Telegram HTTP mutations have typed Pydantic request/response
  contracts. The capability decision is server-side: `admin` receives the
  Telegram management capability, a future Administrator role receives no
  implicit capability, and bulk Delete remains permanently Owner-only. Domain
  commands retain expected row versions plus idempotency keys; policy
  validation is a read-only preview and all browser cache invalidation occurs
  only after an HTTP mutation commits successfully.
- Telegram update deduplication happens before abuse accounting. Only the 51st
  unique no-op action in a rolling ten-minute window auto-blocks an unapproved
  identity; the first 50 do not. Manual unblock resets the active window but
  leaves the audit trail intact.
- Each provisioning attempt also stores an absolute expiry timestamp before
  remote I/O. Reconciliation and retry cannot silently extend a limited
  customer's entitlement. The worker takes a recoverable SQLite job lease,
  reads the exact inbound first, and only writes when a verified empty result
  is available; read/add uncertainty becomes `ambiguous`, never a blind retry.
- The existing fleet dashboard reader is not a provisioning authority because
  it represents an unreachable node as an empty partial projection. A separate
  strict node read adapter fails closed on auth, transport and malformed API
  responses before the worker can attempt an add.
- Immediately before each write, the strict adapter re-reads `inbound_id=1`
  and requires an enabled VLESS inbound with TLS/Reality flow capability. A
  later policy toggle does not mutate a job snapshot, but an incompatible or
  unreadable current inbound still blocks that attempt safely.
- An administrator may queue `retry` or `reconcile` for a failed/partial job
  only with the latest job version and an idempotency key. The HTTP command
  does not perform remote I/O; it resets only non-succeeded attempts and the
  worker still begins its next execution with the same strict remote read.
- Provisioning history is paged. Only the Owner can clear its terminal local
  records (`succeeded`, `failed`, `cancelled`) with an idempotency receipt and
  audit event; `queued`, `running` and `partial` jobs, their recovery state,
  and all audit records are retained.
- Provisioning and destructive lifecycle work run through durable jobs and
  exact binding identifiers. They reconcile before retry and never perform
  blind lookup or automatic destructive rollback.
- A completed `node_backfill` sends one localized outbox notification naming
  the added node. Initial approval keeps its separate readiness notification;
  node additions do not emit both messages.
- Suspend, Resume and Delete begin with an admin-only preview. Its digest
  commits the customer row version and every exact remote identifier, so a
  stale tab cannot enqueue a broadened target set. The confirmation has its
  own idempotency receipt and performs no inline remote I/O.
- Global and per-node Suspend/Resume require that second confirmation in the
  Telegram UI. Delete additionally requires the administrator to type the
  exact current service username/email before its final queue confirmation.
- The lifecycle worker leases one operation at a time. It reads the exact
  `remote_client_id` + email + `subId` before each update or delete, records
  the real prior enable state for Suspend, and reads again after the write.
  A timeout or post-write mismatch is `ambiguous`; a conflicting/missing
  target is visible and never triggers a blind write retry.
- Resume only considers bindings marked by a completed global Suspend and
  restores their recorded prior state. A node that was already disabled stays
  disabled. Delete tombstones the local customer and releases its Telegram
  identity only after every exact remote target is confirmed absent.
- Removing a node from the control plane is a local transactional cleanup of
  the node, its policies, bindings, queued attempts, snapshots and node-scoped
  notes. It intentionally does not contact XUI or delete remote clients. A
  changed `panel_url` invalidates old XUI caches and starts a read-only
  Telegram drift scan for that node. A completed scan, or a completed
  lifecycle read, may mark a binding `missing` (explicitly addable again) or
  `conflict` (fail-closed); a remote read failure changes neither state.
- Ignoring a repeated drift finding only suppresses that specific finding in
  the admin queue. It never mutates the remote node and does not reclassify a
  still missing or conflicting binding as confirmed.
- `customer_traffic_ledger` belongs to the local `customer_id`, never a
  subscription token. It is reconciled only after a completed local collector
  snapshot, using confirmed `node_id + inbound_id + canonical remote_email`
  bindings. A ledger observation is valid only when every enabled confirmed
  target has exactly one available, unambiguous snapshot match; incomplete or
  ambiguous targets leave the value `unknown` and do not write the ledger. The
  first complete observation records the current panel aggregate as the
  lifetime baseline, including traffic accumulated before a later Telegram
  linkage. A lower source counter begins a new epoch and cannot subtract
  previously observed traffic. Reconciliation is local-only and never triggers
  a remote fleet read, retry, Telegram transport or remote mutation from a
  Telegram webhook. The admin UI must distinguish an unobserved value from a
  confirmed zero and expose the timestamp of the last valid observation.

## Частичная готовность существующего клиента

Для deferred existing-email adoption immutable snapshot включает только enabled ноды с `telegram_node_policies.provisioning_enabled=1` на момент подтверждения. Строго найденная точная binding остаётся подтверждённой. Строго подтверждённое отсутствие клиента создаёт отдельную durable reconcile-first provisioning attempt с замороженными policy parameters; discovery worker сам ничего удалённо не пишет. Недоступная нода не останавливает остальные targets: после пяти retryable failures блокируется только этот target. Доступ возможен лишь при хотя бы одной exact confirmed/provisioned binding и остаётся явно degraded; незавершённые, blocked или conflict targets запрещают lifecycle-команды до полного безопасного разрешения snapshot.

## Consequences

The integration can be introduced behind a disabled feature flag while old
subscription URLs keep their current contract. Suspend changes remote enable
state without deleting the binding; delete is a later, explicit saga. Token
rotation remains a separate operation and cannot reset persisted usage. Admin
queue commands use optimistic row versions and idempotency receipts, so a
second browser tab either replays the same result or receives a conflict.

## Rollback

Set `TELEGRAM_BOT_ENABLED=false`, stop the adapter/worker and roll back only
the application release. Additive tables and already-created remote records are
preserved; database restore requires a separately approved recovery procedure.

При ручном добавлении клиента на ноду администратор выбирает, отправлять ли Telegram-уведомление; по умолчанию оно включено. Выбор сохраняется в provisioning job и применяется после успешного выполнения.
