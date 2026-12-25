"""
kg-hub MCP server — expose the Graphiti KG to AI tools via MCP stdio.

Tools exposed:
  - kg_search(query)         : natural-language search over edges; returns facts
  - kg_node_neighbors(name)  : find a node by name, return its 1-hop neighbors
  - kg_path_between(a, b)    : try to find a path between two named nodes
  - kg_episode_search(query) : full-text search over raw episodes (capsules etc.)
  - kg_stats()               : node / edge counts for sanity check

Backend: FalkorDB (Docker container `kg-hub-falkordb`).
  - Graphiti FalkorDB schema uses *direct* edges (a:Entity)-[:RELATES_TO]->(b:Entity),
    unlike Kuzu which reified edges as (Entity)-[:RELATES_TO]->(RelatesToNode_)-[:RELATES_TO]->(Entity).
  - All Cypher goes through driver.execute_query() instead of reaching into the
    underlying graph object — keeps us provider-agnostic for future migrations.

Launch (stdio mode, for Claude Code / Cursor / Codex):
    python /Users/mac/work-ai/kg-hub/mcp_server.py

Settings.json snippet:
    {
      "mcpServers": {
        "kg-hub": {
          "command": "/Users/mac/work-ai/kg-hub/spike-graphiti/.venv/bin/python",
          "args": ["/Users/mac/work-ai/kg-hub/mcp_server.py"]
        }
      }
    }
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid as uuidlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kg_hub_env import load_kg_hub_env
load_kg_hub_env(override=True)

import httpx
from mcp.server.fastmcp import FastMCP


# ---------- HTTP client config for write path (Phase 3.B) ----------
# kg_add_episode is a thin wrapper that POSTs to kg_hub_server's /api/ingest.
# This guarantees the SAME auth / idempotency / writer_lock pipeline whether
# the write originates from MCP (this tool) or HTTP curl (OpenClaw / others).
KG_HUB_URL = os.environ.get("KG_HUB_URL", "http://127.0.0.1:8080")
KG_HUB_API_TOKEN = os.environ.get("KG_HUB_API_TOKEN")

# 只读设备(T-0052)。服务端的 scoped token 本来就会把写请求挡成 403 —— 这里不注册
# 写工具是为了**别让对面先看见再被拒**:一个列在工具表里、点下去必失败的工具，
# 比没有这个工具更糟(它看起来像在处理一种情况)。
# 安全边界在服务端，不在这里：这个开关只影响"露不露出来"。
READONLY = os.environ.get("KG_HUB_MCP_READONLY", "0").strip().lower() in ("1", "true", "yes")


def write_tool(fn):
    """只读模式下不注册；否则与 @mcp.tool() 等价。"""
    return fn if READONLY or os.getenv("KG_HUB_PLAN_B") == "active" else mcp.tool()(fn)

# ---------- Client-side unreachable alert (L3 monitoring) ----------
# If kg-hub is unreachable/timing out from where the MCP runs, proactively push a
# Feishu alert. This is the client-vantage watcher (lives off the NAS), complementary
# to the NAS sidecar + VPS probe. Cooldown prevents spam.
import time as _time  # noqa: E402

KG_HUB_FEISHU_WEBHOOK = os.environ.get("KG_HUB_FEISHU_WEBHOOK", "").strip()
_alert_last: dict[str, float] = {}
_ALERT_COOLDOWN_SEC = 600  # at most one alert per kind per 10 min


def _looks_unreachable(exc: Exception) -> bool:
    s = f"{type(exc).__name__}: {exc}".lower()
    return any(k in s for k in (
        "connect", "timeout", "timed out", "refused", "unreachable",
        "cannot assign", "reset by peer", "name or service",
    ))


async def _alert_unreachable(where: str, exc: Exception) -> None:
    if not KG_HUB_FEISHU_WEBHOOK:
        return
    now = _time.time()
    if now - _alert_last.get(where, 0.0) < _ALERT_COOLDOWN_SEC:
        return
    _alert_last[where] = now
    text = (
        f"🔴 kg-hub MCP 连不上\n位置: {where}\nKG_HUB_URL: {KG_HUB_URL}\n"
        f"错误: {type(exc).__name__}: {str(exc)[:200]}"
    )
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            await c.post(KG_HUB_FEISHU_WEBHOOK, json={"msg_type": "text", "content": {"text": text}})
    except Exception:
        pass


# ---------- HTTP client to kg_hub_server (all reads go through the API) ----------
# Previously this MCP opened a direct FalkorDB connection via Graphiti for every
# read. After the NAS migration that path is a chatty Redis-protocol session over
# tailscale that stalls when the relay flaps. Now every read is one HTTP GET to
# kg_hub_server, which runs the query on localhost FalkorDB (NAS) and returns one
# JSON response — a single tolerant round-trip. (kg_add_episode was already HTTP.)
async def _http_get(path: str, **params) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {KG_HUB_API_TOKEN}"} if KG_HUB_API_TOKEN else {}
    # Reads are idempotent, so retry across transient blips. The Mac↔NAS tailscale
    # relay flaps for a second or two at a time; a single attempt then both fails the
    # query AND fires a false "连不上" alert. Fast connect timeout (5s) so a blip fails
    # quickly and the retry (1s, 2s backoff) usually sails through. Only alert after
    # all attempts are exhausted — i.e. kg-hub is genuinely unreachable, not flapping.
    timeout = httpx.Timeout(20.0, connect=5.0)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.get(f"{KG_HUB_URL}{path}", params=params, headers=headers)
                r.raise_for_status()
                return r.json()
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
    await _alert_unreachable(f"GET {path}", last_exc)  # type: ignore[arg-type]
    raise last_exc  # type: ignore[misc]


# ---------- MCP server ----------
mcp = FastMCP("kg-hub")


@mcp.tool()
async def kg_search(query: str, num_results: int = 10) -> list[dict[str, Any]]:
    """
    Semantic search over the knowledge graph edges (facts).

    Use when you want to answer "what do I know about X" or
    "how did we resolve Y in the past". Returns a list of fact strings
    each tied to a source-target node pair.

    Args:
        query: Natural-language question, in Chinese or English.
        num_results: How many edges to return (default 10, max 30).

    Returns:
        List of {"fact", "source_node_uuid", "target_node_uuid", "valid_at",
        "invalid_at", "expired_at", "created_at"} dicts. Facts retired by
        governance (all backing episodes archived) are never returned. A
        non-null invalid_at means graphiti judged the fact superseded; that
        judgement is often wrong, so such facts are kept — weigh them, don't
        drop them blindly.
    """
    # /api/search_semantic = vector-only graphiti edge search (semantic recall,
    # no slow bm25 fulltext). Falls back to literal /api/search if it errors.
    try:
        data = await _http_get("/api/search_semantic", q=query, num_results=min(num_results, 30))
        if data.get("status") == "ok":
            return data.get("results", [])
    except Exception:
        pass
    data = await _http_get("/api/search", q=query, num_results=min(num_results, 30))
    return data.get("results", [])


@mcp.tool()
async def kg_node_neighbors(name: str, limit: int = 20) -> dict[str, Any]:
    """
    Find an entity by name (fuzzy match) and return its direct neighbors + edge labels.

    Args:
        name: Entity name to look up, e.g. "Cron" or "notify-send.sh".
        limit: Max neighbors to return (default 20).

    Returns:
        {"matched_node": str, "labels": [str], "neighbors": [{"name", "edge", "direction", "fact"}]}
    """
    data = await _http_get("/api/node_neighbors", name=name, limit=int(limit))
    return {
        "matched_node": data.get("matched_node"),
        "labels": data.get("labels", []),
        "neighbors": data.get("neighbors", []),
    }


@mcp.tool()
async def kg_path_between(source: str, target: str, max_hops: int = 4) -> list[list[str]]:
    """
    Find paths between two entities (by name substring match).

    Returns up to 3 paths, each as a list of node names along the path.
    Use when answering "is X related to Y, and how"?

    Args:
        source: Source entity name.
        target: Target entity name.
        max_hops: Maximum path length to consider (default 4).
    """
    data = await _http_get("/api/path_between", source=source, target=target,
                           max_hops=int(max_hops))
    return data.get("paths", [])


@mcp.tool()
async def kg_episode_search(query: str, num_results: int = 5) -> list[dict[str, Any]]:
    """
    Search the raw episodes (capsules / docs as originally ingested).

    Use when kg_search facts are too abstract and you want the original markdown context.

    Args:
        query: Natural-language query.
        num_results: How many episodes to return (max 15).
    """
    data = await _http_get("/api/episode_search", q=query, num_results=int(num_results))
    return data.get("results", [])


@mcp.tool()
async def kg_episode_fetch(uuid: str, max_chars: int = 32000) -> dict[str, Any]:
    """Open an active original by UUID from kg_episode_search. Check dates and units here."""
    return await _http_get("/api/episode", uuid=str(uuidlib.UUID(uuid)),
                           max_chars=max(1, min(max_chars, 64000)))


RAW_READ_TOKEN = os.getenv("KG_HUB_RAW_READ_TOKEN", "").strip()


async def _raw_read(op: str, **params):
    if not RAW_READ_TOKEN:
        raise RuntimeError("raw read permission is not configured")
    async with httpx.AsyncClient(timeout=16, follow_redirects=False, trust_env=False) as client:
        r = await client.post(f"{KG_HUB_URL}/api/raw/{op}", json=params,
                              headers={"Authorization": "Bearer " + RAW_READ_TOKEN})
        r.raise_for_status()
        return r.json()


if RAW_READ_TOKEN and os.getenv("KG_HUB_PLAN_B") == "active":
    @mcp.tool()
    async def kg_raw_search(project: str, query: str, num_results: int = 3,
                            ranked: bool = False, context: str = "") -> list[dict[str, Any]]:
        """First look up recent decisions and fixes by project and identifiers. Space means AND.
        For natural-language queries set ranked=true and optionally supply already-known code
        clues in context. Use kg_episode_search for pre-cutover history. Check units in originals."""
        return (await _raw_read("search", project=project, q=query,
                                num_results=num_results, ranked=ranked, context=context))["results"]

    @mcp.tool()
    async def kg_raw_fetch(project: str, uuid: str) -> dict[str, Any]:
        """Open a kg_raw_search hit. Check the date, source, units and verification status."""
        return (await _raw_read("episode", project=project, uuid=str(uuidlib.UUID(uuid))))["episode"]


@write_tool
async def kg_add_episode(
    content: str,
    source_description: str,
    source_obs_id: str | None = None,
    name: str | None = None,
    reference_time: str | None = None,
) -> dict[str, Any]:
    """
    Write a new episode into the knowledge graph.

    Use this when an AI agent wants to commit information to KG — e.g.
    "save this conversation summary", "record this decision", "remember
    that we fixed X by doing Y". The episode body is processed by
    Graphiti (entity/edge extraction) and merged into the same graph
    that OpenClaw capsules and claude-mem obs live in.

    Idempotency: if (source_description, source_obs_id) was previously
    ingested, returns the existing episode_uuid without re-extracting.

    Args:
        content: Natural-language text. Be specific; Graphiti will extract
            entities and relations from it.
        source_description: Short label identifying who/what is writing.
            Examples: "cursor-manual", "codex-task-summary", "claude-code-decision".
        source_obs_id: Unique-within-source ID for idempotency.
            If omitted, a new UUID is generated (every call becomes unique).
        name: Short episode name (defaults to first 60 chars of content).
        reference_time: ISO 8601 timestamp of when the event happened
            (defaults to now).

    Returns:
        {"status": "ok", "episode_uuid": ..., "nodes": N, "edges": M}
        OR {"status": "skipped", "reason": "duplicate", "episode_uuid": ...}
        OR {"status": "error", "code": ..., "message": ...}
    """
    if not KG_HUB_API_TOKEN:
        return {
            "status": "error",
            "code": "missing_token",
            "message": "KG_HUB_API_TOKEN not set in kg-hub's own .env",
        }

    body = {
        "name": name or (content[:60] + ("…" if len(content) > 60 else "")),
        "episode_body": content,
        "source_description": source_description,
        "reference_time": reference_time
        or datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "source_obs_id": source_obs_id or str(uuidlib.uuid4()),
    }

    # Client timeout MUST be > server lock-wait (180s) so we don't disconnect
    # while server is still holding for the lock. 240s = 180 + ~60s graphiti work.
    try:
        async with httpx.AsyncClient(timeout=240.0) as client:
            r = await client.post(
                f"{KG_HUB_URL}/api/ingest",
                json=body,
                headers={"Authorization": f"Bearer {KG_HUB_API_TOKEN}"},
            )
        return r.json()
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        await _alert_unreachable("kg_add_episode", exc)
        return {
            "status": "error",
            "code": "server_unreachable",
            "message": f"cannot reach kg_hub_server at {KG_HUB_URL}: {exc}. "
            f"Is it running? (python kg_hub_server.py)",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "code": "request_failed",
            "message": f"{type(exc).__name__}: {exc}",
        }


@mcp.tool()
async def kg_stats() -> dict[str, Any]:
    """
    Quick sanity check: total entity / edge / episode counts and top node types.
    """
    data = await _http_get("/api/stats")
    return {
        "entities": data.get("entities", 0),
        "edges": data.get("edges", 0),
        "episodes": data.get("episodes", 0),
    }


if __name__ == "__main__":
    mcp.run()
