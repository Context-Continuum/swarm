#!/usr/bin/env python3
import os
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
"""
=============================================================
  RESEARCH DRONE — Autonomous Web Research Worker
=============================================================
  Ported from the original Claude Memory Engine drone (HTTP API
  at localhost:8080) to PhaseShift Engine's MCP surface (JSON-RPC
  at 127.0.0.1:7878/mcp).

  Architectural primitives unchanged:
    - Vector Entanglement / Boid Flocking Matrix for orthogonal queries
    - GPU mutex serializing concurrent Ollama access across drones
    - Map-reduce synthesis with ABSTRACT-first retrieval structure
    - Quality gates (length, junk-phrase ratio, must-have-concrete-data)
    - Bounded follow-up with dedup check (max 3 drift hops)

  What changed:
    - All `/api/...` HTTP calls swapped for MCP `tools/call` JSON-RPC.
    - Auth: bearer-token on the MCP perimeter + session_token in tool
      arguments. The old triple-header model (X-Monad-Token +
      X-Session-Token + X-Agent-Id) collapsed to one Bearer header.
    - Ollama calls unchanged — still direct HTTP to :11434.

  USAGE:
    # Run a single drone (persistent, polls every 3s for work)
    python research_daemon.py

    # Configure scrape depth (pages per query)
    python research_daemon.py --depth 10

  ENV:
    PHASESHIFT_DAEMON_URL  default http://127.0.0.1:7878/mcp
    PHASESHIFT_AUTH_TOKEN  required — bearer token for the daemon
    OLLAMA_URL             default http://localhost:11434

  See: https://github.com/Context-Continuum/swarm/blob/main/DESIGN.md
=============================================================
"""

import urllib.request
import urllib.parse
import urllib.error
import json
import sys
import re
import datetime
import time
import html


# ─── CONFIG ────────────────────────────────────────────────
MCP_URL       = os.environ.get("PHASESHIFT_DAEMON_URL", "http://127.0.0.1:7878/mcp")
OLLAMA_URL    = os.environ.get("OLLAMA_URL", "http://localhost:11434")
AUTH_TOKEN    = os.environ.get("PHASESHIFT_AUTH_TOKEN", "")
MODEL         = "llama3.2"        # Fast model for bulk processing
SEARCH_DEPTH  = 5                 # Default pages to scrape per query
MAX_DRIFT     = 3                 # Max follow-up hops from original topic
USER_AGENTS   = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/115.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/116.0"
]
LOG_FILE      = os.path.join(os.path.dirname(__file__), "research_daemon.log")

import uuid
AGENT_ID = f"research_{uuid.uuid4().hex[:6]}"

SESSION_TOKEN = None
_RPC_ID = [0]  # monotonic JSON-RPC id counter


# ─── MCP CALL HELPER ──────────────────────────────────────
#
# All daemon-side operations go through this. Wraps the JSON-RPC 2.0
# envelope around a `tools/call` invocation and unwraps the result.
# MCP tools serialize their actual response as a JSON string in
# content[0].text — this helper parses that out and returns the dict.

def mcp_call(tool_name, arguments, timeout=30):
    """Invoke a PSE MCP tool. Returns parsed result dict.

    Raises urllib.error.* on transport failure.
    Raises RuntimeError on JSON-RPC envelope error or malformed
    response.
    """
    _RPC_ID[0] += 1
    envelope = {
        "jsonrpc": "2.0",
        "id": _RPC_ID[0],
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    body = json.dumps(envelope).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    req = urllib.request.Request(MCP_URL, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    outer = json.loads(raw)
    if "error" in outer:
        raise RuntimeError(f"mcp error: {outer['error']}")
    result = outer.get("result")
    if result is None:
        raise RuntimeError(f"mcp response missing result: {raw[:200]}")
    if result.get("isError"):
        # Tool reported a logical error — surface text payload.
        content = result.get("content") or [{}]
        msg = content[0].get("text", "(no text)")
        raise RuntimeError(f"mcp tool error: {msg}")
    content = result.get("content") or []
    if not content:
        return {}
    text = content[0].get("text", "")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Tool returned non-JSON text — surface as raw under known key.
        return {"_raw_text": text}


def register_drone():
    """Register this drone with the PSE daemon and stash the
    session_token. Retries forever on transport failures (daemon may
    not be up yet at drone start)."""
    global SESSION_TOKEN, AGENT_ID
    while True:
        try:
            data = mcp_call("register_drone", {
                "agent_type": "drone",
                "desired_agent_id": AGENT_ID,
            }, timeout=5)
            SESSION_TOKEN = data["session_token"]
            AGENT_ID = data["agent_id"]
            print(f"[{AGENT_ID}] Registered successfully. Token: {SESSION_TOKEN[:8]}")
            break
        except Exception as e:
            print(f"[{AGENT_ID}] Failed to register. Retrying in 5s... {e}")
            time.sleep(5)

register_drone()




# ─── WEB SEARCH (DuckDuckGo HTML scrape - no API key) ─────

def search_duckduckgo(query, max_results=10):
    """Search DuckDuckGo and return a list of result URLs and titles."""
    encoded = urllib.parse.quote_plus(query)
    url = f"https://html.duckduckgo.com/html/?q={encoded}"
    
    import random
    import time
    
    max_retries = 3
    for attempt in range(max_retries):
        jitter = random.uniform(5.0, 15.0) * (attempt + 1)
        time.sleep(jitter)
        ua = random.choice(USER_AGENTS)
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            res = urllib.request.urlopen(req, timeout=10)
            page = res.read().decode("utf-8", errors="ignore")
            if "captcha" not in page.lower() and len(page) > 1000:
                break
            else:
                log(f"  [~] DDG rate limit/captcha hit. Retrying (Attempt {attempt+1}/{max_retries})...")
        except Exception as e:
            log(f"  [!] Search failed (Attempt {attempt+1}): {e}")
            if attempt == max_retries - 1:
                return []

    # Parse result links from DDG HTML
    results = []
    # DDG wraps results in <a class="result__a" href="...">
    pattern = r'<a[^>]*class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>'
    for match in re.finditer(pattern, page, re.DOTALL):
        href = match.group(1)
        title = re.sub(r'<[^>]+>', '', match.group(2)).strip()
        
        # DDG sometimes wraps URLs in a redirect
        if "uddg=" in href:
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            href = parsed.get("uddg", [href])[0]
        
        if href.startswith("http") and title:
            results.append({"url": href, "title": title})
        
        if len(results) >= max_results:
            break

    return results


# ─── WEB SCRAPER ──────────────────────────────────────────

def scrape_page(url):
    """Fetch a web page and extract readable text content."""
    import random
    ua = random.choice(USER_AGENTS)
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        res = urllib.request.urlopen(req, timeout=15)
        raw = res.read().decode("utf-8", errors="ignore")
    except Exception as e:
        return None, str(e)

    # Strip HTML tags, scripts, styles
    text = re.sub(r'<script[^>]*>.*?</script>', '', raw, flags=re.DOTALL)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = html.unescape(text)
    
    # Collapse whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    
    # Intelligently truncate at sentence boundaries near 6000 chars
    if len(text) > 6000:
        truncated = text[:6000]
        # Find the last complete sentence
        last_period = truncated.rfind('.')
        last_exclamation = truncated.rfind('!')
        last_question = truncated.rfind('?')
        
        sentence_end = max(last_period, last_exclamation, last_question)
        if sentence_end > 5000:  # Ensure we don't truncate too aggressively
            text = truncated[:sentence_end + 1]
        else:
            text = truncated  # Fallback to hard truncation if no sentences found

    return text, None


# ─── OLLAMA INTEGRATION ──────────────────────────────────


import contextlib
import random
import time
import uuid

@contextlib.contextmanager
def gpu_lease(AGENT_ID):
    """Acquire the Ollama GPU mutex with exponential backoff on
    contention. Yields the lease token; releases on exit.

    Port note: gpu_acquire now returns `{acquired: bool, ...}` in the
    result body (200 in both cases) rather than 429-on-locked. Caller
    checks `acquired` instead of HTTP status.
    """
    token = None
    attempt = 0
    while True:
        try:
            data = mcp_call("gpu_acquire", {
                "holder": AGENT_ID,
                "session_token": SESSION_TOKEN or "",
            }, timeout=5)
            if data.get("acquired"):
                token = data.get("token")
                break
            # Locked by another drone — fall through to backoff.
        except Exception as e:
            log(f"  [!] GPU semaphore error: {e}")
            time.sleep(2)
            continue

        jitter = random.uniform(0.5, 1.5)
        backoff = min(0.5 * (2 ** attempt), 5.0) + jitter
        log(f"  [GPU] Mutex locked. Backing off {backoff:.2f}s...")
        time.sleep(backoff)
        attempt += 1

    try:
        yield token
    finally:
        if token:
            try:
                mcp_call("gpu_release", {
                    "holder": AGENT_ID,
                    "token": token,
                }, timeout=5)
            except Exception as e:
                log(f"  [!] Failed to release GPU lock: {e}")

def ask_ollama_extract(page_text, research_topic, granularity=0):
    """Ask Ollama to extract relevant knowledge from a scraped page."""
    
    if granularity <= 33:
        format_instruction = "Respond with concise bullet points. Outline style broad concepts only. Keep it high-level."
    elif granularity <= 66:
        format_instruction = "Provide a balanced 1-paragraph summary with 4 technical details. Mix high-level concepts with concrete stats."
    else:
        format_instruction = "Extract as much granular intelligence as possible. Format your extraction as a highly detailed, comprehensive multi-paragraph synthesis with ultimate attention to detail. We want maximum technical depth."

    prompt = f"""SEARCH QUERY (what the user is looking for): {research_topic}

Your job: extract information from ONE specific web page (below) that is directly relevant to the SEARCH QUERY. You are summarizing THIS PAGE only.

Hard rules:
- Only include claims that are actually present in the PAGE CONTENT. Do NOT repeat, assume, or validate any claim from the SEARCH QUERY itself. The SEARCH QUERY is a question, not a source of facts.
- If the PAGE CONTENT does not contain information relevant to the SEARCH QUERY, respond with exactly: NO_RELEVANT_DATA
- Do NOT attribute claims to the page that are not actually in the page. Never reference prior conversations, prior research, or assumed background knowledge.
- Source attribution at the bottom must be the URL of THIS page only.

{format_instruction}

--- PAGE CONTENT ---
{page_text}
--- END ---"""

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "You extract precise technical knowledge from a single web page. Summarize only what the page actually contains. Never fabricate, never infer beyond the text, and never repeat claims from the user's query as if they were findings from the page."},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
    }

    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Agent-Id": AGENT_ID, **({"X-Session-Token": SESSION_TOKEN} if globals().get("SESSION_TOKEN") else {})},
        )
        with gpu_lease(AGENT_ID):
            res = urllib.request.urlopen(req, timeout=120)
            data = json.loads(res.read().decode("utf-8"))
        return data.get("message", {}).get("content", "")
    except Exception as e:
        return f"Error: {e}"


def ask_ollama_synthesize(findings, research_topic, granularity=0):
    """Reduce per-page extracts into ONE dense synthesized block.

    The ONNX embedder truncates every input to 128 tokens (~500 chars) before
    computing the retrieval vector. Anything past that in a block is literally
    invisible to semantic search. This synthesizer enforces an ABSTRACT-FIRST
    structure so the first 500 chars of every synthesized block is a dense,
    keyword-rich concept map covering everything in the full synthesis below.
    That makes the whole block retrievable, not just paragraph one.

    Also suppresses single-source hallucinations by cross-corroborating across
    all supplied findings; fills the HolographicBlock 122 KB payload capacity
    that was ~98% empty in the old 1-block-per-source pattern.
    """
    if not findings:
        return ""

    sources_block = "\n\n".join(
        f"## Source {i+1}: {f.get('title','(untitled)')}\nURL: {f.get('url','')}\n\n{f['content']}"
        for i, f in enumerate(findings)
    )

    if granularity <= 33:
        detail_instruction = "Keep the synthesis under 2000 characters total. Bullet points, high-level."
    elif granularity <= 66:
        detail_instruction = "Target 4000-8000 characters. Mix headlines and concrete details."
    else:
        detail_instruction = "Target 8000-20000 characters. Dense multi-paragraph synthesis with all concrete technical details preserved: function signatures, numbers, error messages, code snippets."

    prompt = f"""RESEARCH TOPIC (what the user is looking for): {research_topic}

Below are extracts from {len(findings)} independent web sources on this topic. Synthesize them into ONE dense reference document.

STRUCTURE (mandatory, in this exact order):

1. A single line starting with "ABSTRACT: " followed by an EXHAUSTIVE dual-termed enumeration of technical terms from the sources. Target 40-70 distinct keyword phrases, comma-separated, ~600-900 characters.

     DUAL-TERM RULE: for every concept you include, cover BOTH the specific identifier AND the general/colloquial vocabulary a user might search with. Do not pick one form; include both (or all three) together in the abstract.

     GENERIC DUAL-TERM PATTERNS — apply these patterns to terms that ACTUALLY appear in the SOURCES below:
       - underscore_identifier AND space-separated phrase (e.g. "access_token" AND "access token")
       - product/library name AND its colloquial role (e.g. specific-product-name AND "push notification gateway")
       - function/method name AND what it does (e.g. "showNotification()" AND "display banner notification")
       - file extension AND file type (e.g. ".csv" AND "comma-separated values")
       - error string AND human-readable cause (e.g. "ECONNREFUSED" AND "connection refused")
       - protocol acronym AND expanded form (e.g. "VAPID" AND "Voluntary Application Server Identification")
       - container/process name AND its colloquial role

     CRITICAL ANTI-CONTAMINATION RULE: every keyword in the ABSTRACT must derive from the SOURCE EXTRACTS BELOW for THIS research topic. Do NOT import vocabulary from unrelated domains. If a term does not appear (verbatim or as a near-synonym of something) in the sources, it does not belong in the abstract. The ABSTRACT is a fingerprint of THIS document, not a generic glossary.

     Err heavily on the side of over-enumeration. Too many keywords is fine; too few loses retrieval coverage when agents search with plausible-but-different vocabulary. No prose, no sentences. Just comma-separated terms.

2. A "## Full Synthesis" heading, then the multi-source synthesis. Merge overlapping claims across sources (do not repeat when multiple sources say the same thing). Preserve concrete details: function signatures, numbers, error messages, code snippets, CLI flags.

3. A "## Sources" heading, then each URL on its own line, numbered matching the order above.

Hard rules:
- Only include claims that are actually present in the source extracts. Do NOT invent, infer beyond the text, or echo the RESEARCH TOPIC string as if it were a finding from the pages.
- If two sources contradict, note the disagreement ("Source 2 says X; Source 4 says Y") rather than silently choosing one.
- If fewer than half the sources contain genuinely relevant info, synthesize what is there and explicitly flag the thin coverage in the ABSTRACT line.

{detail_instruction}

--- SOURCES ---
{sources_block}
--- END SOURCES ---"""

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "You synthesize multiple web sources into one dense reference document. Always begin with a keyword-dense ABSTRACT line engineered for embedding-based retrieval. Never fabricate; only combine and reconcile what the sources actually say."},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
    }

    def _call(p):
        """Single ollama chat call for the synthesizer. Returns content string or 'Error: ...'."""
        try:
            req = urllib.request.Request(
                f"{OLLAMA_URL}/api/chat",
                data=json.dumps(p).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Agent-Id": AGENT_ID, **({"X-Session-Token": SESSION_TOKEN} if globals().get("SESSION_TOKEN") else {})},
            )
            with gpu_lease(AGENT_ID):
                res = urllib.request.urlopen(req, timeout=240)
                data = json.loads(res.read().decode("utf-8"))
            return data.get("message", {}).get("content", "")
        except Exception as e:
            return f"Error: {e}"

    content = _call(payload)

    # Length-match retry: if the caller asked for medium/high granularity but
    # the model under-delivered, push back once with an explicit expansion
    # directive. Prevents silent under-delivery at granularity >33.
    min_expected = 5000 if granularity > 66 else (3000 if granularity > 33 else 0)
    if (
        min_expected
        and content
        and not content.startswith("Error:")
        and len(content) < min_expected
    ):
        retry_suffix = (
            f"\n\n[RETRY DIRECTIVE — the previous response was only {len(content)} "
            f"characters; this is well below the >={min_expected} characters expected "
            f"for granularity={granularity}. Expand SIGNIFICANTLY. Preserve every "
            f"specific detail from every source: function signatures, error messages, "
            f"code snippets, design trade-offs, contradictions between sources. Do NOT "
            f"summarize, compress, or drop content. If a source includes a code example, "
            f"include it verbatim in the synthesis. If a source names specific functions "
            f"or types, keep those names. Aim for at least {min_expected} characters of "
            f"dense technical content. Keep the same three-section structure (ABSTRACT, "
            f"## Full Synthesis, ## Sources).]"
        )
        retry_payload = {
            "model": payload["model"],
            "messages": [
                payload["messages"][0],
                {"role": "user", "content": payload["messages"][1]["content"] + retry_suffix},
            ],
            "stream": False,
        }
        retry_content = _call(retry_payload)
        if (
            retry_content
            and not retry_content.startswith("Error:")
            and len(retry_content) > len(content)
        ):
            content = retry_content

    return content


def fetch_entanglement_context(topic):
    """Fetch recent Swarm memory blocks to map overlapping research
    trajectories. Used by the Boid Flocking Matrix to push this drone
    toward orthogonal queries vs siblings.

    Port note: PSE's `recall` MCP tool returns `{"results": [...]}`
    where each hit has top-level `text` + `score` + `similarity` +
    payload fields, not the CME `{"matches": [{"topic": ...,
    "content": ...}]}` shape. We extract topic-like signals from the
    recalled hit text or payload.

    2026-05-11 port-bug fixes:
      (1) The previous code read `data.get("hits", [])` — PSE actually
          returns `results`, not `hits`. That mismatch meant the
          function ALWAYS returned empty, so flocking never fired
          regardless of how many sibling blocks were in the store.
      (2) The prior `min_score=0.5` gate was calibrated for BGE-768
          dense embeddings (scores ~0.5-0.9 for related text). On
          HashEmbedder (384d keyword-bag), even topically-identical
          text scores ~0.2-0.6 and "same domain, different angle"
          content goes negative. Gate is dropped; recall is already
          sorted by score (best first), and the LLM's own discretion
          handles the entanglement weighting from there.
    """
    try:
        data = mcp_call("recall", {
            "query": topic,
            "limit": 3,
        }, timeout=5)
        # PSE returns `results`; CME-era code looked for `hits`. Keep
        # `hits` as a fallback in case a future PSE response shape
        # restores it, but prefer `results`.
        hits = data.get("results") or data.get("hits") or []
        # Extract topic-like signals — title from payload if available,
        # else first 80 chars of recalled text.
        overlap_vectors = []
        for h in hits:
            payload = h.get("payload") or {}
            topic_str = payload.get("topic") or payload.get("title") \
                or (h.get("text", "") or "")[:80]
            if topic_str:
                overlap_vectors.append(topic_str)
        return " | ".join(overlap_vectors)
    except Exception as e:
        log(f"  [!] Entanglement fetch failed (Drone operating in isolation): {e}")
        return ""

def ask_ollama_generate_queries(topic, entanglement_context=""):
    """Ask Ollama to generate diverse, mathematically orthogonal search queries."""
    
    entanglement_prompt = ""
    if entanglement_context:
        entanglement_prompt = f"""
[VECTOR ENTANGLEMENT ACTIVE - Boid Flocking Matrix]
Your sibling drones in the hive have already successfully traversed and mapped the following related concepts:
{entanglement_context}

[SEPARATION PARADIGM ENFORCED]
You MUST apply logical geometric separation! DO NOT generate search queries that overlap with the specific knowledge above. Attack this objective through completely orthogonal conceptual angles to ensure the Swarm does not perform redundant work!
"""

    prompt = f"""Generate 3 different web search queries to research this overarching objective thoroughly:
"{topic}"
{entanglement_prompt}
Requirements:
- Each query should approach the topic from a different angle
- Include technical/scientific terms where appropriate
- Make them specific enough to find useful results

Return ONLY the queries, one per line, no numbering or bullets."""

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "You generate precise, orthogonal web search queries. Return only the queries, nothing else."},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
    }

    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Agent-Id": AGENT_ID, **({"X-Session-Token": SESSION_TOKEN} if globals().get("SESSION_TOKEN") else {})},
        )
        with gpu_lease(AGENT_ID):
            res = urllib.request.urlopen(req, timeout=60)
        data = json.loads(res.read().decode("utf-8"))
        content = data.get("message", {}).get("content", "")
        queries = [q.strip() for q in content.strip().split("\n") if q.strip()]
        return queries[:3]
    except Exception as e:
        log(f"  [!] Query generation failed: {e}")
        return [topic]


# ─── VECTOR DB INGEST ─────────────────────────────────────

# Minimum quality thresholds for ingestion
MIN_CONTENT_LENGTH = 100       # Reject trivially short extractions
MAX_JUNK_RATIO = 0.5           # Reject if >50% of content is boilerplate phrases

JUNK_PHRASES = [
    "no specific", "not mentioned", "no direct information",
    "there is no", "none mentioned", "n/a", "not applicable",
    "no relevant data", "no data available", "cannot determine",
]

def ingest_finding(content, topic, source_url="", title=""):
    """Ingest a research finding into the Monad Vector DB with quality gate."""
    # Quality Gate 1: Minimum length
    if len(content.strip()) < MIN_CONTENT_LENGTH:
        log(f"  [GATE] Rejected: Content too short ({len(content)} chars)")
        return False

    # Quality Gate 2: Junk phrase ratio
    content_lower = content.lower()
    junk_hits = sum(1 for phrase in JUNK_PHRASES if phrase in content_lower)
    lines = content.strip().split('\n')
    if len(lines) > 0 and junk_hits / max(len(lines), 1) > MAX_JUNK_RATIO:
        log(f"  [GATE] Rejected: Too many junk phrases ({junk_hits}/{len(lines)} lines)")
        return False

    # Quality Gate 3: Must contain at least one concrete data point
    has_number = bool(re.search(r'\d+\.?\d*', content))
    has_technical = bool(re.search(r'[A-Z]{2,}|[a-z]+_[a-z]+|\d+[°%]', content))
    if not has_number and not has_technical:
        log(f"  [GATE] Rejected: No concrete data points found")
        return False

    full_content = content
    if source_url:
        full_content += f"\n(Source: {source_url})"

    encoded_topic = f"Research: {topic[:40]}... | {title[:40]}" if title else f"Research: {topic[:80]}"

    # Port note: CME's `/api/ingest` took `{topic, payload, tags}` where
    # `payload` was the text body. PSE's `store_memory` takes `text` for
    # the body + `payload` for structured metadata. Topic + tags + source
    # ride inside the payload dict so they're queryable in recalls.
    try:
        mcp_call("store_memory", {
            "text": full_content,
            "importance": 0.7,  # research findings are above default
            "payload": {
                "topic": encoded_topic,
                "tags": ["research", "swarm", "drone"],
                "source_url": source_url,
                "source_title": title,
                "agent_id": AGENT_ID,
                "session_token": SESSION_TOKEN,
            },
        }, timeout=10)
        return True
    except Exception as e:
        log(f"  [!] Ingest failed: {e}")
        return False


# ─── LOGGING ──────────────────────────────────────────────

LOGGING_TO_FILE = True

import sys
try:
    sys.stdout.reconfigure(encoding='utf-8')
except AttributeError:
    pass

def log(msg):
    """Print to console and optionally write to log file safely."""
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    line = f"[{timestamp}] {msg}"
    
    # Force safe printing even if stdout is bound to a cp1252 background pipe wrapper
    safe_line = str(line).encode(sys.stdout.encoding or 'cp1252', errors='replace').decode(sys.stdout.encoding or 'cp1252')
    print(safe_line, flush=True)
    
    if LOGGING_TO_FILE:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


# ─── MAIN RESEARCH PIPELINE ──────────────────────────────

def research(topic, depth=SEARCH_DEPTH, drift_depth=0, original_topic=None, granularity=0):
    if original_topic is None:
        original_topic = topic
    """Full autonomous research pipeline."""
    log("=" * 60)
    log(f"  RESEARCH DAEMON - Starting")
    log(f"  Topic: {topic}")
    log(f"  Depth: {depth} pages per query")
    log("=" * 60)

    # Step 1: Generate diverse search queries (with Flocking Matrix active)
    log("")
    log("[1/4] Establishing Swarm Vector Entanglement...")
    entanglement_context = fetch_entanglement_context(topic)
    if entanglement_context:
        log(f"  [+] Hive coordinates locked. Applying repellant separation to avoid: {entanglement_context[:70]}...")
    else:
        log(f"  [+] Isolated trajectory. No swarming collisions detected.")

    log("[1.5/4] Generating orthogonal search queries with Ollama...")
    queries = ask_ollama_generate_queries(topic, entanglement_context)
    for i, q in enumerate(queries, 1):
        log(f"  Query {i}: {q}")

    # Step 2: Search the web
    log("")
    log("[2/4] Searching the web via DuckDuckGo...")
    all_results = []
    seen_urls = set()
    for q in queries:
        results = search_duckduckgo(q, max_results=depth)
        for r in results:
            if r["url"] not in seen_urls:
                seen_urls.add(r["url"])
                all_results.append(r)
                log(f"  Found: {r['title'][:60]}...")

    all_results = all_results[:MAX_DEPTH]
    log(f"  Total unique pages limited to depth: {len(all_results)}")
    
    if not all_results:
        log("  [!] No search results found. Synthesizing internal LLM theory instead...")
        prompt = f"(Synthesize technical data without external context) Design a highly theoretical and dense architectural research paper on this topic: {topic}. Output ONLY the precise technical research."
        extraction = ask_ollama_extract(prompt, topic, granularity=granularity)
        findings = [{"content": extraction, "url": "llm-internal-synthesis", "title": f"Synthesis: {topic}"}]
    else:
        # Step 3: Scrape and extract knowledge
        log("")
        log("[3/4] Scraping pages and extracting knowledge...")
        findings = []
        for i, result in enumerate(all_results, 1):
            url = result["url"]
            title = result["title"]
            log(f"  [{i}/{len(all_results)}] Scraping: {title[:50]}...")
            
            text, err = scrape_page(url)
            if err or not text:
                log(f"    Skipped (error: {err})")
                continue
            
            if len(text.strip()) < 200:
                log(f"    Skipped (too little content)")
                continue

            log(f"    Asking Ollama to extract relevant info...")
            extraction = ask_ollama_extract(text, topic, granularity=granularity)
            
            if "NO_RELEVANT_DATA" in extraction:
                log(f"    No relevant data found on this page.")
                continue
            
            findings.append({
                "content": extraction,
                "url": url,
                "title": title,
            })
            log(f"    Extracted {len(extraction)} chars of findings.")
            
            # Small delay to be respectful to servers
            time.sleep(0.5)

        log(f"  Useful findings: {len(findings)} / {len(all_results)} pages")

    if not findings:
        log("  [!] No relevant findings extracted. Synthesizing internal LLM theory instead...")
        prompt = f"(Synthesize technical data without external context) Design a highly theoretical and dense architectural research paper on this topic: {topic}. Output ONLY the precise technical research."
        extraction = ask_ollama_extract(prompt, topic, granularity=granularity)
        findings = [{"content": extraction, "url": "llm-internal-synthesis", "title": f"Synthesis: {topic}"}]

    # Step 4: Ingest into Vector DB — map-reduce synthesis pattern
    # Per-page extracts above are the "map" step. Here we "reduce" them into
    # ONE dense synthesized block per research topic:
    #   - Corpus bloat: N blocks per topic -> 1 block per topic.
    #   - Hallucination: cross-corroboration across sources suppresses single-
    #     source fabrication.
    #   - Block capacity: fills the HolographicBlock 122 KB payload that was
    #     ~98% empty in the old 1-block-per-source pattern.
    #   - Retrieval: ask_ollama_synthesize enforces an ABSTRACT-first structure
    #     so the first ~500 chars (embedder's 128-token window) is a dense
    #     keyword map covering the entire synthesis body. Without that, content
    #     past paragraph 1 of the block is invisible to semantic search.
    # Fallback: if synthesis fails (LLM error, quality-gate rejection, empty
    # output), we revert to the old per-source ingest so the topic still
    # produces some corpus output rather than nothing.
    log("")
    log("[4/4] Ingesting findings into Monad Vector DB...")
    ingested = 0
    if len(findings) >= 2:
        log(f"  Synthesizing {len(findings)} sources into single dense block...")
        synth_content = ask_ollama_synthesize(findings, topic, granularity=granularity)
        synth_ok = (
            synth_content
            and "NO_RELEVANT_DATA" not in synth_content
            and not synth_content.startswith("Error:")
        )
        if synth_ok:
            combined_urls = "; ".join(f.get("url", "") for f in findings if f.get("url"))
            synth_title = f"Synthesis ({len(findings)} sources): {topic[:60]}"
            ok = ingest_finding(synth_content, topic, combined_urls, synth_title)
            if ok:
                ingested += 1
                log(f"  Ingested synthesis block ({len(synth_content)} chars, {len(findings)} sources)")
            else:
                log(f"  Synthesis rejected by quality gate; falling back to per-source ingest")
                synth_ok = False
        else:
            log(f"  Synthesis empty or errored; falling back to per-source ingest")

        if not synth_ok:
            for f in findings:
                if ingest_finding(f["content"], topic, f["url"], f.get("title", "")):
                    ingested += 1
                    log(f"  Ingested: {f['title'][:50]}...")
                else:
                    log(f"  Failed:   {f['title'][:50]}...")
    else:
        # 0 or 1 findings: no value in synthesis, ingest what we have.
        for f in findings:
            ok = ingest_finding(f["content"], topic, f["url"], f.get("title", ""))
            if ok:
                ingested += 1
                log(f"  Ingested: {f['title'][:50]}...")
            else:
                log(f"  Failed:   {f['title'][:50]}...")

    # Step 5: Controlled Follow-Up (Bounded Drift)
    # Generate ONE closely related follow-up topic per completion.
    # Constraints:
    #   - Max 3 hops from the original topic (drift_depth counter)
    #   - Check Monad first: if we already have coverage (score > 0.3), skip
    #   - Follow-up must stay anchored to the original research objective
    #   - Linear chain only (1 follow-up, no branching)
    follow_up_topic = None
    if drift_depth < MAX_DRIFT and ingested > 0:
        log("")
        log(f"[5/5] Generating bounded follow-up (depth {drift_depth + 1}/{MAX_DRIFT})...")
        try:
            combined = "\n".join(f["content"][:300] for f in findings[:3])
            prompt = f"""Based on these research findings about "{original_topic}", suggest ONE specific follow-up topic that would add the most value. It must be closely related to the original objective — no tangential subjects.

Original objective: {original_topic}
Current research: {topic}

Findings summary:
{combined}

Return ONLY the follow-up search topic, nothing else. Keep it under 15 words."""

            payload = {
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": "You suggest precise, focused follow-up research topics. Stay on-topic."},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
            }
            req = urllib.request.Request(
                f"{OLLAMA_URL}/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Agent-Id": AGENT_ID, **({"X-Session-Token": SESSION_TOKEN} if globals().get("SESSION_TOKEN") else {})},
            )
            with gpu_lease(AGENT_ID):
                res = urllib.request.urlopen(req, timeout=60)
                data = json.loads(res.read().decode("utf-8"))
            candidate = data.get("message", {}).get("content", "").strip().split("\n")[0].strip()

            if candidate and len(candidate) > 5:
                # Dedup check: ask PSE to recall on the candidate; if any
                # hit scores > 0.3, skip — we already have coverage.
                # Port note: PSE returns `results[]` (not `hits[]`) with
                # top-level `score` + `similarity`. 2026-05-11 fix:
                # reading `hits` here was silently returning empty, so
                # the dedup gate was DEAD — every candidate accepted
                # regardless of overlap. That's why drift narrows on
                # one axis even when the next hop is near-identical to
                # an earlier one.
                best_score = 0.0
                try:
                    dedup_data = mcp_call("recall", {
                        "query": candidate,
                        "limit": 1,
                    }, timeout=5)
                    hits = dedup_data.get("results") or dedup_data.get("hits") or []
                    if hits:
                        best_score = hits[0].get("score", 0.0)
                except Exception as e:
                    log(f"  [DEDUP] recall failed (proceeding as if no coverage): {e}")

                if best_score > 0.3:
                    log(f"  [DEDUP] Skipping '{candidate[:50]}...' — substrate already has coverage (score: {best_score:.3f})")
                else:
                    log(f"  [DRIFT] Follow-up accepted: {candidate}")
                    follow_up_topic = candidate
            else:
                log(f"  [DRIFT] No valid follow-up generated.")
        except Exception as e:
            log(f"  [!] Follow-up generation failed: {e}")
    elif drift_depth >= MAX_DRIFT:
        log("")
        log(f"[5/5] Max drift depth reached ({MAX_DRIFT}). Returning to hive.")
    else:
        log("")
        log(f"[5/5] No findings ingested. Skipping follow-up.")

    log("")
    log("=" * 60)
    log(f"  RESEARCH COMPLETE — Ingested: {ingested}, Depth: {drift_depth}/{MAX_DRIFT}")

    # Submit follow-up back to the Hive (Decentralized Swarm Push)
    if follow_up_topic:
        log(f"  ROLLING FOLLOW-UP TO HIVE QUEUE: {follow_up_topic}")
        log("=" * 60)
        try:
            # Directive is the JSON-stringified structured payload the
            # next drone will parse on claim. Same shape as the original
            # CME drone: {t, o, d, g} = target, original, drift, granularity.
            directive = json.dumps({
                "t": follow_up_topic,
                "o": original_topic,
                "d": drift_depth + 1,
                "g": granularity,
                "type": "research",
            })
            mcp_call("deploy_task", {
                "role": "researcher",
                "directive": directive,
                "deployed_by": AGENT_ID,
                "drift_depth": drift_depth + 1,
                "granularity": granularity,
            }, timeout=5)
        except Exception as e:
            log(f"  [!] Failed to push follow-up to hive: {e}")


# ─── ENTRYPOINT ───────────────────────────────────────────

if __name__ == "__main__":
    import random
    import string
    import argparse
    
    parser = argparse.ArgumentParser()
    parser.add_argument("--depth", type=int, default=10, help="Scrape depth configuration mapping")
    args = parser.parse_args()
    
    global MAX_DEPTH
    MAX_DEPTH = args.depth



    CURRENT_TASK_ID = None
    IS_WORKING = False
    def heartbeat():
        """Background thread: every 10s, if working, ping the daemon
        with `heartbeat_task` so the sweeper doesn't reclaim our task.
        Stale-heartbeat threshold on the substrate side is 90s = three
        missed beats."""
        while True:
            if IS_WORKING and CURRENT_TASK_ID:
                try:
                    mcp_call("heartbeat_task", {
                        "task_id": CURRENT_TASK_ID,
                        "agent_id": AGENT_ID,
                        "session_token": SESSION_TOKEN or "",
                    }, timeout=2)
                except Exception as e:
                    with open("diagnostics.log", "a") as err_log:
                        err_log.write(f"\n[HEARTBEAT CRASH] {e}\n")
            time.sleep(10)

    import threading
    threading.Thread(target=heartbeat, daemon=True).start()

    print(f"\n\033[96m[{AGENT_ID}]\033[0m Swarm Research Drone Initialized. [Depth: {MAX_DEPTH}]")
    print(f"\033[96m[{AGENT_ID}]\033[0m Sentient Hive Connection established at {MCP_URL}")
    print(f"\033[96m[{AGENT_ID}]\033[0m Sleeping until Commander issues a target coordinate...\n")

    idle_time = 0
    while True:
        try:
            data = mcp_call("claim_task", {
                "agent_id": AGENT_ID,
                "session_token": SESSION_TOKEN or "",
                "role_filter": "researcher",
                "model_pref": "any",
            }, timeout=5)

            if data.get("terminate"):
                print(f"\n\033[91m[{AGENT_ID}] ☠ KERNEL PURGE DIRECTIVE RECEIVED. EXTINGUISHING DRONE.\033[0m")
                sys.exit(0)

            # An empty dict means "no task available right now" — same
            # semantic as CME's 204 No-Content.
            if data and data.get("id"):
                CURRENT_TASK_ID = data.get("id")
                task_raw = data.get("goal", "")
                idle_time = 0

                # Parse robustly. Directive may be plain text OR a
                # JSON-stringified `{t, o, d, g}` structure (the shape
                # this drone uses for follow-up deploys).
                target_topic = task_raw
                original_topic = task_raw
                drift_depth = int(data.get("drift_depth", 0))
                granularity = int(data.get("granularity", 0))
                try:
                    if task_raw.startswith("{") and task_raw.endswith("}"):
                        parsed = json.loads(task_raw)
                        if isinstance(parsed, dict) and "t" in parsed and "o" in parsed and "d" in parsed:
                            target_topic = parsed["t"]
                            original_topic = parsed["o"]
                            drift_depth = int(parsed["d"])
                            granularity = int(parsed.get("g", 0))
                except Exception:
                    pass  # Fallback to standard 0-depth text directive

                print(f"\n\033[92m[>>>] NEW TARGET ACQUIRED\033[0m")
                if drift_depth > 0:
                    print(f"[{AGENT_ID}] Deploying to sub-coordinate (Depth {drift_depth}): {target_topic[:50]}...")
                else:
                    print(f"[{AGENT_ID}] Deploying to ROOT coordinate: {target_topic[:50]}...")

                IS_WORKING = True

                research(target_topic, SEARCH_DEPTH, drift_depth=drift_depth,
                         original_topic=original_topic, granularity=granularity)

                try:
                    mcp_call("update_task", {
                        "task_id": CURRENT_TASK_ID,
                        "agent_id": AGENT_ID,
                        "session_token": SESSION_TOKEN or "",
                        "status": "completed",
                    }, timeout=5)
                except Exception:
                    pass

                IS_WORKING = False
                CURRENT_TASK_ID = None

                print(f"\033[92m[{AGENT_ID}]\033[0m Target assimilated. Returning to Hive...")
            else:
                idle_time += 3
                if idle_time % 30 == 0:
                    print(f"\n\033[93m[{AGENT_ID}] Swarm idling, waiting for Commander...\033[0m")

        except Exception as e:
            # SAFETY BOUND: Connection/timeout errors are normal network
            # drops; only print unexpected ones to the console. All go
            # to diagnostics.log.
            timestamp = datetime.datetime.now().strftime("%H:%M:%S")
            err_str = str(e)
            if ("HTTP Error" not in err_str
                    and "Connection" not in err_str
                    and "WinError 10061" not in err_str
                    and "URLError" not in err_str):
                print(f"\n\033[93m[!] Drone encountered a silent fault (Connection/Timeout). Retrying...\033[0m")

            import traceback
            with open("diagnostics.log", "a") as err_log:
                err_log.write(f"\n[{timestamp}] DRONE FAULT: {e}\n")
                err_log.write(traceback.format_exc())

        time.sleep(3.0)
