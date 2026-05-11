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

V0 design phase. Code lands as the substrate-side MCP tools
ship in PhaseShift Engine. See DESIGN.md § Implementation phases
for the porting plan.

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
