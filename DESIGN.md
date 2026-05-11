# Swarm — design

## What it is

A fleet of persistent autonomous drone processes that coordinate
through a shared MCP-based backend to execute decomposable work
(currently: web research). Each drone is a single OS process; the
coordinator is an MCP tool surface on PhaseShift Engine. State
lives in a dedicated PSE collection (`swarm_tasks`) plus an
in-memory mutex registry in the daemon.

## The drone loop (already implemented in `research_daemon.py`)

```
register → enter claim loop:
    POST claim_task(role_filter, model_pref) ─┐
        ↓                                     │
    if got task:                              │
        IS_WORKING = true                     │
        heartbeat thread starts (every 10s)   │
        run research pipeline:                │
            ↳ fetch_entanglement (sibling     │
              drone outputs from VDB)         │
            ↳ generate orthogonal queries     │
              (Ollama, with repellant ctx)    │
            ↳ for each query → search →       │
              scrape → ollama_extract         │
              (with GPU mutex acquire)        │
            ↳ map-reduce synthesize           │
              (ABSTRACT-first structure)      │
            ↳ ingest_finding via              │
              store_memory                    │
            ↳ generate bounded follow-up      │
              (max 3 drift hops, dedup        │
              check via recall)               │
            ↳ deploy_task(follow_up)          │
        update_task(status=completed) ────────┘
        IS_WORKING = false
    else idle for 3s; print status every 30s
```

The pipeline itself is fully runtime-agnostic — same Ollama
prompts, same quality gates, same Vector Entanglement, same
ABSTRACT-first synthesis. The port only changes what the drone
talks TO; what the drone DOES is unchanged.

## MCP tool surface on PhaseShift Engine (the substrate)

Seven new tools on PSE's `tools/call` dispatch, plus reuse of two
existing tools:

### `register_drone`
```
input:  { agent_type: "drone", desired_agent_id?: string }
output: { agent_id, session_token, registered_at_ms }
side effects: insert agent record into in-memory registry (no PSE
              persistence — drone identity is per-daemon-lifetime)
```

### `claim_task`
```
input:  { role_filter: string, model_pref?: string, agent_id, session_token }
output: 204-equivalent if no task, else { id, goal, deployed_at_ms,
                                          role, drift_depth, granularity }
atomicity: REQUIRED. Uses a compare-and-swap shape — the claim
           operation reads the queue head matching role_filter and
           atomically marks it `claimed_by: agent_id, claimed_at_ms`.
           Two drones racing will see one win, one find the task
           already-claimed and retry on next poll cycle.
```

### `update_task`
```
input:  { task_id, status: "completed"|"failed"|"abandoned",
          agent_id, session_token, result_summary? }
output: { ok: bool, task_id, terminal_state }
side effects: appends terminal record; original task moves to
              `swarm_tasks_archive` after a configurable retention
              window (default 24h).
```

### `heartbeat_task`
```
input:  { task_id, agent_id, session_token }
output: { ok: bool, last_seen_at_ms }
side effects: updates `last_heartbeat_ms` on the task. A sweeper
              (separate) reclaims tasks whose heartbeat goes stale
              beyond a threshold (default 90s).
```

### `deploy_task`
```
input:  { directive: string|object, role: string, deployed_by: agent_id,
          parent_task_id?: string, drift_depth?: int, granularity?: int }
output: { task_id, deployed_at_ms, queue_position }
side effects: inserts a new task into `swarm_tasks` with status=queued.
              Directive can be a plain string OR a structured object
              `{t, o, d, g}` (target, original, drift_depth, granularity).
```

### `hive_status`
```
input:  {} (no args)
output: { agents: [{agent_id, registered_at_ms, current_task_id?,
                    last_heartbeat_ms}, ...],
          queue: [{task_id, role, directive_preview,
                   deployed_at_ms, claimed_by?, drift_depth}, ...],
          kill_switch: bool }
side effects: read-only snapshot.
```

### `gpu_acquire` / `gpu_release`
```
gpu_acquire:
  input:  { holder: agent_id, session_token, timeout_ms?: int }
  output: 200 { token: <opaque> } | 429 (locked, retry-after-ms hint)
  side effects: mutex acquired; auto-released if holder doesn't
                release within `gpu_lease_max_ms` (default 300_000).

gpu_release:
  input:  { holder, token }
  output: { ok: bool }
  side effects: mutex released.
```

GPU mutex state is **in-memory only** in the PSE daemon — single
machine, single Ollama, no persistence needed across daemon
restarts (any drone holding a stale token gets cleanly rejected
on next acquire attempt).

### Reused existing PSE tools

- `store_memory` — replaces old `/api/ingest`. The drone's
  `ingest_finding` calls this with the synthesized block + topic +
  tags.
- `recall` — replaces old `/api/search`. Used for Vector
  Entanglement (sibling drone topic fetch) and follow-up dedup
  (score > 0.3 threshold).

## Auth model

PSE's existing Bearer-token model gates the daemon perimeter
(`PHASESHIFT_AUTH_TOKEN`). On top of that:

- **Session tokens** are minted by `register_drone` and returned
  to the drone. Required on every subsequent tool call. Session
  state lives in the daemon's in-memory registry; on daemon
  restart, all drones must re-register (drones already do this in
  their boot path).
- **Agent ID** is the canonical attribution tag carried on every
  task / observation / memory entry the drone produces. Threaded
  through as a tool-call argument, not a separate header.

This is intentionally simpler than the old `X-Monad-Token` +
`X-Session-Token` + `X-Agent-Id` triple-header model. PSE's
JSON-RPC envelope doesn't have custom headers in its scope, so
the auth args live in the tool-call args struct.

## `swarm_tasks` collection schema

Stored as PSE memory entries with structured payloads:

```
topic:    "swarm_task:<task_id>"
content:  <stringified directive>
payload:  {
  task_id:           <ulid>,
  role:              "researcher" | "finance" | ...,
  status:            "queued" | "claimed" | "completed" | "failed" | "abandoned",
  deployed_by:       <agent_id of submitter — or "operator" for UI deploys>,
  deployed_at_ms:    <int>,
  parent_task_id:    <ulid> | null,
  drift_depth:       <int, 0-3>,
  granularity:       <int, 0-100>,

  claimed_by:        <agent_id> | null,
  claimed_at_ms:     <int> | null,
  last_heartbeat_ms: <int> | null,

  completed_at_ms:   <int> | null,
  result_summary:    <str> | null,
}
tags: ["swarm_task", role, status]
```

Why a memory collection rather than a separate primitive: PSE's
collection layer already gives persistence, WAL, query, payload
filtering, and the existing snapshot/sync semantics get cross-
machine task replication for free. The cost is one extra
indirection through the embedder (the topic string gets embedded
but we don't recall on it — pure key-value usage of the collection
infrastructure).

## Atomicity strategy for `claim_task`

The hard one. Two drones racing on `role_filter: "researcher"`
must not both successfully claim the same task.

Approach: at the dispatcher's claim handler, take a write lock on
the `swarm_tasks` collection's payload-update path. Inside the
lock:

1. Query the collection for the oldest task matching
   `{role, status="queued"}`
2. If found, atomically set
   `{status: "claimed", claimed_by: agent_id, claimed_at_ms: now}`
3. Return the claimed task

If PSE's memory layer doesn't expose a single-statement atomic
update-with-compare-and-swap, we add one as part of Phase 1 —
this is a primitive the cluster substrate has needed anyway for
several other use cases (the Stage 2 trio observation supersession
path could use the same mechanism). The atomic claim becomes a
substrate-boundary primitive once, shared by anyone who needs it
later.

If PSE's existing payload-update IS atomic at the collection
level, claim_task is just a thin wrapper.

**Open question to confirm during Phase 1 implementation**: does
`MemoryCollection::set_payload` (or equivalent) hold a write lock
spanning read-modify-write? If yes, no new primitive needed. If
no, we add `claim_oldest_matching(role, payload_delta)` to the
memory layer as the substrate-boundary atomic operation.

## Heartbeat + sweeper

A separate light loop in the daemon scans `swarm_tasks` for tasks
with `status="claimed"` and `last_heartbeat_ms < now - 90_000`
(90s threshold). Those tasks get reset to `status="queued"` so
another drone can claim them. The previous claimant is logged via
`hook_telemetry` as a `drone_abandoned_task` event.

This handles drones that crash, get killed by the OS, or get
disconnected from the daemon — they don't strand work.

## Implementation phases

| Phase | Where | What |
|---|---|---|
| **1a** | PhaseShiftEngine (worktree `claude/swarm-mcp-tools`) | `swarm_tasks` collection + atomic claim primitive (if needed) |
| **1b** | PhaseShiftEngine | 7 new MCP tools wired into `tools/call` dispatch |
| **1c** | PhaseShiftEngine | In-memory drone registry + GPU mutex state |
| **1d** | PhaseShiftEngine | Heartbeat sweeper background task |
| **1e** | PhaseShiftEngine | Tests: claim atomicity under race, mutex timeout, sweeper reclaim |
| **2a** | `Context-Continuum/swarm` | Port `research_daemon.py` — swap `urllib.request` calls to PSE MCP tools/call shape |
| **2b** | `Context-Continuum/swarm` | Smoke test: 1 drone, 1 topic, end-to-end |
| **3a** | `Context-Continuum/command-center` | Port React app — fetch URLs change from `:8000/:8080` to PSE MCP endpoint |
| **3b** | Both repos | Multi-drone smoke: spawn 3 drones, validate GPU mutex + Vector Entanglement |
| **4** | `Context-Continuum/swarm` | Mirror to `ExtractOS/swarm` (set up git mirror remote) |
| **5** | Various | Portfolio updates — case study on the port if substrate findings surface |

Phase 1 lands as a single PR on PhaseShiftEngine. Phase 2 lands
as the first commits on `Context-Continuum/swarm`. Phase 3 as the
first commits on `Context-Continuum/command-center`.

## Substrate findings expected to surface

The original swarm exposed several substrate bugs during its
deployment (the source of patterns now in our operating handbook).
We expect porting to surface 2-4 fresh findings — the points where
PSE's MCP semantics differ from the CME HTTP semantics in ways the
drone code wasn't designed for. Those findings get the same F-#
treatment as the rest of the cluster's bug receipts: root cause
→ substrate boundary fix → regression test → inventory row.

If the port surfaces zero findings, that's also a substrate
signal — it would mean PSE's primitives are a strictly better
fit for swarm-shaped workloads than the original CME shape, and
the port is more than a rewrite.

---

*See [README.md](./README.md) for the high-level summary. See the
companion repo [Context-Continuum/command-center](https://github.com/Context-Continuum/command-center)
for the operator UI port.*
