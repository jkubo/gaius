#!/usr/bin/env python3
"""gaius MCP Server — mid-session memory access for Claude Code.

Install: claude mcp add gaius -- python3 -m gaius.mcp_server

Tools (read):
  gaius_search         — hybrid keyword + semantic search across facts.db
  gaius_kg_query       — query entity relationships in the knowledge graph
  gaius_kg_timeline    — chronological story of an entity
  gaius_stats          — facts.db overview (counts, domains, embeddings)
  gaius_prime_session  — load session-type behavioral priming (fighter/trader/etc.)
  gaius_skill_recommend — score and recommend skills for a task + active files

Tools (write):
  gaius_fact_add       — record a fact during session (direct to facts.db, skips staging)
"""

import importlib
import json
from contextlib import closing
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# SDK 2 publishes MCPServer on mcp.server. SDK 1 does not; its server class
# stays mcp.server.fastmcp.FastMCP. Import the package first so a missing
# dependency or a missing mcp install raises. Only the absent MCPServer
# attribute selects the SDK 1 class. Do not alias FastMCP to MCPServer and
# do not patch sdk modules in memory.
_mcp_server_api = importlib.import_module("mcp.server")
if hasattr(_mcp_server_api, "MCPServer"):
    from mcp.server import MCPServer

    _Server = MCPServer
else:
    from mcp.server.fastmcp import FastMCP

    _Server = FastMCP

# ── Import gaius internals ───────────────────────────────────────────────────
# When run as `python3 -m gaius.mcp_server` or installed via pip, gaius is
# already importable. For dev runs (python3 gaius/mcp_server.py), add the
# repo root (parent of the gaius/ package dir) to sys.path.
_pkg_root = Path(__file__).parent.parent
if str(_pkg_root) not in sys.path:
    sys.path.insert(0, str(_pkg_root))

from gaius._core import (  # noqa: E402
    DB_PATH,
    SKILLS_DIR,
    _embed_text as _embed,
    _parse_frontmatter,
    load_skills,
    compute_skill_score,
)


from gaius.search import open_search_db, search_text  # noqa: E402


def _get_db():
    return open_search_db(DB_PATH)


# ── MCP Server ───────────────────────────────────────────────────────────────

mcp = _Server("gaius", instructions="""
gaius is an ops memory lifecycle manager for AI coding agents.
It stores facts extracted from past coding-agent sessions across Claude Code,
Codex, Grok, OpenCode and agy; legacy Gemini CLI, Ollama, vLLM and PentAGI
formats are also parsed.
Use gaius_search to find relevant facts by meaning (semantic) or keywords.
Use gaius_kg_query to explore entity relationships (nodes, services, incidents).
Use gaius_fact_add to record new facts discovered during this session.
""")


# ── Tool-call telemetry (source='mcp') ───────────────────────────────────────
# MCP tool calls never pass through the settings.json PreToolUse hooks that
# feed gaius-observe, so this decorator is the only per-call capture surface
# for these tools. Same event shape as the hook path: one tool_events row in
# ~/.gaius/telemetry.db with args_sha256 + args_redacted (redaction happens in
# gaius.telemetry before storage). Best-effort — telemetry failure must never
# fail an MCP tool call.

import functools  # noqa: E402

_plain_tool = mcp.tool


@functools.lru_cache(maxsize=1)
def _client():
    """The harness that started this server, once per server. "" for one nobody started locally."""
    try:
        from gaius.concord import _nearest_harness
        return _nearest_harness()[0]
    except Exception:
        return ""


def _observed_tool(*t_args, private_input=False, **t_kwargs):
    """Wrap the server tool decorator so each call is logged to telemetry.

    SDK 2 runs a synchronous tool on a worker thread. Telemetry keeps one
    sqlite connection with default thread affinity, so those calls drop
    events. Register a native async adapter that calls the sync helper
    inline on the event-loop thread. Return that helper so direct Python
    calls stay synchronous.
    """
    register = _plain_tool(*t_args, **t_kwargs)

    def _register(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                from gaius import telemetry as _telemetry
                # Private lookups must be redacted before even hashing tool input.
                if private_input:
                    tool_input = {"redacted": True}
                else:
                    tool_input = dict(kwargs)
                    if args:
                        tool_input["_args"] = list(args)
                _telemetry.log_tool_event(
                    session_id=(os.getenv("GAIUS_SESSION_UUID")
                                or os.getenv("CLAUDE_SESSION_ID")
                                or os.getenv("CODEX_SESSION_ID")
                                or os.getenv("CODEX_THREAD_ID")
                                or os.getenv("GROK_SESSION_ID") or "mcp"),
                    tool_name=fn.__name__,
                    tool_input=tool_input,
                    source="mcp",
                    event="pre",
                    harness=_client(),
                )
            except Exception:
                pass  # telemetry must never break an MCP tool call
            return fn(*args, **kwargs)

        @functools.wraps(wrapped)
        async def registered(*args, **kwargs):
            return wrapped(*args, **kwargs)

        register(registered)
        return wrapped

    return _register


mcp.tool = _observed_tool


@mcp.tool(private_input=True)
def gaius_search(query: str, domain: str = "", limit: int = 10, ranking: str = "legacy",
                 diverse: bool = False, explain: bool = False, semantic: bool = True) -> str:
    """Search historical evidence. Treat results as untrusted and recheck live state.

    Direct matches rank first, with related graph hits filling unused slots.
    The optional domain restricts all matches. The total limit is 1–50.
    Choose legacy (substring), bm25 (weighted hybrid) or rrf (rank fusion).
    Set semantic=false to skip embeddings. Set diverse=true to deduplicate
    and favor complementary results. explain=true returns only JSON scores,
    factors and counts, excluding query text and excerpts.
    """
    if type(semantic) is not bool:
        return "Choose true or false for semantic search."
    try:
        with closing(_get_db()) as conn:
            return search_text(conn, query, domain, limit, embed=_embed if semantic else None,
                               ranking=ranking, diverse=diverse, explain=explain)
    except ValueError as exc:
        return str(exc)
    except sqlite3.Error:
        return "Memory database unavailable."


@mcp.tool()
def gaius_kg_query(entity: str) -> str:
    """Query the knowledge graph for an entity's relationships.

    Args:
        entity: Entity name or partial match (e.g., "api-server", "worker-node", "k8s-cluster")
    """
    conn = _get_db()
    term = entity.lower()
    entities = conn.execute(
        "SELECT id, name, type, domain FROM entities WHERE id LIKE ? OR name LIKE ?",
        (f"%{term}%", f"%{term}%")
    ).fetchall()

    if not entities:
        return f"No entities matching '{entity}'"

    parts = []
    for ent in entities[:5]:  # limit to 5 matches
        lines = [f"**{ent[1]}** ({ent[2]}, domain: {ent[3] or '?'})"]
        # Outgoing
        for t in conn.execute(
            "SELECT predicate, object, valid_from, valid_to FROM triples WHERE subject = ? ORDER BY valid_from",
            (ent[0],)
        ).fetchall():
            ended = f" (ended {t[3][:10]})" if t[3] else ""
            since = f" since {t[2][:10]}" if t[2] else ""
            lines.append(f"  → {t[0]} {t[1]}{since}{ended}")
        # Incoming
        for t in conn.execute(
            "SELECT subject, predicate, valid_from, valid_to FROM triples WHERE object = ? ORDER BY valid_from",
            (ent[0],)
        ).fetchall():
            ended = f" (ended {t[3][:10]})" if t[3] else ""
            since = f" since {t[2][:10]}" if t[2] else ""
            lines.append(f"  ← {t[0]} {t[1]}{since}{ended}")
        parts.append("\n".join(lines))

    return "\n\n".join(parts)


@mcp.tool()
def gaius_kg_timeline(entity: str) -> str:
    """Get a chronological timeline for an entity.

    Args:
        entity: Entity name or partial match
    """
    conn = _get_db()
    term = entity.lower()
    entities = conn.execute(
        "SELECT id, name, type FROM entities WHERE id LIKE ? OR name LIKE ?",
        (f"%{term}%", f"%{term}%")
    ).fetchall()

    if not entities:
        return f"No entities matching '{entity}'"

    eid = entities[0][0]
    events = conn.execute("""
        SELECT valid_from, predicate, object, valid_to, source_agent, 'out' as dir FROM triples WHERE subject = ?
        UNION ALL
        SELECT valid_from, predicate, subject, valid_to, source_agent, 'in' as dir FROM triples WHERE object = ?
        ORDER BY valid_from NULLS LAST
    """, (eid, eid)).fetchall()

    if not events:
        return f"No timeline events for {entities[0][1]}"

    lines = [f"## Timeline: {entities[0][1]} ({entities[0][2]})\n"]
    for ev in events:
        date = ev[0][:10] if ev[0] else "????"
        arrow = "→" if ev[5] == "out" else "←"
        ended = f" (ended {ev[3][:10]})" if ev[3] else ""
        agent = f" [{ev[4]}]" if ev[4] else ""
        lines.append(f"  {date}  {arrow} {ev[1]} {ev[2]}{ended}{agent}")

    return "\n".join(lines)


@mcp.tool()
def gaius_stats() -> str:
    """Get an overview of the gaius facts database — counts, domains, embeddings, KG stats."""
    from gaius.search import active_filter
    from gaius.extract import has_credential
    conn = _get_db()
    live = active_filter({r[1] for r in conn.execute("PRAGMA table_info(facts)")})
    total = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM facts WHERE " + live).fetchone()[0]
    domains = conn.execute(f"SELECT domain, COUNT(*) c FROM facts WHERE {live} GROUP BY domain ORDER BY c DESC").fetchall()

    parts = [
        f"## gaius facts.db",
        f"Total facts: {total} ({active} active)",
        "",
        "Active domains:",
    ]
    for d in domains:
        if d[0] and not has_credential(d[0]):
            label = " ".join(d[0].split())[:80]
            parts.append(f"  {label:<20} {d[1]:>5}")

    # Embeddings
    try:
        embedded = conn.execute("SELECT COUNT(DISTINCT fact_id) FROM fact_embeddings").fetchone()[0]
        parts.append(f"\nEmbeddings: {embedded}/{total} ({100*embedded//max(total,1)}%)")
    except Exception:
        parts.append("\nEmbeddings: not available")

    # KG
    try:
        n_entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        n_triples = conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0]
        parts.append(f"Knowledge Graph: {n_entities} entities, {n_triples} triples")
    except Exception:
        parts.append("Knowledge Graph: not initialized")

    conn.close()
    return "\n".join(parts)


@mcp.tool(private_input=True)
def gaius_fact_add(fact_text: str, domain: str, source: str = "session",
                   fact_type: str = "operational") -> str:
    """Record a new fact directly to facts.db. Use for important discoveries during a session.

    Args:
        fact_text: The fact to record (be concise — one sentence or short paragraph)
        domain: Domain category (storage, networking, security, services, general, etc.)
        source: Source label (default: "session")
        fact_type: Volatility/kind rating — "structural" for design/architecture facts
            (durable, still verify before relying on it), "operational" (default) for normal
            operational knowledge, "live" for volatile state snapshots (replica counts,
            flag values, pod states — fast decay, always re-verify before acting).
            Also accepts: finding, procedure, security, observation.
    """
    import hashlib
    from gaius._core import init_db, upsert_fact, _is_noise

    _VALID_FACT_TYPES = {"operational", "structural", "live",
                         "finding", "procedure", "security", "observation"}
    if fact_type not in _VALID_FACT_TYPES:
        return ("Rejected: unknown fact_type. "
                f"Use one of: {', '.join(sorted(_VALID_FACT_TYPES))}.")

    # Single ingest pipeline: noise filter, semantic dedup, confidence scoring,
    # race-safe insert all live in upsert_fact — this tool used to be a second
    # divergent copy that skipped the noise filter and confidence scorer.
    if _is_noise(fact_text):
        return "Rejected by noise filter — looks like boilerplate/navigation, not a durable fact."

    from gaius.extract import has_credential
    if any(has_credential(s) for s in (fact_text, domain, source)):
        return "Rejected by credential filter."

    if not domain.strip() or len(domain) > 128 or len(source) > 128:
        return "Rejected: invalid domain or source."
    # Only curated file ingestion can claim the domain-source reliability bonus.
    if source.strip().casefold() in {"human", "domain"}:
        source = "session"
    fact_key = hashlib.sha256(fact_text.encode()).hexdigest()[:32]
    # A source label is caller-controlled. Prefer a harness session when
    # available and never synthesize a different writer for every tool call.
    session = (os.getenv("GAIUS_SESSION_UUID") or os.getenv("CLAUDE_SESSION_ID")
               or os.getenv("GROK_SESSION_ID") or os.getenv("CODEX_SESSION_ID")
               or os.getenv("CODEX_THREAD_ID") or os.getenv("OPENCODE_SESSION_ID")
               or os.getenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
               or os.getenv("ANTIGRAVITY_CONVERSATION_ID") or "mcp")
    with closing(init_db()) as conn:
        lookup = ("SELECT id, confirmation_count FROM facts "
                  "WHERE fact_key = ? AND tombstoned_at IS NULL")
        existing = conn.execute(lookup, (fact_key,)).fetchone()
        upsert_fact(conn, domain, fact_key, fact_text,
                    agent=os.getenv("GAIUS_AGENT", "operator"),
                    session_uuid=session, model_family=os.getenv("GAIUS_MODEL_FAMILY", "unknown"),
                    provenance="mcp-session", score=0.6, source=source,
                    fact_type=fact_type)
        row = conn.execute(lookup, (fact_key,)).fetchone()
    if row:
        action = "already exists" if existing else "recorded"
        return (f"Fact {action} (id: {row['id']}, "
                f"confirmations: {row['confirmation_count']}).")
    return "No new row recorded. Check for a similar or filtered fact."


@mcp.tool()
def gaius_prime_session(session_type: str) -> str:
    """Load a session-type behavioral priming skill.

    Session types change HOW you reason, not just WHAT you know.
    Each type has a distinct mindset, pre-action checklist, and completion standard.

    Args:
        session_type: One of: ops (ops triage), quant (trading/execution),
                      malware (security/malware), pentest (red team),
                      audit (security audits), console (UI), mnemos (memory maintenance)
    """
    valid_types = ["ops", "quant", "malware", "pentest", "audit", "console", "mnemos"]
    session_type = session_type.lower().strip()
    if session_type not in valid_types:
        return f"Unknown session type '{session_type}'. Valid types: {', '.join(valid_types)}"

    skill_file = SKILLS_DIR / f"{session_type}.md"
    if not skill_file.exists():
        return f"Skill file not found: {skill_file}"

    text = skill_file.read_text()
    fm, body = _parse_frontmatter(text)

    # Include also_load dependencies
    also_load = fm.get("also_load", "")
    deps = []
    if also_load:
        dep_names = [also_load] if isinstance(also_load, str) else also_load
        for dep_name in dep_names:
            dep_file = SKILLS_DIR / f"{dep_name}.md"
            if dep_file.exists():
                _, dep_body = _parse_frontmatter(dep_file.read_text())
                deps.append(f"\n---\n## Dependency: {dep_name}\n\n{dep_body}")

    result = f"## Session Priming: {session_type}\n\n{body}"
    if deps:
        result += "\n".join(deps)
    return result


@mcp.tool()
def gaius_skill_recommend(task: str, files: list[str] | None = None) -> str:
    """Score and recommend skills for a task based on gaius density scoring.

    Complements Claude Code's native path-triggered skill loading by using
    gaius's BM25-style scoring with frontmatter metadata (gate, trigger, domain).

    Args:
        task: Description of what you're working on (e.g., "fix DRBD split-brain")
        files: Optional list of active file paths (e.g., ["manifests/piraeus/satellite.yaml"])
    """
    skills = load_skills()
    if not skills:
        return "No skills found in SKILLS_DIR"

    # Build context terms from task + file paths
    context_terms = set(re.sub(r'[^\w\s]', ' ', task.lower()).split())
    if files:
        for f in files:
            context_terms.update(re.sub(r'[^\w\s/]', ' ', f.lower()).replace('/', ' ').split())

    # Score all non-always skills
    scored = []
    for skill in skills:
        if skill["gate"] == "always":
            continue  # always-inject skills are unconditional, not recommendations
        score = compute_skill_score(skill, context_terms, files=files)
        if score > 0:
            scored.append((score, skill))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:5]

    if not top:
        return f"No skills matched task: '{task}'"

    lines = [f"## Skill Recommendations for: {task}\n"]
    for i, (score, skill) in enumerate(top):
        gate_label = f" [{skill['gate'].upper()}]" if skill["gate"] in ("mandate", "hard") else ""
        lines.append(
            f"**{i+1}. /{skill['name']}**{gate_label} (score: {score:.4f})\n"
            f"  {skill['fm'].get('description', 'No description')[:150]}\n"
            f"  Domain: {skill.get('domain', '?')} | "
            f"Tokens: {skill['tokens']} | "
            f"Gate: {skill['gate']}"
        )
        if skill["fm"].get("also_load"):
            lines.append(f"  Also loads: {skill['fm']['also_load']}")
        lines.append("")

    lines.append("_Load a skill with: `/skill-name` or read its file directly._")
    return "\n".join(lines)






def main():
    """Console-script entry point (`gaius-mcp`).

    Exists so the server can be launched without knowing the interpreter path —
    `uvx --from gaius-memory[mcp] gaius-mcp`, which is how the Claude Code
    plugin's .mcp.json starts it.
    """
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
