"""Default Summarizer: one-shot call through your own llm.py script (any cheap model, no tools)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

DEFAULT_TOOLKIT = Path.home() / ".agent-hub" / "toolkit"


def toolkit_dir() -> Path:
    """AGENT_TOOLKIT env var, else ~/.agent-hub/toolkit."""
    env = os.environ.get("AGENT_TOOLKIT")
    return Path(env) if env else DEFAULT_TOOLKIT


def default_summarizer(system: str, text: str, timeout: int = 180) -> str:
    """Run `python <toolkit>/llm.py --system <system>` with `text` on stdin; return the model's reply.

    No shell; UTF-8 both ways. Raises RuntimeError (with stderr) on a missing toolkit, a timeout,
    a non-zero exit or an empty reply.
    """
    script = toolkit_dir() / "llm.py"
    if not script.is_file():
        raise RuntimeError(f"agent toolkit not found: {script} (set AGENT_TOOLKIT)")
    system = system.encode("utf-8", errors="replace").decode("utf-8")  # lone surrogates can't go in argv
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--system", system],
            input=text.encode("utf-8", errors="replace"), capture_output=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"llm.py timed out after {timeout}s") from e
    except OSError as e:
        raise RuntimeError(f"cannot run llm.py: {e}") from e
    # Bytes both ways: text mode would turn "\n" into "\r\n" on Windows.
    out = proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()[-2000:]
    if proc.returncode != 0:
        raise RuntimeError(f"llm.py exited {proc.returncode}: {err}")
    if not out:
        raise RuntimeError(f"llm.py returned nothing: {err}")
    return out
