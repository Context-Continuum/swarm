# Swarm

Autonomous research-drone fleet for multi-agent production systems.
Each drone is a persistent process that registers with a central
coordinator, claims work from a shared queue, executes against the
substrate, and pushes follow-up directives back to the queue.
Multiple drones coordinate via shared vector-DB state and a
biomimetic "Boid Flocking Matrix" (Vector Entanglement) that pushes
each drone toward orthogonal research angles to avoid duplicate
work.

This repo is the **drone client + the surface design**. The
coordinator backend it talks to is a set of MCP tools added to
PhaseShift Engine (separate quarantined repo). The Command Center
UI that drives the swarm lives in
[Context-Continuum/command-center](https://github.com/Context-Continuum/command-center).

See **[DESIGN.md](./DESIGN.md)** for the architecture, MCP tool
surface, atomicity model, and GPU-mutex strategy.

## History

The original swarm ran on a prior memory-engine substrate
(Claude Memory Engine era) and was operationally proven across
multiple research deployments. The architecture was deliberately
left as a porting exercise rather than maintained against a dying
backend.

This repo is the **port of that swarm to PhaseShift Engine's MCP
surface** — same drone semantics, new substrate, native
integration with the cluster's existing coordination primitives
(pull-routing, trio observation substrate, hook telemetry sink).

## Status

**V0 ported.** The research drone client (`research_daemon.py`) is
mechanically ported from the original Claude Memory Engine HTTP
shape to PhaseShift Engine's MCP `tools/call` JSON-RPC envelope.
All eight substrate-side tools (`register_drone`, `claim_task`,
`update_task`, `heartbeat_task`, `deploy_task`, `hive_status`,
`gpu_acquire`, `gpu_release`) live in PhaseShift Engine on the
`claude/swarm-mcp-tools` branch (Phase 1 of the port).

Pre-flight smoke at `smoke.py` exercises every substrate call end-
to-end against a running PSE daemon — runs in seconds, no Ollama
or web access required.

## Running

```bash
# 1. Pre-flight: confirm substrate is wired correctly
PHASESHIFT_AUTH_TOKEN=<token> python smoke.py

# 2. Deploy a drone (persistent — polls every 3s for work)
PHASESHIFT_AUTH_TOKEN=<token> python research_daemon.py

# 3. From another shell, push a research task onto the queue
PHASESHIFT_AUTH_TOKEN=<token> python -c "
import os, json, urllib.request
env = {'jsonrpc':'2.0','id':1,'method':'tools/call',
       'params':{'name':'deploy_task','arguments':{
           'role':'researcher',
           'directive':'CRC media ratios for dark crude remediation',
           'deployed_by':'operator', 'granularity':50}}}
req = urllib.request.Request(
    'http://127.0.0.1:7878/mcp',
    data=json.dumps(env).encode(),
    headers={'Content-Type':'application/json',
             'Authorization':f'Bearer {os.environ[\"PHASESHIFT_AUTH_TOKEN\"]}'},
    method='POST')
print(urllib.request.urlopen(req).read().decode())
"
```

The drone will claim the task, generate three orthogonal queries
via Ollama, scrape the web, extract per-page, synthesize one dense
block, ingest into PSE's vector store, generate a bounded follow-up
topic, push it back onto the queue, and update the task to
`completed`. Subsequent drones pick up the follow-up.

## Coordination primitives

| Primitive | What it does |
|---|---|
| Vector Entanglement | Drone queries PSE recall before generating search queries, uses sibling-drone topics as repellant context so Ollama generates orthogonal angles. Decentralized, no central planner. |
| GPU mutex | Single Ollama per machine = single lease. Drones acquire via `gpu_acquire` MCP tool, exponential backoff on contention. Substrate side auto-expires leases past 15 min so a crashed drone can't hostage the GPU. |
| Bounded drift | Each drone generates one follow-up topic per completion, max 3 drift hops from the root deploy. Dedup check via PSE recall: skip if any hit scores > 0.3 (we already have coverage). |
| Heartbeat sweeper | Drones heartbeat every 10s while working. PSE-side sweeper reclaims claimed tasks with no heartbeat past 90s, resetting them to `queued`. Drone crashes don't strand work. |

## What this drone is NOT

- A general-purpose web agent. The pipeline is research-shaped:
  search → scrape → extract → synthesize → ingest. Other shapes
  (transactional ops, multi-step API workflows) need a different
  drone class.
- A standalone tool. The drone is one half of a swarm; the other
  half is the substrate at PhaseShift Engine + the Command Center
  UI at [Context-Continuum/command-center](https://github.com/Context-Continuum/command-center).

## Drone classes

| Class | Purpose |
|---|---|
| Research drone | Autonomous web-research worker — generates orthogonal queries, scrapes pages, Ollama-extracts knowledge, map-reduce synthesizes into one dense vector block per topic |
| Finance drone | *(reserved; not in V0 port)* |

## License

To be determined. Internal use until V0 lands; public license
selected before any contribution surface opens.

---

*Part of [Context Continuum](https://github.com/Context-Continuum)
— operating discipline for multi-agent production systems.*
