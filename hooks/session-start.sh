#!/usr/bin/env bash
# The release task updates this startup-only uvx fallback with the MCP pin.
dir=$(cd "$(dirname "$0")" && pwd) || exit 0
python3 -I "$dir/../gaius/hook_context.py" SessionStart --plugin \
    --uvx "gaius-memory @ git+https://github.com/jkubo/gaius@v0.4.0" 2>/dev/null
exit 0
