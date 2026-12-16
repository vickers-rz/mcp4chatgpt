from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[1]
CONTROL = ROOT / "MCP4ChatGPT.command"


def test_control_script_shell_syntax():
    result = subprocess.run(
        ["sh", "-n", str(CONTROL)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_safe_public_profile_is_explicit_and_non_full_access():
    text = CONTROL.read_text(encoding="utf-8")
    assert ('MCP_BIND_HOST="' + "$" + '{MCP_PUBLIC_BIND_HOST:-0.0.0.0}"') in text
    assert ('MCP_PUBLIC_BASE_URL="' + "$" + '{MCP_PUBLIC_PROFILE_BASE_URL:-https://mcp.runzhe.uk}"') in text
    assert ('MCP_EXTERNAL_TUNNEL="' + "$" + '{MCP_PUBLIC_EXTERNAL_TUNNEL:-1}"') in text
    assert 'MCP_COMPUTER_MODE="off"' in text
    assert 'MCP_PERSONAL_FULL_ACCESS="0"' in text
    assert 'start-public|public-start) restart_public_profile ;;' in text
    assert 'restart-public|public-restart) restart_public_profile ;;' in text

    start = text.index("restart_public_profile() {")
    end = text.index("\n}\n", start)
    body = text[start:end]
    assert "enable_public_profile" in body
    assert "stop_all" in body
    assert "start_all" in body


def test_full_access_profile_is_explicit_compact_and_personal():
    text = CONTROL.read_text(encoding="utf-8")
    assert 'MCP_PERSONAL_FULL_ACCESS="${MCP_FULL_PERSONAL_FULL_ACCESS:-1}"' in text
    assert 'MCP_TOOL_EXPOSURE="${MCP_FULL_TOOL_EXPOSURE:-compact}"' in text
    assert 'MCP_COMPUTER_MODE="${MCP_FULL_COMPUTER_MODE:-interact}"' in text
    assert 'MCP_COMPUTER_ALLOWED_APPS="${MCP_FULL_COMPUTER_ALLOWED_APPS:-*}"' in text
    assert 'restart-full|full-restart) restart_full_access ;;' in text


def _mock_control(tmp_path, curl_body):
    control = tmp_path / CONTROL.name
    shutil.copy2(CONTROL, control)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def stub(path, body):
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    stub(scripts / "rotate_logs.sh", "exit 0")
    stub(scripts / "start.sh", "echo mock-start-failed >&2; exit 42")
    stub(scripts / "start_tunnel.sh", "echo unexpected-tunnel-start; exit 0")
    stub(bin_dir / "curl", curl_body)
    stub(bin_dir / "pgrep", "exit 1")
    stub(bin_dir / "sleep", "exit 0")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
    return control, env


def test_menu_start_failure_is_not_masked(tmp_path):
    control, env = _mock_control(tmp_path, "exit 7")
    result = subprocess.run(
        ["sh", str(control)], input="1\n\nq\n",
        capture_output=True, text=True, env=env, timeout=10,
    )
    assert "mock-start-failed" in result.stderr
    assert "Action exited with status 1" in result.stdout
    assert "unexpected-tunnel-start" not in result.stdout


def test_check_discovers_running_public_profile(tmp_path):
    control, env = _mock_control(tmp_path, """
for arg do url="$arg"; done
case "$url" in
  http://127.0.0.1:8766/health|https://example.invalid/health)
    printf '%s\\n' '{"ok":true}' ;;
  */.well-known/oauth-protected-resource/mcp)
    printf '%s\\n' '{"resource":"https://example.invalid/mcp","authorization_servers":["https://example.invalid/oauth"]}' ;;
  https://example.invalid/.well-known/oauth-authorization-server/oauth)
    printf '%s\\n' '{"issuer":"https://example.invalid/oauth"}' ;;
  *) exit 22 ;;
esac
""")
    result = subprocess.run(
        ["sh", str(control), "check"], capture_output=True,
        text=True, env=env, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert '"issuer": "https://example.invalid/oauth"' in result.stdout
    result = subprocess.run(
        ["sh", str(control), "status"], capture_output=True,
        text=True, env=env, timeout=10,
    )
    assert "Public health: ok (https://example.invalid/health)" in result.stdout
    assert "Running Connector URL: https://example.invalid/mcp" in result.stdout
    assert "Selected profile Connector URL: http://127.0.0.1:8766/mcp" in result.stdout
    env.update(MCP_EXTERNAL_TUNNEL="1", MCP_PUBLIC_BASE_URL="https://selected.invalid")
    result = subprocess.run(
        ["sh", str(control), "start"], capture_output=True, text=True, env=env, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "Public health: unavailable (https://selected.invalid/health)" in result.stdout
    assert "unexpected-tunnel-start" not in result.stdout
    check = subprocess.run([control, "check"], capture_output=True, text=True, env=env, timeout=10)
    assert check.returncode != 0


def test_external_start_reports_local_and_public_health_independently(tmp_path):
    control, env = _mock_control(tmp_path, """
for arg do url="$arg"; done
case "$url" in
  http://127.0.0.1:8766/health) exit 0 ;;
  */.well-known/oauth-protected-resource/mcp)
    echo '{"resource":"http://localhost:8766/mcp"}' ;;
  *) exit 22 ;;
esac
""")
    env.update(MCP_EXTERNAL_TUNNEL="1", MCP_PUBLIC_BASE_URL="https://selected.invalid")
    result = subprocess.run([control, "start"], capture_output=True, text=True, env=env, timeout=10)
    assert result.returncode == 0
    assert "Local health: ok" in result.stdout
    assert "Public health: unavailable (https://selected.invalid/health)" in result.stdout
    assert "unexpected-tunnel-start" not in result.stdout


def test_managed_tunnel_timeout_fails_start(tmp_path):
    control, env = _mock_control(tmp_path, """
for arg do url="$arg"; done
[ "$url" = http://127.0.0.1:8766/health ]
""")
    shutil.copy2(CONTROL.parent / "scripts/start_tunnel.sh", tmp_path / "scripts/start_tunnel.sh")
    tmux = tmp_path / "bin/tmux"
    tmux.write_text('#!/bin/sh\n[ "$1" = new-session ]\n')
    tmux.chmod(0o755)
    env.update(MCP_PUBLIC_BASE_URL="https://selected.invalid", CLOUDFLARED=str(tmux))
    result = subprocess.run([control, "start"], capture_output=True, text=True, env=env, timeout=10)
    assert "public health is not ready" in result.stdout
    assert result.returncode != 0
