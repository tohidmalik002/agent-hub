import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build-plugin.py"


def build(out: Path) -> None:
    subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out)],
        check=True,
        capture_output=True,
        text=True,
    )


def test_build_into_tmp(tmp_path):
    build(tmp_path)
    claude = tmp_path / "claude"
    opencode = tmp_path / "opencode"

    manifest = json.loads((claude / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "hub"

    hooks = json.loads((claude / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    start_cmds = [h["command"] for group in hooks["SessionStart"] for h in group["hooks"]]
    end_cmds = [h["command"] for group in hooks["SessionEnd"] for h in group["hooks"]]
    assert start_cmds == ['"${HUB_PYTHON:-python}" -m hub context --format claude-hook']
    assert any("claude-session-end.sh" in c for c in end_cmds)
    assert len(end_cmds) == 1  # one wrapper only: running both would capture each session twice
    assert (claude / "hooks" / "claude-session-end.sh").is_file()
    assert not (claude / "hooks" / "claude-session-end.cmd").exists()

    mcp = json.loads((claude / ".mcp.json").read_text(encoding="utf-8"))
    hub = mcp["mcpServers"]["hub"]
    assert hub["command"] == "${HUB_PYTHON:-python}" and hub["args"] == ["-m", "hub", "mcp"]

    assert (claude / "skills" / "new-project" / "SKILL.md").is_file()
    assert (claude / "skills" / "adopt" / "SKILL.md").is_file()
    agents = sorted(p.name for p in (claude / "agents").glob("*.md"))
    assert agents == sorted(p.name for p in (ROOT / ".claude" / "agents").glob("*.md"))
    assert "coder.md" in agents

    assert (opencode / "hub-capture.ts").read_bytes() == (ROOT / "hooks" / "opencode" / "hub-capture.ts").read_bytes()
    oc = json.loads((opencode / "opencode.json").read_text(encoding="utf-8"))
    assert oc["mcp"]["hub"] == {"type": "local", "command": ["{env:HUB_PYTHON}", "-m", "hub", "mcp"], "enabled": True}


def test_checked_in_plugin_is_current(tmp_path):
    build(tmp_path)
    committed = ROOT / "plugin"
    built_files = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    tracked_files = sorted(p.relative_to(committed) for p in committed.rglob("*") if p.is_file())
    assert built_files == tracked_files
    for rel in built_files:
        assert (committed / rel).read_bytes() == (tmp_path / rel).read_bytes(), rel
