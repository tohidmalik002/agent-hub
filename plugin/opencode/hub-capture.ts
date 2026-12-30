// OpenCode plugin: on `session.idle`, queue the session for the hub journal.
// Spawns `python -m hub.capture --from opencode` (hub root as cwd) with the event JSON on stdin,
// detached, and swallows every error so OpenCode is never slowed down or broken by the hub.
// Failures are noted in $HUB_HOME/logs/capture.log (default ~/.agent-hub).
// Interpreter: $HUB_PYTHON, else the hub's .venv, else `python` on PATH.
// Install: symlink into ~/.config/opencode/plugin/ (or a project's .opencode/plugin/); if you copy it
// instead, set HUB_ROOT to the hub checkout.
import type { Plugin } from "@opencode-ai/plugin"
import { spawn } from "node:child_process"
import { appendFileSync, existsSync, mkdirSync, realpathSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

function log(msg: string): void {
  try {
    const dir = join(process.env.HUB_HOME || join(homedir(), ".agent-hub"), "logs")
    mkdirSync(dir, { recursive: true })
    appendFileSync(join(dir, "capture.log"), `${new Date().toISOString()} hub-capture.ts: ${msg}\n`)
  } catch {
    // logging is best effort
  }
}

function python(root: string): string {
  if (process.env.HUB_PYTHON) return process.env.HUB_PYTHON
  for (const c of [join(root, ".venv", "Scripts", "python.exe"), join(root, ".venv", "bin", "python")]) {
    if (existsSync(c)) return c
  }
  return "python"
}

export const HubCapture: Plugin = async ({ directory }) => ({
  event: async ({ event }) => {
    if (event.type !== "session.idle") return
    try {
      let root = process.env.HUB_ROOT
      if (!root) {
        // hooks/opencode/hub-capture.ts -> repo root (follows a symlinked install)
        root = join(dirname(realpathSync(fileURLToPath(import.meta.url))), "..", "..")
        if (!existsSync(join(root, "hub"))) {
          log(`no hub/ package under ${root}; set HUB_ROOT to the hub checkout`)
          return
        }
      }
      const py = python(root)
      const child = spawn(py, ["-m", "hub.capture", "--from", "opencode"], {
        cwd: root,
        detached: true,
        stdio: ["pipe", "ignore", "ignore"],
        windowsHide: true,
      })
      child.on("error", (e) => log(`cannot run ${py}: ${e.message}`))
      child.on("exit", (code) => {
        if (code) log(`${py} exited ${code}`)
      })
      child.stdin?.on("error", () => {})
      child.stdin?.end(
        JSON.stringify({
          hook_event_name: event.type,
          session_id: event.properties.sessionID,
          cwd: directory,
          event,
        }),
      )
      child.unref()
    } catch (e) {
      log(`spawn failed: ${e instanceof Error ? e.message : String(e)}`)
    }
  },
})
