#!/bin/bash
set -eu

# GUI launches often omit Homebrew and Codex CLI locations.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/Applications/Codex.app/Contents/Resources:/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS"

root="${MCP4CHATGPT_ROOT:-$HOME/Documents/MCP_Creator/MCP4ChatGPT}"
if [[ ! -d "$root/src/mcp4chatgpt" ]]; then
  echo "MCP4ChatGPT source not found at $root/src/mcp4chatgpt. Set MCP4CHATGPT_ROOT to a valid checkout." >&2
  exit 1
fi

python=""
for candidate in \
  "$root/.venv/bin/python" \
  "$HOME/Documents/MCP_Creator/MCP4ChatGPT/.venv/bin/python" \
  "$(command -v python3 || true)"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    python="$candidate"
    break
  fi
done

if [[ -z "$python" ]]; then
  echo "Python 3.10+ interpreter not found." >&2
  exit 1
fi

export MCP_PROJECT_ROOT="$root"
export PYTHONPATH="$root/src"
exec "$python" -s -m mcp4chatgpt.desktop_stdio
