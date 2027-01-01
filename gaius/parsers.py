"""gaius session-format adapters.

Each supported coding/inference agent records transcripts in its own layout;
this module turns each into the gaius "event" dicts the staging pipeline
consumes. To add support for a new agent, add a parse_*_events() here and wire
it into gaius._core.cmd_retire (dispatch + auto-scan) and the COMMANDS table.

Shared scoring/config (MODEL_INFO, credential/noise filters, content_hash,
_is_noise) lives in gaius._core; this module imports it. gaius._core re-imports
the names defined here at module end, so the public contract
`from gaius._core import parse_grok_events` (etc.) is preserved.
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import gaius._core as _core
from gaius._core import (
    MODEL_INFO,
    content_hash,
    _is_noise,
    CREDENTIAL_PATTERNS,
    GEMINI_NOISE_SUBJECTS,
    GEMINI_CREDENTIAL_PATTERNS,
)
from gaius.extract import has_credential

PEER_AGENT_MIN_RESPONSE = 40  # drop trivial assistant closers/narration
_BOILERPLATE_MAX = 150        # a longer answer that opens with "Done." goes on to say what was done

# Codex injects environment/instruction context as synthetic 'user' messages;
# these start with these markers and must not be treated as operator queries.
_CODEX_CONTEXT_MARKERS = ("<environment_context", "<permissions", "# AGENTS.md", "<INSTRUCTIONS")


def detect_format(path: Path) -> str:
    """Return 'claude' for .jsonl, 'gemini' for .json, None to skip."""
    if path.suffix == '.jsonl':
        return 'claude'
    if path.suffix == '.json':
        return 'gemini'
    return None


def parse_claude_events(path: Path) -> list[dict]:
    """Extract high-signal facts from compact summaries and significant tool-result pairs."""
    events = []
    summaries = []
    try:
        with open(path) as f:
            for line in f:
                entry = json.loads(line)
                # Capture existing compact summaries first (highest signal)
                if entry.get("isCompactSummary"):
                    text = entry.get("message", {}).get("content", "")
                    if text:
                        # Split by section headers to create individual facts
                        sections = re.split(r'\n\d+\.\s+[A-Z][^\n]*\n', text)
                        for s in sections:
                            if len(s.strip()) > 100:
                                summaries.append(s.strip())
                
                # Capture significant tool results
                if entry.get("type") == "user":
                    msg_content = entry.get("message", {}).get("content", [])
                    if isinstance(msg_content, list):
                        for item in msg_content:
                            if item.get("type") == "tool_result" and not item.get("is_error"):
                                res_text = str(item.get("content"))
                                if len(res_text) > 500 and len(res_text) < 5000:
                                    events.append({
                                        "signal": "Observed cluster state/output",
                                        "source": f"tool_result({item.get('tool_use_id')})",
                                        "outcome": res_text[:2000],
                                        "source_type": "claude",
                                        "verification_cmd": ""
                                    })
    except Exception:
        pass
    
    # Map summaries to event format
    for s in summaries:
        events.append({
            "signal": s[:500],
            "source": "CompactSummary",
            "outcome": s,
            "source_type": "claude",
            "verification_cmd": ""
        })
        
    # Strict deduplication and boilerplate filtering
    high_signal = []
    seen_hashes = set()
    for ev in events:
        ignore = ["I will read", "I will list", "Checking file", "Searching for"]
        if any(p in ev["signal"] for p in ignore):
            continue
        # Apply noise filter
        if _is_noise(ev["signal"]):
            continue

        h = hashlib.sha256(ev["outcome"].encode()).hexdigest()
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        high_signal.append(ev)

    return high_signal


def parse_gemini_events(path: Path) -> list[dict]:
    """Parse a cold Gemini CLI session JSON into typed events.

    Returns list of events with keys:
      type: 'decision' | 'discovery' | 'response'
      provenance: 'structured_reasoning' | 'automated'
      agent: 'gemini'
      session_uuid: str (from sessionId)
      timestamp: str (ISO, approximated from file mtime)
      subject: str (for decision)
      description: str (for decision)
      tool: str (for discovery)
      args: dict (for discovery)
      output: str | None (for discovery)
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as e:
        print(f"  warning: failed to parse {path.name}: {e}", file=sys.stderr)
        return []

    if not isinstance(data, dict):
        return []

    session_uuid = data.get("sessionId", path.stem)
    # Approximate timestamp from file mtime
    mtime_iso = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()

    events = []
    for msg in data.get("messages", []):
        if not isinstance(msg, dict):
            continue

        # thoughts[] → decision events (structured reasoning)
        for thought in msg.get("thoughts", []):
            if not isinstance(thought, dict):
                continue
            subject = thought.get("subject", "").strip()
            description = thought.get("description", "").strip()
            if not subject and not description:
                continue
            # Drop navigation/orientation noise — secondary agent orienting itself,
            # not domain knowledge worth keeping.
            if subject.lower() in GEMINI_NOISE_SUBJECTS:
                continue
            # fact_key: hash of subject for cross-session dedup
            fact_key = hashlib.sha256(subject.lower().encode()).hexdigest()[:16]
            events.append({
                "type": "decision",
                "provenance": "structured_reasoning",
                "agent": "gemini",
                "session_uuid": session_uuid,
                "timestamp": mtime_iso,
                "fact_key": fact_key,
                "subject": subject,
                "description": description,
                "outcome": None,  # reviewer assigns at merge time
            })

        # toolCalls[] → discovery events (production reality)
        for tc in msg.get("toolCalls", []):
            if not isinstance(tc, dict):
                continue
            tool_name = tc.get("name", "")
            args = tc.get("args", {})
            # Navigate nested result structure defensively
            output = None
            result = tc.get("result")
            if isinstance(result, list) and len(result) > 0:
                try:
                    output = result[0]["functionResponse"]["response"]["output"]
                except (KeyError, TypeError):
                    pass
            if not output and not tool_name:
                continue
            # Drop discoveries whose output contains credential-like patterns.
            if output and any(pat in output for pat in GEMINI_CREDENTIAL_PATTERNS):
                continue
            # fact_key: hash of tool_name + args for cross-session dedup
            args_str = json.dumps(args, sort_keys=True) if args else ""
            fact_key = hashlib.sha256(f"{tool_name}:{args_str}".encode()).hexdigest()[:16]
            events.append({
                "type": "discovery",
                "provenance": "automated",
                "agent": "gemini",
                "session_uuid": session_uuid,
                "timestamp": mtime_iso,
                "fact_key": fact_key,
                "tool": tool_name,
                "args": args,
                "output": str(output)[:2000] if output else None,
                "outcome": None,
            })

    return events


def parse_pentagi_flow(flow_data: dict, logs: dict) -> list[dict]:
    """Convert a PentAGI flow's logs into gaius events.

    Args:
        flow_data: {id, status, title, createdAt, updatedAt}
        logs: {agentLogs, terminalLogs, searchLogs, messageLogs}

    Returns: list of event dicts with type/provenance/fact_key/model_family etc.
    """
    flow_id = str(flow_data.get("id", ""))
    timestamp = flow_data.get("createdAt", "")
    events = []
    model_family = MODEL_INFO["pentagi"]["family"]
    model_version = MODEL_INFO["pentagi"]["default_version"]

    # AgentLogs
    for log in logs.get("agentLogs", []):
        log_id = str(log.get("id", ""))
        executor = log.get("executor", "unknown")
        result = (log.get("result") or "")[:500].strip()
        task = (log.get("task") or "").strip()
        if not result or len(result) < 20:
            continue
        if any(pat in result for pat in CREDENTIAL_PATTERNS):
            continue

        if executor in ("pentester", "coder"):
            ev_type, prov = "discovery", "automated"
            fact_text = f"[pentest:{executor}] {result}"
        else:
            ev_type, prov = "decision", "structured_reasoning"
            fact_text = f"[plan] {task}: {result}" if task else f"[plan] {result}"

        fact_key = hashlib.sha256(f"agent:{log_id}".encode()).hexdigest()[:16]
        events.append({
            "type": ev_type,
            "provenance": prov,
            "agent": "pentagi",
            "session_uuid": f"pentagi-flow-{flow_id}",
            "timestamp": timestamp,
            "fact_key": fact_key,
            "subject": task[:200] if ev_type == "decision" else fact_text[:200],
            "description": result if ev_type == "decision" else "",
            "tool": f"pentagi-{executor}" if ev_type == "discovery" else None,
            "output": result if ev_type == "discovery" else None,
            "outcome": None,
            "model_family": model_family,
            "model_version": model_version,
        })

    # TerminalLogs — stdout only, skip short entries and stdin
    for log in logs.get("terminalLogs", []):
        log_id = str(log.get("id", ""))
        log_type = log.get("type", "")
        text = (log.get("text") or "").strip()
        if log_type != "stdout" or len(text) < 50:
            continue
        if any(pat in text for pat in CREDENTIAL_PATTERNS):
            continue

        fact_key = hashlib.sha256(f"terminal:{log_id}".encode()).hexdigest()[:16]
        events.append({
            "type": "discovery",
            "provenance": "automated",
            "agent": "pentagi",
            "session_uuid": f"pentagi-flow-{flow_id}",
            "timestamp": timestamp,
            "fact_key": fact_key,
            "tool": "terminal",
            "output": text[:500],
            "outcome": None,
            "model_family": model_family,
            "model_version": model_version,
        })

    # SearchLogs
    for log in logs.get("searchLogs", []):
        log_id = str(log.get("id", ""))
        engine = log.get("engine", "unknown")
        query = (log.get("query") or "").strip()
        result = (log.get("result") or "")[:300].strip()
        if not result:
            continue
        if any(pat in result for pat in CREDENTIAL_PATTERNS):
            continue

        fact_key = hashlib.sha256(f"search:{log_id}".encode()).hexdigest()[:16]
        events.append({
            "type": "discovery",
            "provenance": "automated",
            "agent": "pentagi",
            "session_uuid": f"pentagi-flow-{flow_id}",
            "timestamp": timestamp,
            "fact_key": fact_key,
            "tool": f"search-{engine}",
            "output": f"{query}: {result}",
            "outcome": None,
            "model_family": model_family,
            "model_version": model_version,
        })

    # MessageLogs — thoughts and reports only
    for log in logs.get("messageLogs", []):
        log_id = str(log.get("id", ""))
        msg_type = log.get("type", "")
        message = (log.get("message") or "").strip()
        if msg_type not in ("thoughts", "report", "done"):
            continue
        if not message or len(message) < 20:
            continue
        if any(pat in message for pat in CREDENTIAL_PATTERNS):
            continue

        fact_key = hashlib.sha256(f"message:{log_id}".encode()).hexdigest()[:16]
        events.append({
            "type": "decision",
            "provenance": "structured_reasoning",
            "agent": "pentagi",
            "session_uuid": f"pentagi-flow-{flow_id}",
            "timestamp": timestamp,
            "fact_key": fact_key,
            "subject": f"[{msg_type}]",
            "description": message[:500],
            "outcome": None,
            "model_family": model_family,
            "model_version": model_version,
        })

    return events


def parse_pentagi_flow_from_jsonl(path: Path) -> list[dict]:
    """Parse a local PentAGI flow JSONL (written by pentagi-retire fetch phase) into events.

    JSONL format: first line is _meta header with flow_data, subsequent lines are log entries.
    """
    try:
        with open(path) as f:
            lines = [line.strip() for line in f if line.strip()]
    except Exception as e:
        print(f"  warning: failed to read {path.name}: {e}", file=sys.stderr)
        return []

    if not lines:
        return []

    # First line is _meta header
    try:
        meta = json.loads(lines[0])
    except json.JSONDecodeError:
        return []

    flow_data = meta.get("_meta", meta)
    logs: dict = {"agentLogs": [], "terminalLogs": [], "searchLogs": [], "messageLogs": []}

    for line in lines[1:]:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        log_type = entry.get("_log_type", "")
        if log_type in logs:
            logs[log_type].append(entry)

    return parse_pentagi_flow(flow_data, logs)


def parse_ollama_events(path: Path) -> list[dict]:
    """Parse Ollama inference session JSONL into gaius events.

    Each line is a {ts, query, response, model, domain, tokens, latency_ms} entry
    written by k0 ops ask.
    """
    model_family = MODEL_INFO["ollama"]["family"]
    default_version = MODEL_INFO["ollama"]["default_version"]
    events = []

    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                query = entry.get("query", "")
                response = entry.get("response", "")
                if not response or len(response) < 20:
                    continue
                if any(pat in response for pat in CREDENTIAL_PATTERNS):
                    continue

                fact_key = hashlib.sha256(f"ollama:{query[:100]}".encode()).hexdigest()[:16]
                events.append({
                    "type": "decision",
                    "provenance": "inference",
                    "agent": "ollama",
                    "session_uuid": path.stem,
                    "timestamp": entry.get("ts", ""),
                    "fact_key": fact_key,
                    "subject": query[:200],
                    "description": response[:2000],
                    "model_family": model_family,
                    "model_version": entry.get("model", default_version),
                    "outcome": None,
                    "source": entry.get("source", "human"),
                    "session_type": entry.get("session_type", "interactive"),
                })
    except Exception as e:
        print(f"  warning: failed to read {path.name}: {e}", file=sys.stderr)

    return events


def _content_blocks_to_text(content) -> str:
    """Flatten an LLM message 'content' (str, or list of {type,text} blocks) to text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                t = b.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif isinstance(b, str):
                parts.append(b)
        return "".join(parts).strip()
    return ""


# Harness-injected user-turn noise (Grok Build / Grok CLI wrappers). Not operator.
_GROK_HARNESS_NOISE = (
    "<system-reminder>",
    "<user_info>",
    "MCP servers currently connecting",
    "This session is being continued from a previous conversation",
)


def _grok_operator_query(text) -> str | None:
    """Return real operator text from a Grok user turn, or None for harness noise.

    Grok wraps operator turns in ``<user_query>…</user_query>`` and also injects
    system-reminder / user_info / MCP-status / continuation blobs as synthetic
    user messages. Retire/subject extraction must not treat those as queries.
    """
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", raw, flags=re.DOTALL | re.IGNORECASE)
    if m:
        inner = m.group(1).strip()
        return inner or None
    for marker in _GROK_HARNESS_NOISE:
        if marker in raw:
            return None
    return raw


class RetireSettingsError(ValueError):
    """The settings under `retire` in config.yaml do not say clearly what to leave out."""


class AgyIndexError(RuntimeError):
    """agy's conversation_summaries.db cannot be read in full."""


def _retire_settings() -> dict:
    found = _core._gaius_cfg.get("retire")
    return found if isinstance(found, dict) else {}


def check_retire_settings(opencode: bool = True, agy: bool = False):
    """Raise RetireSettingsError, in one sentence, unless `retire` in config.yaml is clear.

    OpenCode and agy sessions are read only after a plain yes: `retire.exclude_dirs.<agent>` must
    be there, and an empty list says that nothing is left out. For Grok (`opencode=False,
    agy=False`) the list may be missing, but every other slip counts: it would leave out nothing,
    and say nothing.
    """
    def wrong(why):
        raise RetireSettingsError(f"{_core._GAIUS_CONFIG_FILE}: {why}")

    if _core._gaius_cfg_error:
        wrong(_core._gaius_cfg_error)
    settings = _core._gaius_cfg.get("retire", {})
    if not isinstance(settings, dict):
        wrong("retire must have keys below it")
    for key in settings:
        if key not in ("exclude_dirs", "exclude_models"):
            wrong(f"retire.{key} is not a setting")
    dirs, models = settings.get("exclude_dirs", {}), settings.get("exclude_models", [])
    if not isinstance(dirs, dict):
        wrong("retire.exclude_dirs must name an agent before its folders")
    for agent, folders in dirs.items():
        if agent not in ("grok", "opencode", "agy"):
            wrong(f"retire.exclude_dirs.{agent} is not a setting")
        if not isinstance(folders, list) or not all(isinstance(d, str) for d in folders):
            wrong(f"retire.exclude_dirs.{agent} must be a list of folders")
        for folder in folders:
            path = Path(folder).expanduser()
            if not path.is_absolute() or not path.is_dir():
                wrong(f"retire.exclude_dirs.{agent} names a folder that does not exist: {folder}")
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
        wrong("retire.exclude_models must be a list of model names")
    if opencode and "opencode" not in dirs:
        wrong("retire.exclude_dirs.opencode is missing, so OpenCode is not read "
              "(an empty list leaves nothing out)")
    if agy and "agy" not in dirs:
        wrong("retire.exclude_dirs.agy is missing, so agy is not read "
              "(an empty list leaves nothing out)")


def opencode_servers() -> list[str]:
    """Model servers of others that may get memory and mail in OpenCode: `opencode.memory_servers` in
    config.yaml, empty when it is not there. By address, because a project can give any server any name.
    Raises RetireSettingsError, in one sentence, unless the setting is clear."""
    def wrong(why):
        raise RetireSettingsError(f"{_core._GAIUS_CONFIG_FILE}: {why}")

    if _core._gaius_cfg_error:
        wrong(_core._gaius_cfg_error)
    settings = _core._gaius_cfg.get("opencode", {})
    if not isinstance(settings, dict):
        wrong("opencode must have keys below it")
    for key in settings:
        if key != "memory_servers":
            wrong(f"opencode.{key} is not a setting")
    servers = settings.get("memory_servers", [])
    if not isinstance(servers, list) or not all(isinstance(s, str) for s in servers):
        wrong("opencode.memory_servers must be a list of addresses")
    for server in servers:
        try:
            url = urlsplit(server)
            here = url.hostname in ("127.0.0.1", "::1", "localhost")
            clear = url.scheme == "https" or (url.scheme == "http" and here)
            clear = clear and url.hostname and not (url.username or url.password or url.query or url.fragment)
            clear = clear and re.fullmatch(r"[\w.-]+|[0-9a-f:]+", url.hostname, re.ASCII) and (url.port is None or url.port)
        except ValueError:
            clear = False
        if not clear or server != server.strip():
            wrong(f"opencode.memory_servers must hold addresses like https://api.example.com/v1, "
                  f"not entry {servers.index(server) + 1}")
    return servers


def _excluded_dirs(agent: str) -> list[Path]:
    """Folders whose sessions give no facts: `retire.exclude_dirs.<agent>` in config.yaml.
    Only for settings that `check_retire_settings` has let through."""
    return [Path(d).expanduser() for d in _retire_settings().get("exclude_dirs", {}).get(agent, [])]


def _excluded_models() -> list[str]:
    """Models whose answers give no facts: `retire.exclude_models` in config.yaml. The names are
    compared whole with the stored `model_version`, which has no provider and no variant."""
    return _retire_settings().get("exclude_models") or []


def _is_excluded(folder: str, dirs: list[Path]) -> bool:
    """Is a session's folder one of `dirs`, below it, a link to it, or the scratch folder that
    Claude Code makes for it (the whole path as one name, with dashes)?"""
    for path in {folder, os.path.realpath(folder)} if folder else ():
        for own in {str(p) for d in dirs for p in (d, d.resolve())}:
            if (path + "/").startswith(own + "/") or "/" + re.sub(r"[^A-Za-z0-9]", "-", own) in path:
                return True
    return False


_NO_TIME = "2024-01-01"     # what Grok writes when it does not know when a prompt was sent


def _grok_turns(session_dir: Path) -> list[tuple[str, str]]:
    """The turns of a Grok session as `updates.jsonl` has them: (time of the prompt, what Grok
    answered until the next prompt, without spaces)."""
    turns = []
    try:
        with open(session_dir / "updates.jsonl", errors="replace") as f:
            for line in f:
                if "_message_chunk" not in line:
                    continue
                try:
                    rec = json.loads(line)
                    params = rec["params"]
                    kind = params["update"]["sessionUpdate"]
                    if kind == "user_message_chunk":
                        if not turns or turns[-1][1]:
                            ms = (params.get("_meta") or {}).get("agentTimestampMs")
                            at = datetime.fromtimestamp(ms / 1000 if ms else rec["timestamp"], timezone.utc)
                            turns.append((at.isoformat(), []))
                    elif kind == "agent_message_chunk" and turns:
                        turns[-1][1].append(params["update"]["content"].get("text") or "")
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
                    continue
    except OSError:
        pass
    return [(at, "".join("".join(said).split())) for at, said in turns]


def _grok_prompt_times(session_dir: Path, session_uuid: str, prompts: Counter):
    """Return a function: (prompt, answer) -> when the prompt was sent, or "" when that is not clear.

    The chat history has no times. The prompt history of the folder has them, but only by the text
    of the prompt, so it counts when it has every prompt of the chat (`prompts`) and this one is
    there once in both. Otherwise the turn that holds the answer decides, if there is exactly one.
    """
    sent = {}
    try:
        with open(session_dir.parent / "prompt_history.jsonl") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if row["session_id"] == session_uuid:
                        sent.setdefault(row["prompt"].strip(), []).append(row["timestamp"])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except (OSError, UnicodeDecodeError):
        pass
    whole = all(prompt in sent for prompt in prompts)
    turns = None

    def when(prompt: str, answer: str) -> str:
        nonlocal turns
        stamps = sent.get(prompt, ())
        if whole and prompts[prompt] == len(stamps) == 1:
            if isinstance(stamps[0], str) and not stamps[0].startswith(_NO_TIME):
                return stamps[0]
        if turns is None:
            turns = _grok_turns(session_dir)
        start = "".join(answer.split())[:400]
        at = [time for time, said in turns if start in said]
        return at[0] if len(at) == 1 else ""
    return when


def parse_grok_events(session_dir: Path) -> list[dict]:
    """Parse a Grok CLI session directory into gaius decision events.

    Reads chat_history.jsonl (the conversation) and summary.json (metadata).
    An assistant message WITHOUT tool_calls is a terminal answer (high signal);
    assistant messages WITH tool_calls are tool-preamble narration and are skipped.
    The most recent user query becomes the event subject, and its time the event's time.
    A chat that cannot be read raises an error: "no answers" would be a wrong statement.
    """
    chat_path = session_dir / "chat_history.jsonl"
    if not chat_path.exists():
        return []

    summary = {}
    summary_path = session_dir / "summary.json"
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text())
        except Exception:
            summary = {}
    info = summary.get("info", {}) if isinstance(summary, dict) else {}
    session_uuid = info.get("id") or session_dir.name
    default_version = summary.get("current_model_id") or MODEL_INFO["grok"]["default_version"]
    model_family = MODEL_INFO["grok"]["family"]
    prompts = Counter()

    events = []
    asked = []
    last_user = ""
    with open(chat_path, errors="replace") as f:       # one broken character costs one character
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "user":
                # Prefer real operator text; ignore harness-injected user turns
                # so a system-reminder does not overwrite the last real query.
                q = _grok_operator_query(_content_blocks_to_text(msg.get("content")))
                if q is not None:
                    last_user = q
                    prompts[q] += 1
            elif mtype == "assistant":
                # tool_calls present → mid-turn narration, not the answer
                if msg.get("tool_calls"):
                    continue
                content = msg.get("content", "")
                if not isinstance(content, str):
                    content = _content_blocks_to_text(content)
                content = content.strip()
                if len(content) < PEER_AGENT_MIN_RESPONSE:
                    continue
                if has_credential(content):
                    continue
                asked.append((last_user, content))
                subject = (last_user or "(no preceding user query)")[:200]
                fact_key = hashlib.sha256(
                    f"grok:{subject[:100]}:{content_hash(content)[:8]}".encode()
                ).hexdigest()[:16]
                events.append({
                    "type": "decision",
                    "provenance": "inference",
                    "agent": "grok",
                    "session_uuid": session_uuid,
                    "timestamp": "",
                    "said_at": None,
                    "fact_key": fact_key,
                    "subject": subject,
                    "description": content[:2000],
                    "model_family": model_family,
                    "model_version": msg.get("model_id") or default_version,
                    "outcome": None,
                })

    if events:
        sent_at = _grok_prompt_times(session_dir, session_uuid, prompts)
        for ev, (prompt, answer) in zip(events, asked):
            ev["timestamp"] = sent_at(prompt, answer)
            ev["said_at"] = ev["timestamp"] or None
    return events


def _is_codex_approval_check(meta: dict) -> bool:
    """Did Codex start this session itself, to have a model judge whether a command may run?"""
    return meta.get("thread_source") == "guardian_review" or (
        meta.get("source") == {"subagent": {"other": "guardian"}})


def _own_part(meta: dict) -> int:
    """The number of the first record that is the session's own; 0 when Codex does not say."""
    start = meta.get("subagent_history_start_ordinal")
    return start if isinstance(start, int) else 0


def fork_of(path: Path) -> tuple[str | None, bool]:
    """(the session that this one was forked from or resumes, may its answers be in here as new ones?)

    Codex says where a forked sub-agent's own part starts, and `parse_codex_events` skips the rest.
    A fork with a `history_base` has no copy: it points into its parent's file. Grok says only who
    the parent is.
    """
    if path.is_dir():
        summary = path / "summary.json"
        parent = json.loads(summary.read_text()).get("parent_session_id") if summary.exists() else None
        return parent, bool(parent)
    with open(path, errors="replace") as f:
        try:
            meta = json.loads(f.readline())["payload"]
            parent = meta.get("forked_from_id")
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, False
    return parent, bool(parent) and not _own_part(meta) and not meta.get("history_base")


def parse_codex_events(path: Path) -> list[dict]:
    """Parse a Codex CLI rollout JSONL into gaius decision events.

    Each line is {type, payload}. Conversation turns are type=='response_item'
    with payload.type=='message' and role in user/assistant. Assistant
    'output_text' blocks are answers, unless Codex marked the message as
    commentary; the most recent real user query becomes the subject. The line-0
    session_meta supplies id/timestamp, and says when the session is one of
    Codex's own approval checks: those are verdicts on a command and give no facts.
    The file of a forked sub-agent starts with a copy of its parent's records, and says where its
    own ones start. The answers before that are skipped.
    A file that cannot be read raises an error: "no answers" would be a wrong statement.
    """
    meta, start = {}, 0
    events = []
    last_user = ""
    model_family = MODEL_INFO["codex"]["family"]
    default_version = MODEL_INFO["codex"]["default_version"]
    with open(path, errors="replace") as f:
        for n, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            payload = rec.get("payload", {})
            if not isinstance(payload, dict):
                continue
            if rtype == "session_meta":
                if not meta:
                    if _is_codex_approval_check(payload):
                        return []
                    start = _own_part(payload)
                meta = payload
                continue
            if rtype != "response_item" or payload.get("type") != "message":
                continue
            role = payload.get("role")
            text = _content_blocks_to_text(payload.get("content"))
            if not text:
                continue
            if role == "user":
                # Skip injected environment/instruction context
                if text.startswith(_CODEX_CONTEXT_MARKERS):
                    continue
                last_user = text
            elif role == "assistant":
                if payload.get("phase") == "commentary":    # a remark on the way, not an answer
                    continue
                if rec.get("ordinal", n) < start:           # said by the parent, before the fork
                    continue
                if len(text) < PEER_AGENT_MIN_RESPONSE:
                    continue
                if has_credential(text):
                    continue
                subject = (last_user or "(no preceding user query)")[:200]
                fact_key = hashlib.sha256(
                    f"codex:{subject[:100]}:{content_hash(text)[:8]}".encode()
                ).hexdigest()[:16]
                events.append({
                    "type": "decision",
                    "provenance": "inference",
                    "agent": "codex",
                    "session_uuid": meta.get("id") or path.stem,
                    "timestamp": meta.get("timestamp", ""),
                    "fact_key": fact_key,
                    "subject": subject,
                    "description": text[:2000],
                    "model_family": model_family,
                    "model_version": default_version,
                    "outcome": None,
                })

    return events


_FAMILIES = {"claude": "claude", "gemini": "gemini", "grok": "grok", "gpt": "codex", "codex": "codex"}


def _family_of(model: str, default: str = "") -> str:
    """qwen/qwen3-coder -> qwen. One family per model, whoever serves it: the same model from two
    providers is not a second opinion, and a GPT is what Codex runs."""
    name = model.lower().rsplit("/", 1)[-1]
    for word, family in _FAMILIES.items():
        if word in name:
            return family
    found = re.match(r"[a-z]+", name)
    return found.group() if found else (default or MODEL_INFO["opencode"]["family"])


def _opencode_db(path: Path, timeout: float = 30):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout,
                                   isolation_level=None))


def parse_opencode_events(path: Path) -> list[dict]:
    """Parse one OpenCode session into gaius decision events.

    OpenCode keeps all sessions in one SQLite database, so `path` is `<database>/<session id>`.
    A finished assistant message without a tool call is an answer; text beside a call is
    narration. The subject is the last prompt, unless another agent wrote it: a subagent's
    session has a parent, and a prompt sent by another session says so in its metadata.
    A fork starts with copies of its parent's messages. They are older than the fork, and skipped.
    What the user undid stays in the database until the next prompt. It is skipped from the mark on.
    """
    sid = path.name
    try:
        with _opencode_db(path.parent) as db:
            db.execute("BEGIN")     # one moment for all three reads
            row = db.execute("SELECT * FROM session_v2 WHERE id = ?", (sid,))
            session = dict(zip((c[0] for c in row.description), row.fetchone() or ()))
            messages = db.execute("SELECT id, type, time_created, data FROM session_message WHERE "
                                  "session_id = ? AND type IN ('user', 'assistant') ORDER BY seq",
                                  (sid,)).fetchall()
            parts = db.execute("SELECT message_id, type, CASE type WHEN 'text' THEN data END "
                               "FROM session_part WHERE session_id = ? AND type IN ('text', 'tool') "
                               "ORDER BY message_id, ordinal", (sid,)).fetchall()
    except sqlite3.Error as e:
        print(f"  warning: failed to read {path}: {e}", file=sys.stderr)
        return []
    if not session:
        return []
    parent, fork, created = (session[c] for c in ("parent_id", "fork_session_id", "time_created"))
    try:
        undone = json.loads(session.get("revert") or "{}").get("messageID")
    except (ValueError, AttributeError):
        undone = None
    called = {mid for mid, kind, _ in parts if kind == "tool"}
    texts = {}
    for mid, kind, data in parts:
        if kind == "text":
            texts.setdefault(mid, []).append(data)

    events = []
    last_user, sent = "", None
    for mid, kind, ms, data in messages:
        if mid == undone:
            break
        if fork and ms < created:
            continue
        try:
            msg = json.loads(data)
            if kind == "user":
                other = parent or (msg.get("metadata") or {}).get("sessionOrigin")
                last_user = "" if other else (msg.get("text") or "").strip()
                sent = datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
                continue
            if mid in called or msg.get("error") or not (msg.get("time") or {}).get("completed"):
                continue
            text = "\n".join(json.loads(t).get("text") or "" for t in texts.get(mid, ())).strip()
            model = msg["model"]["id"]
            family = _family_of(model)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
            print(f"  warning: damaged message in {path}: {type(e).__name__}", file=sys.stderr)
            if kind == "user":
                last_user, sent = "", None
            continue
        if len(text) < PEER_AGENT_MIN_RESPONSE or (len(text) < _BOILERPLATE_MAX and _is_noise(text)):
            continue
        if has_credential(text):
            continue
        if has_credential(last_user):
            last_user = ""
        subject = (last_user or "(no preceding user query)")[:200]
        fact_key = hashlib.sha256(
            f"opencode:{subject[:100]}:{content_hash(text)[:8]}".encode()
        ).hexdigest()[:16]
        events.append({
            "type": "decision",
            "provenance": "inference",
            "agent": "opencode",
            "session_uuid": sid,
            "timestamp": sent or "",
            "said_at": sent,
            "fact_key": fact_key,
            "subject": subject,
            "description": text[:2000],
            "model_family": family,
            "model_version": model,
            "outcome": None,
        })
    return events


_TESSERA_GROKHOMES = Path.home() / ".gaius" / "tessera" / "grokhome"
_DEFAULT_GROK_SESSIONS = Path.home() / ".grok" / "sessions"


def _tessera_grok_session_roots():
    """Session roots belonging to fenced tessera executors.

    Each executor gets a disposable GROK_HOME so it cannot append to
    ~/.grok/sandbox.toml and widen its own fence. That isolation also detaches
    its transcripts from ~/.grok/sessions -- same layout, different root.
    """
    try:
        children = sorted(_TESSERA_GROKHOMES.iterdir())
    except OSError:
        return
    for child in children:
        sessions = child / "sessions"
        try:
            if sessions.is_dir():
                yield sessions
        except OSError:
            continue


def _discover_grok_sessions(sessions_dir: Path):
    """Yield Grok session directories (each contains chat_history.jsonl).

    Layout: <sessions_dir>/<urlencoded-cwd>/<uuid>/chat_history.jsonl

    When sessions_dir is the default ~/.grok/sessions, the disposable
    GROK_HOMEs of fenced tessera executors are unioned in. An explicitly named
    directory is honoured verbatim. Set GAIUS_GROK_INCLUDE_TESSERA=0 to
    restore the single-root walk.
    """
    check_retire_settings(opencode=False)
    left_out = 0
    roots = [sessions_dir]
    if os.environ.get("GAIUS_GROK_INCLUDE_TESSERA", "1") != "0":
        try:
            is_default = sessions_dir.resolve() == _DEFAULT_GROK_SESSIONS.resolve()
        except OSError:
            is_default = False
        if is_default:
            roots.extend(_tessera_grok_session_roots())

    excluded = _excluded_dirs("grok")
    seen = set()
    for root in roots:
        try:
            cwd_dirs = sorted(root.iterdir())
        except OSError:
            # A blocked sandbox stub in one disposable home must not abort the
            # sweep -- skip that root, keep every other one.
            continue
        for cwd_dir in cwd_dirs:
            if not cwd_dir.is_dir():
                continue
            try:
                sess_dirs = sorted(cwd_dir.iterdir())
            except OSError:
                continue
            for sess in sess_dirs:
                if sess.is_dir() and (sess / "chat_history.jsonl").exists():
                    try:
                        key = str(sess.resolve())
                    except OSError:
                        continue
                    if key in seen:
                        continue
                    seen.add(key)
                    if excluded and _is_excluded(_grok_folder(sess), excluded):
                        left_out += 1
                        continue
                    yield sess
    if left_out:
        print(f"  Left out by folder: {left_out} Grok sessions (retire.exclude_dirs.grok in config.yaml)")


def _grok_folder(session_dir: Path) -> str:
    """The folder a Grok session worked in: from its summary, else from the name of its directory."""
    try:
        cwd = json.loads((session_dir / "summary.json").read_text())["info"]["cwd"]
    except (OSError, ValueError, KeyError, TypeError):
        cwd = None
    return cwd if isinstance(cwd, str) and cwd else unquote(session_dir.parent.name)


def _discover_codex_sessions(sessions_dir: Path):
    """Yield Codex rollout JSONL files (nested by YYYY/MM/DD)."""
    yield from sorted(sessions_dir.rglob("rollout-*.jsonl"))


def _is_blind(metadata) -> bool:
    try:
        return str(json.loads(metadata or "{}").get("gaiusBlind")).lower() in ("true", "1")
    except (ValueError, AttributeError):
        return False


def _add_left_out(found, excluded: list[Path], out: set) -> None:
    """Add to `out` the sessions of `found` that are left out: by folder, by mark, or because the
    session they come from is."""
    out |= {sid for sid, _, _, folder, about in found
            if _is_blind(about) or _is_excluded(folder or "", excluded)}
    grew = True
    while grew:
        more = {sid for sid, parent, fork, *_ in found if sid not in out and out & {parent, fork}}
        out |= more
        grew = bool(more)


def opencode_left_out(session: str, database: Path, facts_db: Path) -> bool:
    """Is this OpenCode session left out of memory and mail? The same settings and the same rule as
    for its facts, and a session that was left out once stays out.

    Raises RetireSettingsError when the settings are not clear, LookupError when nobody can say
    where the session worked. Then it gets nothing either.
    """
    check_retire_settings()
    opencode_servers()
    try:
        out = set()
        if facts_db.is_file():
            with closing(sqlite3.connect(facts_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'left_out_sessions'").fetchone():
                    out = {r[0] for r in db.execute("SELECT uuid FROM left_out_sessions WHERE agent = 'opencode'")}
        with _opencode_db(database, timeout=2) as db:
            found = db.execute("SELECT id, parent_id, fork_session_id, directory, metadata FROM session_v2").fetchall()
    except (sqlite3.Error, OSError) as e:
        raise LookupError(f"cannot read OpenCode's sessions: {e}") from e
    if not any(row[0] == session for row in found):
        raise LookupError("OpenCode has no session with this id")
    _add_left_out(found, _excluded_dirs("opencode"), out)
    return session in out


def _discover_opencode_sessions(database: Path, left_out: set | None = None):
    """Yield `<database>/<session id>` for each session that may give facts.

    Left out: a session in an excluded folder, one whose metadata says `gaiusBlind`, and every
    subagent and fork that comes from such a session, wherever it worked. `left_out` has the ids
    that were left out before and gets the new ones: a session that moves away stays out.
    """
    check_retire_settings()
    excluded = _excluded_dirs("opencode")
    try:
        with _opencode_db(database) as db:
            found = db.execute("SELECT id, parent_id, fork_session_id, directory, metadata "
                               "FROM session_v2 ORDER BY time_created, id").fetchall()
    except sqlite3.Error as e:
        print(f"  warning: failed to read {database}: {e}", file=sys.stderr)
        return
    out = set() if left_out is None else left_out
    _add_left_out(found, excluded, out)
    yield from (database / sid for sid, *_ in found if sid not in out)
    here = sum(sid in out for sid, *_ in found)
    if here:
        print(f"  Left out by folder or mark: {here} OpenCode sessions (to read one after all, correct the "
              "setting or the mark, then delete its row from left_out_sessions in facts.db)")


_AGY_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*)\s*</USER_REQUEST>", re.DOTALL)


def _agy_db(path: Path, timeout: float = 30):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout,
                                   isolation_level=None))


def _read_agy_index(agy_dir: Path) -> list[tuple[str, object, str]]:
    """Read every row of agy's conversation_summaries.db in one read-only snapshot.

    Raises AgyIndexError (without any session text) when the index cannot be read in full.
    """
    db_path = agy_dir / "conversation_summaries.db"
    if not db_path.is_file():
        raise AgyIndexError(f"cannot read {db_path}: file is missing")
    try:
        with _agy_db(db_path) as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT conversation_id, workspace_uris, parent_conversation_id "
                "FROM conversation_summaries"
            ).fetchall()
    except (sqlite3.Error, OSError, UnicodeDecodeError) as e:
        raise AgyIndexError(f"cannot read {db_path}: {type(e).__name__}") from None
    out = []
    for cid, uris, parent in rows:
        if not isinstance(cid, str) or not cid:
            raise AgyIndexError(f"cannot read {db_path}: invalid conversation_id")
        if parent is not None and not isinstance(parent, str):
            raise AgyIndexError(f"cannot read {db_path}: invalid parent_conversation_id")
        out.append((cid, uris, parent or ""))
    return out


def _agy_uri_path(uri) -> str | None:
    """Decode one file:// workspace URI to an absolute local path, or None if unreadable."""
    if not isinstance(uri, str):
        return None
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme != "file" or parsed.netloc or parsed.query or parsed.fragment:
        return None
    if re.search(r"%(?![0-9A-Fa-f]{2})", parsed.path):
        return None
    try:
        path = unquote(parsed.path, errors="strict")
    except UnicodeDecodeError:
        return None
    if not path.startswith("/") or "\x00" in path:
        return None
    try:
        os.path.realpath(path)
    except (ValueError, OSError):
        return None
    return path


class _AgySessionPath(type(Path())):
    """Path to `<agy_dir>/brain/<sid>` that knows whether the index names a parent. An attribute and
    no `__init__`: Path takes no arguments there on Python 3.11."""

    is_subagent = True


def _agy_folders(workspace_uris) -> tuple[list[str], bool]:
    """Decode workspace_uris JSON list -> (decoded_local_paths, all_readable_and_nonempty).

    A partially readable list still returns its valid paths so an excluded folder in it is caught
    even when another entry in the same list is unreadable.
    """
    if not isinstance(workspace_uris, str):
        return [], False
    try:
        uris = json.loads(workspace_uris)
    except (ValueError, RecursionError):
        return [], False
    if not isinstance(uris, list) or not uris:
        return [], False
    folders = []
    ok = True
    for uri in uris:
        path = _agy_uri_path(uri)
        if path is None:
            ok = False
        else:
            folders.append(path)
    return folders, ok


def _add_agy_left_out(rows, excluded: list[Path], out: set) -> set:
    """Split skipped agy sessions into permanent (`out`, mutated) and this-run-only (returned).

    Permanent (`out`): sessions in an excluded folder (or already in `out`), plus all sub-agents
    below them. Temporary (returned): sessions not in `out` whose folders are empty or unreadable,
    or whose parent is not in the index, plus all sub-agents below them.
    """
    indexed = {sid for sid, _, _ in rows}
    unreadable = set()
    for sid, uris, _ in rows:
        folders, ok = _agy_folders(uris)
        if any(_is_excluded(f, excluded) for f in folders):
            out.add(sid)
        elif not ok:
            unreadable.add(sid)
    grew = True
    while grew:
        more = {sid for sid, _, parent in rows if sid not in out and parent and parent in out}
        out |= more
        grew = bool(more)

    unknown = {sid for sid in unreadable if sid not in out}
    unknown |= {sid for sid, _, parent in rows if sid not in out and parent and parent not in indexed}
    grew = True
    while grew:
        more = {sid for sid, _, parent in rows
                if sid not in out and sid not in unknown and parent and parent in unknown}
        unknown |= more
        grew = bool(more)
    return unknown


def _discover_agy_sessions(agy_dir: Path, left_out: set | None = None):
    """Yield `_AgySessionPath(<agy_dir>/brain/<session id>)` for each agy session that may give facts.

    Permanently left out (`left_out`): sessions in an excluded folder (including through a symlink,
    or when any of several folders is excluded) and every sub-agent below them.
    Left out of this run only: sessions with empty or unreadable folders, sub-agents whose parent
    is not in the index, and every sub-agent below them.
    Raises AgyIndexError if conversation_summaries.db cannot be read in full. A session on disk
    that is not yet in the index is left for a later run.
    """
    check_retire_settings(opencode=False, agy=True)
    excluded = _excluded_dirs("agy")
    rows = _read_agy_index(agy_dir)
    out = set() if left_out is None else left_out
    unknown = _add_agy_left_out(rows, excluded, out)
    has_parent = {sid for sid, _, parent in rows if parent}
    brain_dir = agy_dir / "brain"
    yielded = set()
    indexed_sids = set()
    for sid, *_ in rows:
        indexed_sids.add(sid)
        if sid in out or sid in unknown or sid in yielded:
            continue
        if "/" in sid or "\\" in sid or sid in (".", ".."):
            continue
        sess_dir = _AgySessionPath(brain_dir / sid)
        sess_dir.is_subagent = sid in has_parent
        if (sess_dir / ".system_generated" / "logs" / "transcript_full.jsonl").is_file():
            yielded.add(sid)
            yield sess_dir
    by_folder = sum(sid in out for sid in indexed_sids)
    not_known = sum(sid in unknown for sid in indexed_sids)
    if by_folder:
        print(f"  Left out by folder: {by_folder} agy sessions (to read one after all, correct the "
              "setting, then delete its row from left_out_sessions in facts.db)")
    if not_known:
        print(f"  Left out (folder or parent not known): {not_known} agy sessions (not stored in "
              "left_out_sessions; tried again on the next run)")


def _parse_iso_ms(value) -> tuple[str | None, float | None]:
    """Parse an ISO-8601 / RFC-3339 timestamp to (UTC ISO string, epoch ms), or (None, None)."""
    if not isinstance(value, str):
        return None, None
    text = value.strip()
    if not text:
        return None, None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(), dt.timestamp() * 1000.0


def _agy_prompt_text(content) -> str:
    """Extract only the `<USER_REQUEST>` body from an agy USER_INPUT content string."""
    if not isinstance(content, str):
        return ""
    m = _AGY_USER_REQUEST.search(content)
    return m.group(1).strip() if m else content.strip()


def _agy_typed_prompts(agy_dir: Path, sid: str) -> list[tuple[float, str]]:
    """Return sorted [(timestamp_ms, stripped_display), ...] typed into agy's input box for `sid`."""
    history = agy_dir / "history.jsonl"
    if not history.is_file():
        return []
    entries = []
    try:
        with open(history, errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict) or rec.get("conversationId") != sid:
                    continue
                display = rec.get("display")
                ts = rec.get("timestamp")
                if not isinstance(display, str) or not isinstance(ts, (int, float)) or isinstance(ts, bool):
                    continue
                text = display.strip()
                if text:
                    entries.append((float(ts), text))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0])
    return entries


def _match_agy_history(entries: list[tuple[float, str]], used: list[bool],
                       req: str, p_ms: float | None) -> bool:
    """True when `req` matches an unused typed entry at or up to 1s after `p_ms` (or earlier)."""
    if not req or p_ms is None:
        return False
    for i, (h_ms, disp) in enumerate(entries):
        if not used[i] and disp == req and h_ms <= p_ms + 1000.0:
            used[i] = True
            return True
    return False


def parse_agy_events(path: Path) -> list[dict]:
    """Parse one agy (Google Antigravity CLI) session directory into gaius decision events.

    `path` is `<agy_dir>/brain/<conversation_id>`, normally yielded by `_discover_agy_sessions`
    with `is_subagent` from the index. Called directly with a plain Path, no prompt becomes a
    subject (safe default, without re-reading the index). Reads
    `.system_generated/logs/transcript_full.jsonl`. An answer is a `PLANNER_RESPONSE` with
    `status == 'DONE'`, `content`, and no `tool_calls`.
    """
    sid = path.name
    agy_dir = path.parent.parent
    transcript = path / ".system_generated" / "logs" / "transcript_full.jsonl"
    if not transcript.is_file():
        return []

    subagent = getattr(path, "is_subagent", True)
    history = [] if subagent else _agy_typed_prompts(agy_dir, sid)
    used = [False] * len(history)

    events = []
    last_user, sent = "", None
    with open(transcript, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            if rtype == "USER_INPUT":
                content = rec.get("content")
                if not isinstance(content, str):
                    print(f"  warning: damaged record in {sid}: TypeError", file=sys.stderr)
                    last_user, sent = "", None
                    continue
                sent, p_ms = _parse_iso_ms(rec.get("created_at"))
                req = _agy_prompt_text(content)
                if not subagent and _match_agy_history(history, used, req, p_ms):
                    last_user = req
                else:
                    last_user = ""
                continue
            if rtype != "PLANNER_RESPONSE":
                continue
            if rec.get("status") != "DONE" or rec.get("tool_calls"):
                continue
            content = rec.get("content")
            if content is None or content == "":
                continue
            if not isinstance(content, str):
                print(f"  warning: damaged record in {sid}: TypeError", file=sys.stderr)
                continue
            raw_model = rec.get("model")
            if raw_model is None or raw_model == "":
                model = MODEL_INFO["agy"]["default_version"]
                family = MODEL_INFO["agy"]["family"]
            elif isinstance(raw_model, str):
                model = raw_model.strip()
                if model:
                    family = _family_of(model, default="agy")
                else:
                    model = MODEL_INFO["agy"]["default_version"]
                    family = MODEL_INFO["agy"]["family"]
            else:
                print(f"  warning: damaged record in {sid}: TypeError", file=sys.stderr)
                continue

            text = content.strip()
            if len(text) < PEER_AGENT_MIN_RESPONSE or (len(text) < _BOILERPLATE_MAX and _is_noise(text)):
                continue
            if has_credential(text):
                continue
            if has_credential(last_user):
                last_user = ""
            subject = (last_user or "(no preceding user query)")[:200]
            fact_key = hashlib.sha256(
                f"agy:{sid}:{content_hash(text)}".encode()
            ).hexdigest()[:16]
            events.append({
                "type": "decision",
                "provenance": "inference",
                "agent": "agy",
                "session_uuid": sid,
                "timestamp": sent or "",
                "said_at": sent,
                "fact_key": fact_key,
                "subject": subject,
                "description": text[:2000],
                "model_family": family,
                "model_version": model,
                "outcome": None,
            })
    return events
