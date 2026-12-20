"""Exercise one local Gaius review with two fictional session identities."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


def exchange():
    home = Path.cwd()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from gaius import concord, DB_PATH
    if Path.home() != home or DB_PATH.resolve() != home / ".gaius" / "facts.db":
        raise RuntimeError("Expected a disposable home")

    # Only session discovery is simulated. The parser, storage, routing,
    # thread traversal and receipts are the ones in this Gaius checkout.
    author = "demo-author"
    reviewer = "demo-reviewer"
    roster = [dict(sessionId=sid, name=sid, harness="demo", status="active")
              for sid in (author, reviewer)]

    def messages(who, *args):
        result = io.StringIO()
        with patch.object(concord, "_self_session", return_value=(who, 0, who)), \
                patch.object(concord, "_live_sessions", return_value=roster), \
                patch.object(concord, "_read_registry", return_value=roster), \
                contextlib.redirect_stdout(result):
            rc = concord.cmd_messages(["--db", str(home / "mail.db"), *args])
        if rc:
            raise RuntimeError("Unexpected command result")
        return json.loads(result.getvalue()) if "--json" in args else result.getvalue()

    request = messages(author, "send", reviewer, "Check whether a 13-day restore fits the new policy.", "--json")
    message_id = request["id"]
    print("Two simulated sessions, one temporary mailbox. No shared service.")
    print("Author sent a question. Reviewer sees", messages(reviewer, "wait", "--timeout", "0", "--json")["status"])
    messages(reviewer, "read")
    reply = messages(reviewer, "reply", message_id, "The commit keeps six days. Verify actual recovery points.", "--json")
    notice = messages(author, "wait", "--reply-to", message_id, "--timeout", "0", "--json")
    if notice != {"id": reply["id"], "status": "unread"}:
        raise RuntimeError("Unexpected receipt")
    thread = messages(author, "thread", message_id, "--json")
    if len(thread) != 2 or thread[1]["reply_to"] != message_id:
        raise RuntimeError("Reply did not link to the question")
    for row in thread:
        print(f"{row['from_sid']} [{row['state']}]  {row['body']}")
    messages(author, "read")
    after = messages(reviewer, "thread", message_id, "--json")
    if [r["state"] for r in thread] != ["read", "unconfirmed"] or after[-1]["state"] != "read":
        raise RuntimeError("Inspecting the thread changed a receipt")
    print("After the author explicitly reads the reply, its receipt becomes", after[-1]["state"])
    if DB_PATH.exists():
        raise RuntimeError("Unexpected corpus initialization")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as tmp:
            home = str(Path(tmp).resolve())
            env = {"PATH": os.defpath, "HOME": home, "GAIUS_CONCORD_BUS": "0"}
            subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()), "--isolated"],
                           cwd=home, env=env, timeout=30, check=True)
    elif sys.argv[1:] == ["--isolated"] and os.environ.get("GAIUS_CONCORD_BUS") == "0":
        exchange()
    else:
        raise SystemExit("Run this example without arguments.")
