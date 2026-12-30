# Agent Hub

Runs a team of AI coding agents from Discord over the Agent Client Protocol. Start with `README.md`.

## Commands
- Setup: `python -m venv .venv && .venv/Scripts/python -m pip install -e .[dev]`
- Test: `sh scripts/test` (pytest, then checks that exported agent files are up to date)
- After editing `personas/`: `python -m hub export`, then `python scripts/build-plugin.py`

## Where things are
| Need | Read |
|---|---|
| Head daemon, router, guards, auto mode | `hub/head/` |
| Driving agents over ACP | `hub/acp/` |
| Discord bot and approvals | `hub/discord_bot.py` |
| Roles (edit these, then export) | `personas/*.md` |
| Models, routing, agent commands | `config/` |

## Rules
- Never commit `.env` or credentials.
- Generated, don't edit by hand: `.claude/agents/`, `.opencode/agents/`, `plugin/`.
