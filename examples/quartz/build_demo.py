"""Compile an offline incident from two real Git commits and disposable Gaius history."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[1]


def fixture(name):
    return json.loads((ROOT / "fixtures" / name).read_text())


def generate(request):
    from gaius import DB_PATH, leitner
    from gaius.cards import validate_cards

    home = Path.cwd()
    if DB_PATH.resolve() != home / ".gaius/facts.db" or home != Path.home():
        raise RuntimeError("Expected a throwaway home")
    revisions = request["revisions"]
    current = revisions["r18"]
    if any(revisions[k]["manual_replay"] != "new_job" for k in ("r17", "r18")):
        raise ValueError("This worker model requires a second job on replay")

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Example", "-c",
            "user.email=example@example.invalid", *args], text=True, timeout=15).strip()

    def run(*args):
        bootstrap = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                     "from gaius import main; main()")
        return subprocess.check_output([sys.executable, "-I", "-c", bootstrap, str(PROJECT),
                                        *args], text=True, timeout=30)

    git("init", "-q")
    for tag, message in (("r17", "Initial queue policy"), ("r18", revisions["reason"])):
        (home / "quartz.json").write_text(json.dumps(revisions[tag], sort_keys=True) + "\n")
        git("add", "quartz.json")
        git("commit", "-q", "-m", message)
        git("tag", tag)

    sessions = home / "sessions"
    sessions.mkdir()
    for n, text in enumerate(request["history"]):
        entry = {"uuid": f"note-{n}", "isCompactSummary": True,
                 "message": {"content": f"2. Key Technical Concepts\n- {text}"}}
        (sessions / f"note-{n}.jsonl").write_text(json.dumps(entry) + "\n")
    run("--sessions-dir", str(sessions), "retire")
    scan = json.loads(run("changes", "--base", "r17", "--head", "r18", "--json"))
    item, = scan["items"]
    if item["field"] != "retry_minutes" or item["file"] != "quartz.json":
        raise ValueError("This scenario requires one change to the retry window")

    # Both answers are read from the actual CLI output. The note supplies the review signal.
    before = {"revision": "r17", "retry_minutes": int(item["previous"].removesuffix("m"))}
    now = {"revision": "r18", "retry_minutes": int(item["committed"].removesuffix("m")),
           "manual_replay": current["manual_replay"]}
    incident = revisions["incident"]
    age, recovery, tick = (incident[k] for k in ("age", "recovery", "next_retry"))
    if (not all(type(x) is int for x in (age, recovery, tick))
            or not 10 <= age < recovery < tick < now["retry_minutes"] < 60
            or not 0 < before["retry_minutes"] <= tick):
        raise ValueError("The worker must retry only under the new policy after recovery")

    def deliveries(rule):
        active = int(tick < rule["retry_minutes"])
        return {"replay": active + 1, "wait": active, "hold": 0, "cancel": 0}

    counts = [deliveries(before), deliveries(now)]
    choices = [
        ("replay", "Replay the receipt now", "The replay and original each deliver once."),
        ("wait", "Wait for the next tick", "The original job delivers once on its next attempt."),
        ("hold", "Pause the job for review", "The pause blocks the next attempt until a human intervenes."),
        ("cancel", "Cancel the pending job", "Cancellation stops the only pending delivery."),
    ]
    card = {"q": "Would you replay this job?", "category": "quartz",
            "choices": [{"id": k, "t": label, "why": why, "ok": counts[1][k] == 1}
                        for k, label, why in choices]}
    if validate_cards([card]):
        raise ValueError("Invalid card")
    transitions = [{"miss": leitner.grade({"b": b}, False)["b"],
                    "pass": leitner.grade({"b": b}, True)["b"]}
                   for b in range(leitner.MAX_BOX + 1)]
    # Synthetic import times describe the build. Raw notes stay out of the HTML.
    notes = [{k: m[k] for k in ("mentions", "review", "verification", "conflict")}
             for m in item["mentions"]]
    return {"id": "example/quartz", "schema": 3, "before": before, "now": now,
            "reason": git("log", "-1", "--format=%B", "r18"), "incident": incident,
            "base": scan["base"][:12], "head": scan["head"][:12], "notes": notes,
            "candidate": item["review_candidate"], "counts": counts, "boxes": transitions, "card": card}


def build(revisions=None, history=None):
    request = {"revisions": revisions if revisions is not None else fixture("revisions.json"),
               "history": history if history is not None else fixture("history.json")}
    with tempfile.TemporaryDirectory() as directory:
        timestamp = "2026-01-01T00:00:00+0000"
        env = {"HOME": str(Path(directory).resolve()), "PATH": os.defpath,
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp, "HF_HUB_OFFLINE": "1"}
        script = ("import runpy,sys,json; sys.path.insert(0,sys.argv[1]); "
                  "print(json.dumps(runpy.run_path(sys.argv[2])['generate'](json.load(sys.stdin))))")
        output = subprocess.check_output(
            [sys.executable, "-I", "-c", script, str(PROJECT), str(Path(__file__).resolve())],
            input=json.dumps(request).encode(), cwd=directory, env=env, timeout=50)
        return json.loads(output)


def render(data):
    page = (ROOT / "src" / "index.html").read_text()
    for name in ("style.css", "model.js", "app.js"):
        page = page.replace("{{" + name + "}}", (ROOT / "src" / name).read_text())
    return page.replace("{{data}}", json.dumps(data, sort_keys=True).replace("<", r"\u003c"))


if __name__ == "__main__":
    (ROOT / "demo.html").write_text(render(build()))
    print("Built demo.html from a synthetic Git history using gaius changes.")
