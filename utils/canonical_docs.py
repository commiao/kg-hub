"""Shared, model-free document allowlist for both ingestion modes."""
# The canonical document registry. Add new docs here, re-run script.
# `name` is the episode's stable identifier (used for graphiti dedup).
# `desc` shows up in queries via source_description, so make it clear
# this is canonical, not session noise.
# `scope` is the PUSH-hook routing prior (kg_hub_server.CANONICAL_SCOPE mirror):
#   "global"        → eligible in every session / tool / device (the commons)
#   "project:<kw>"  → only injected when cwd keyword matches that project
# Persisted onto the Episodic node so the server reads it from the graph; the
# server keeps a built-in fallback for docs not (re-)ingested through here yet.
CANONICAL_DOCS = [
    {
        "path": "DESIGN.md",
        "name": "kg-hub-canonical-DESIGN",
        "desc": "kg-hub-canonical: DESIGN.md — locked architecture decisions and project motivation",
        "scope": "project:kg-hub",
    },
    {
        "path": "ROADMAP.md",
        "name": "kg-hub-canonical-ROADMAP",
        "desc": "kg-hub-canonical: ROADMAP.md — 4-phase roadmap with gates",
        "scope": "project:kg-hub",
    },
    {
        "path": "docs/PHASE-3-REPORT.md",
        "name": "kg-hub-canonical-PHASE-3-REPORT",
        "desc": "kg-hub-canonical: PHASE-3-REPORT.md — phase 3 delivery report",
        "scope": "project:kg-hub",
    },
    {
        "path": "docs/OBSERVATION-PHASE.md",
        "name": "kg-hub-canonical-OBSERVATION-PHASE",
        "desc": "kg-hub-canonical: OBSERVATION-PHASE.md — ingest filter shadow-phase guide",
        "scope": "project:kg-hub",
    },
    {
        "path": "docs/ONBOARDING.md",
        "name": "kg-hub-canonical-ONBOARDING",
        "desc": "kg-hub-canonical: ONBOARDING.md — self-service integration guide for new sources",
        "scope": "global",
    },
    {
        "path": "docs/AGENT-TOOL-DISCOVERY.md",
        "name": "kg-hub-canonical-AGENT-TOOL-DISCOVERY",
        "desc": "kg-hub-canonical: AGENT-TOOL-DISCOVERY.md — meta rule for agent self-awareness, MCP vs Skill 双轨 (2026-06-14 lesson)",
        "scope": "global",
    },
    {
        "path": "docs/INVESTIGATION-RULES.md",
        "name": "kg-hub-canonical-INVESTIGATION-RULES",
        "desc": "kg-hub-canonical: INVESTIGATION-RULES.md — meta rule for evidence self-check: MAX not COUNT / 分布≠真相 / 分层验证 / 配置在+数据断=静默失效 (2026-08-20 lesson)",
        "scope": "global",
    },
]
