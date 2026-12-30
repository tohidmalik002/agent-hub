# Agent Hub

Agent Hub runs a small team of AI coding agents from Discord. You post a task in a channel; one agent
plans it, another writes the code, another tests it, and you get a message when the branch is ready.
You can follow along and approve risky actions from your phone.

It is written in Python and drives existing agents (OpenCode and Claude Code) over the
[Agent Client Protocol](https://agentclientprotocol.com), so it doesn't replace them.

> A personal project, built with AI coding tools and tested on one Windows PC. Not production software.

## How it works

```
You ── Discord ──▶ head (one Python process)
                     ├─ router       which agent gets a message, decided by code, not a model
                     ├─ permissions  safe actions run, everything else asks you
                     ├─ guards       hop cap, loop detection, stuck-task watchdog
                     ├─ hub.db       SQLite: events, tasks, running agents, queued messages
                     └─ agents       one process each, over ACP
```

1. A plain message in a project's channel goes to the planner (`@pm`, shown as Chief).
2. The planner hands work to a coder. Coders and testers each get their own git worktree and branch.
3. Agents pass work on with a small structured message that the head reads and delivers.
4. The planner checks the result and tells you the branch is ready. You merge it.

There are seven roles in [`personas/`](personas): operator, pm, tech-lead, coder, tester, reviewer and
researcher. Each one is a Markdown file with its instructions, tools and allowed commands.

## Keeping agents under control

- **Ask by default.** For OpenCode agents, edits, shell commands and web fetches need approval unless a
  rule allows them. Requests arrive in `#needs-you` with Approve and Reject buttons.
- **Short allow-lists per role.** A coder can run tests and commit in its own worktree without asking.
- **Optional auto mode uses fixed rules, not a model.** A model judging safety can be talked round by text the
  agent has read. Anything the rules don't recognise goes to you. See [`automode.py`](hub/head/automode.py).
- **Secrets.** Files that look like credentials are never auto-approved, and the hub's own notes are scanned
  for secrets before they are pushed.
- **One owner.** The bot only takes orders from the Discord user ID you configure.

These rules check what agents ask to do. They are not a sandbox: an approved test run still executes the
project's code on your machine.

## What broke in the first live run

| What happened | Fix |
|---|---|
| Agents could run shell commands without asking | Edits, shell and web fetches ask by default |
| The coder switched branches in a folder other agents were using | Coders, testers and tech leads get their own worktree and branch |
| A coder read a real handoff as an example and did nothing | Handoffs are delivered as "new work for you" |
| A line like `Diff vs main: 1 file` broke the message format | Such values are repaired; unreadable messages go back to the sender, at most twice |
| A website could have read the local dashboard through DNS rebinding | The dashboard checks the `Host` header |

## Known limits

- If the head stops while an agent is working, that task can stay marked as working after a restart.
- On one small coding task it took three to four times as long as Claude Code alone, while using less than
  half as much Claude. Hand-offs have a cost, so it doesn't pay off for small tasks.
- Agents don't merge branches. You review and merge.

## Setup

You need Python 3.11+, git, [OpenCode](https://opencode.ai) signed in to OpenCode Go, and a Discord bot with the
Message Content intent. To use Claude for some roles, also install and sign in to `claude-agent-acp`.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e .[dev]    # .venv/bin/python on Linux and macOS
```

Set the bot token as `DISCORD_TOKEN` in your environment or in a `.env` file here. Then create two files in
`~/.agent-hub/` (or the folder in `HUB_HOME`):

```yaml
# discord.yml
guild_id: 111111111111111111     # your server
owner_id: 222222222222222222     # your user ID
groups:
  my-project: my-project         # group: channel name
```

```yaml
# head.yml
projects:
  my-project: C:/path/to/my-project
default_model: opencode-go/deepseek-v4.1-flash
auto: []                         # groups that use auto mode
```

```bash
python -m hub discord --check    # validate discord.yml
python -m hub head               # start the bot and the agents
python -m hub web                # optional read-only dashboard on 127.0.0.1:8765
```

Session summaries (`hub worker`) call a script you supply: `llm.py`, which takes `--system` and reads text on
stdin. Point `AGENT_TOOLKIT` at its folder. The rest works without it.

## Tests

```bash
sh scripts/test
```

The tests use a fake agent, so they need no Discord server, API key or model.

## License

[MIT](LICENSE)
