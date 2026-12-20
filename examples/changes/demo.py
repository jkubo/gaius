"""Run a real two-revision exercise without using any personal data."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--practice", action="store_true", help="Try a question before seeing the diff")
    parser.add_argument("--git-only", action="store_true", help="Repeat without Gaius retrieval")
    opts = parser.parse_args()
    with TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        repo = home / "repo"
        repo.mkdir()
        env = {"PATH": os.defpath, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "HF_HUB_OFFLINE": "1"}

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                            *args], cwd=repo, env=env, check=True, stdout=subprocess.DEVNULL)

        def gaius(*args, **kwargs):
            bootstrap = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from gaius import DB_PATH, main
if DB_PATH.resolve() != Path.cwd().parent / ".gaius" / "facts.db":
    raise RuntimeError("Expected a temporary database")
main()
"""
            project = Path(__file__).resolve().parents[2]
            subprocess.run([sys.executable, "-I", "-c", bootstrap, str(project), *args],
                           cwd=repo, env=env, check=True, **kwargs)

        git("init", "-q")
        for workers, days in [(2, 21), (3, 6)]:
            (repo / "api.json").write_text(json.dumps({"workers": workers}))
            (repo / "orchid.yaml").write_text(f"""apiVersion: garden.example/v1
kind: Archive
metadata: {{namespace: green, name: orchid}}
spec:
  backup:
    retentionPolicy: {days}d
""")
            git("add", "api.json", "orchid.yaml")
            git("commit", "-q", "-m", "Archive and worker settings")

        if not opts.git_only:
            sessions = home / "sessions"
            sessions.mkdir()
            notes = [
                "Orchid backup retention is 21 days for the nightly archive used during recovery drills.",
                "Orchid trace retention is 21 days so the on-call team can compare recurring latency spikes.",
            ]
            for n, note in enumerate(notes):
                event = {"uuid": f"example-{n}", "isCompactSummary": True,
                         "message": {"content": f"2. Key Technical Concepts\n- {note}"}}
                (sessions / f"summary-{n}.jsonl").write_text(json.dumps(event) + "\n")
            gaius("--sessions-dir", str(sessions), "retire", stdout=subprocess.DEVNULL)

        flags = ["--git-only"] if opts.git_only else []
        if opts.practice:
            gaius("practice", *flags)
            gaius("practice", "--report")
        else:
            gaius("changes", *flags)
            if not opts.git_only:
                gaius("changes", "--review")


if __name__ == "__main__":
    main()
