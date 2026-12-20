"""Read two local Git trees, never a checkout, its filters or its index."""

from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

from .config import MAX_BYTES, Value, parse, safe_name


class ScanError(Exception):
    """A message safe to display even if Git, YAML or a source path contained secrets."""


@dataclass(frozen=True)
class Change:
    file: str
    resource: tuple
    path: tuple
    old: Value
    new: Value
    backup_bucket: str = ""

    @property
    def field(self):
        return ".".join(self.path).replace(".[", "[")

    @property
    def label(self):
        return " ".join(filter(None, (self.file, "/".join(self.resource), self.field)))


def _git(repo, *args):
    # Ignore inherited GIT_DIR and GIT_INDEX_FILE, e.g. inside a hook.
    env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_LAZY_FETCH": "1",
           "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        return subprocess.run(
            ["git", "-C", repo, "--no-replace-objects", "--literal-pathspecs", *args],
            capture_output=True, check=True, timeout=30, stdin=subprocess.DEVNULL, env=env,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScanError("Cannot read local Git history. Check the repo, revisions and clone depth.") from exc


def repository_root(repo):
    """Use one history per checkout, even when invoked in a subdirectory."""
    # --show-cdup is empty at the root and in a bare repository.
    up = _git(repo, "rev-parse", "--show-cdup").decode("ascii").strip()
    return (Path(repo) / up).resolve()


def _commit(repo, ref):
    return _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def _blob(repo, oid):
    if int(_git(repo, "cat-file", "-s", oid)) > MAX_BYTES:
        raise ValueError("oversize blob")
    return _git(repo, "cat-file", "blob", oid)


def discover(repo, *, base=None, head="HEAD", since=None, paths=()):
    """Find net scalar changes at stable addresses. Return coverage alongside results."""
    tip = _commit(repo, head)
    if since is not None:
        if not re.fullmatch("[1-9][0-9]{0,3}d", since):
            raise ScanError("Use a lookback such as --since 30d.")
        start = _git(repo, "rev-list", "--first-parent", "-1",
                     f"--before={since[:-1]} days ago", tip).decode().strip()
        if not start:
            raise ScanError("History does not reach that far back. Choose --base explicitly.")
    else:
        start = _commit(repo, base or tip + "^1")

    raw = _git(repo, "diff-tree", "-r", "--raw", "-z", "--no-commit-id", "--no-abbrev",
               "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all",
               start, tip, "--", *paths)
    counts = Counter(compared=0, skipped=0, unsupported=0)
    changes = []
    entries = iter(raw.split(b"\0")[:-1])
    for header, name in zip(entries, entries):
        file = PurePosixPath(os.fsdecode(name))
        if file.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        old_mode, new_mode, before, after, status = header.decode().split()
        parts = file.parts
        if len(parts) == 3 and parts[0] in {".github", ".forgejo"} and parts[1] == "workflows":
            parts = parts[1:]
        if (status != "M" or not old_mode.startswith(":100") or not new_mode.startswith("100")
                or not all(map(safe_name, parts))):
            counts["skipped"] += 1
            continue
        if counts["compared"] + counts["unsupported"] >= 512:
            raise ScanError("More than 512 configurations. Narrow the range or pass --path.")
        try:
            skipped = set()
            prior, current = {}, {}
            old, new = (parse(_blob(repo, oid), is_json=file.suffix.lower() == ".json",
                              unsupported=skipped, buckets=buckets)
                        for oid, buckets in ((before, prior), (after, current)))
        except ValueError:
            counts["unsupported"] += 1
            continue
        counts["compared"] += 1
        counts["unsupported_values"] += len(skipped)
        for address in sorted(old.keys() & new.keys()):
            a, b = old[address], new[address]
            if a.unit == b.unit and a.amount != b.amount:
                resource, path = address
                alias = ""
                if "backup" in path and prior.get(resource) == current.get(resource):
                    alias = current.get(resource, "")
                changes.append(Change(str(file), *address, a, b, alias))

    return start, tip, dict(counts), changes
