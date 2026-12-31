"""Keep the suite off the machine it runs on. Set before any test imports gaius.

The operator's config changes module constants read at import, and the default
telemetry database is the live one: each run added about 30 rows to it, which the
health monitor then reported as ranking failures.
"""
import atexit
import os
import shutil
import tempfile

_state = tempfile.mkdtemp(prefix="gaius-tests-")
atexit.register(shutil.rmtree, _state, ignore_errors=True)
# Paths below ~/.gaius are made at import too, so a test that forgets to replace one must not find the real home.
# The embedding model's cache stays where it is: without it every test would ask the network for it.
os.environ.setdefault("HF_HOME", os.path.expanduser("~/.cache/huggingface"))
os.environ["HOME"] = os.path.join(_state, "home")
os.mkdir(os.environ["HOME"], 0o700)
os.environ["GAIUS_CONFIG"] = os.devnull
os.environ["GAIUS_OPENCODE_DB"] = os.path.join(_state, "no-opencode.db")
os.environ["GAIUS_AGY_DIR"] = os.path.join(_state, "no-agy")
os.environ["GAIUS_TELEMETRY_DB"] = os.path.join(_state, "telemetry.db")
for _k in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID", "ANTIGRAVITY_AGENT"):
    os.environ.pop(_k, None)
