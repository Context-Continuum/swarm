#!/usr/bin/env python3
"""Smoke test for the swarm MCP substrate.

Validates Phase 1 wiring end-to-end through real MCP tool calls, but
skips the heavy lifting (web scrape, Ollama, synthesize) so it runs
in a few seconds. Useful as a pre-flight before running a real drone
against a freshly-deployed PSE daemon.

Exercises:
  1. register_drone           → returns agent_id + session_token
  2. deploy_task              → inserts a researcher task
  3. claim_task               → drone claims it back
  4. heartbeat_task           → drone reports liveness
  5. gpu_acquire / gpu_release → mutex round-trip
  6. update_task              → mark completed
  7. hive_status              → final snapshot

Usage:
  PHASESHIFT_AUTH_TOKEN=<token> python smoke.py

  (token defaults to empty — daemon must be in no-auth mode if unset)
"""
import os
import sys
import json
import time
import uuid
import urllib.request

MCP_URL = os.environ.get("PHASESHIFT_DAEMON_URL", "http://127.0.0.1:7878/mcp")
AUTH_TOKEN = os.environ.get("PHASESHIFT_AUTH_TOKEN", "")

_RPC_ID = [0]


def mcp_call(tool_name, arguments, timeout=10):
    _RPC_ID[0] += 1
    envelope = {
        "jsonrpc": "2.0",
        "id": _RPC_ID[0],
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    req = urllib.request.Request(
        MCP_URL,
        data=json.dumps(envelope).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        outer = json.loads(resp.read().decode("utf-8"))
    if "error" in outer:
        raise RuntimeError(f"mcp error: {outer['error']}")
    result = outer["result"]
    if result.get("isError"):
        msg = (result.get("content") or [{}])[0].get("text", "(no text)")
        raise RuntimeError(f"tool error: {msg}")
    content = result.get("content") or []
    if not content:
        return {}
    text = content[0].get("text", "")
    return json.loads(text) if text else {}


def check(label, cond, detail=""):
    mark = "OK" if cond else "FAIL"
    color = "\033[92m" if cond else "\033[91m"
    print(f"  [{color}{mark}\033[0m] {label}{(' — ' + detail) if detail else ''}")
    return cond


def main():
    print(f"Swarm substrate smoke against {MCP_URL}\n")
    passes = 0
    fails = 0

    def assert_(cond, label, detail=""):
        nonlocal passes, fails
        if check(label, cond, detail):
            passes += 1
        else:
            fails += 1

    # 1. register_drone
    print("[1] register_drone")
    reg = mcp_call("register_drone", {
        "agent_type": "drone",
        "desired_agent_id": f"smoke_{uuid.uuid4().hex[:6]}",
    })
    agent_id = reg.get("agent_id")
    session_token = reg.get("session_token")
    assert_(agent_id is not None and agent_id.startswith("smoke_"),
            "returned agent_id", agent_id or "(none)")
    assert_(session_token is not None and len(session_token) >= 32,
            "returned session_token", f"len={len(session_token or '')}")

    # 2. deploy_task — operator-style deploy
    print("\n[2] deploy_task")
    deploy = mcp_call("deploy_task", {
        "role": "researcher",
        "directive": "smoke test — do not actually research anything",
        "deployed_by": "smoke",
        "granularity": 50,
    })
    task_id = deploy.get("task_id")
    assert_(task_id is not None, "returned task_id", task_id or "(none)")

    # 3. claim_task
    print("\n[3] claim_task")
    claim = mcp_call("claim_task", {
        "agent_id": agent_id,
        "session_token": session_token,
        "role_filter": "researcher",
    })
    assert_(claim.get("id") == task_id,
            "claim returned the task we just deployed",
            f"got={claim.get('id')}")
    assert_(claim.get("goal", "").startswith("smoke test"),
            "claim returned correct directive",
            claim.get("goal", "(empty)")[:60])

    # 4. heartbeat_task
    print("\n[4] heartbeat_task")
    hb = mcp_call("heartbeat_task", {
        "task_id": task_id,
        "agent_id": agent_id,
        "session_token": session_token,
    })
    assert_(hb.get("ok") is True, "heartbeat accepted")

    # 5. gpu_acquire / gpu_release
    print("\n[5] gpu mutex round-trip")
    acq = mcp_call("gpu_acquire", {
        "holder": agent_id,
        "session_token": session_token,
        "timeout_ms": 5000,
    })
    assert_(acq.get("acquired") is True, "first acquire succeeds",
            f"token head={(acq.get('token') or '')[:8]}")
    # Second acquire from a different (registered) drone should fail with locked
    reg2 = mcp_call("register_drone", {"agent_type": "drone"})
    other_id = reg2["agent_id"]
    other_token = reg2["session_token"]
    acq2 = mcp_call("gpu_acquire", {
        "holder": other_id,
        "session_token": other_token,
    })
    assert_(acq2.get("acquired") is False, "second acquire returns locked",
            f"locked_by={acq2.get('locked_by')}")
    rel = mcp_call("gpu_release", {
        "holder": agent_id,
        "token": acq["token"],
    })
    assert_(rel.get("ok") is True, "release accepted")

    # 6. update_task → completed
    print("\n[6] update_task")
    upd = mcp_call("update_task", {
        "task_id": task_id,
        "agent_id": agent_id,
        "session_token": session_token,
        "status": "completed",
        "result_summary": "smoke complete",
    })
    assert_(upd.get("ok") is True, "update accepted",
            f"terminal_state={upd.get('terminal_state')}")

    # 7. hive_status snapshot
    print("\n[7] hive_status")
    status = mcp_call("hive_status", {})
    agents = status.get("agents") or []
    queue = status.get("queue") or []
    assert_(any(a.get("agent_id") == agent_id for a in agents),
            "hive shows our drone registered",
            f"agents={len(agents)}")
    assert_(any(t.get("id") == task_id and t.get("status") == "completed"
                for t in queue),
            "hive shows our task as completed",
            f"queue size={len(queue)}")
    # Session validation gate: claim with bad token must fail
    print("\n[8] session validation gate (negative test)")
    try:
        bad = mcp_call("claim_task", {
            "agent_id": agent_id,
            "session_token": "definitely-not-a-real-token",
            "role_filter": "researcher",
        })
        assert_(False, "claim with bad session token should have failed",
                f"got: {bad}")
    except RuntimeError as e:
        assert_("session-token" in str(e).lower() or "validation" in str(e).lower(),
                "bad session token rejected with expected error",
                str(e)[:80])

    print(f"\n══════════ {passes} pass / {fails} fail ══════════")
    sys.exit(0 if fails == 0 else 1)


if __name__ == "__main__":
    main()
