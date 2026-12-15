#!/usr/bin/env bash
# Prompt retrieval remains opt-in. The helper receives the hook JSON on stdin.
[[ "${GAIUS_PROMPT_INJECT:-0}" == 1 ]] || exit 0
dir=$(cd "$(dirname "$0")" && pwd) || exit 0
python3 -I "$dir/../gaius/hook_context.py" UserPromptSubmit --plugin 2>/dev/null
exit 0
