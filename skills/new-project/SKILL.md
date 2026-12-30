---
name: new-project
description: Set up a brand-new project for agent-hub (AGENTS.md, CLAUDE.md, .hub/ memory folder) and register it. Use when the user starts a new project or asks to create/initialise a project for the hub. For an existing repo with history, use the adopt skill instead.
---

# New project

Creates the hub layout in a new (or empty) folder. Only adds what's missing; never overwrites a file.
Run the `hub` commands from the agent-hub repo root (two folders above this skill), e.g.
`python -m hub new-project <path> ...` with that repo's venv.

1. **Get the path.** Ask where the project lives if the user didn't say. If the folder already has code
   and history, switch to the adopt skill.
2. **Detect.** Run `python -c "from hub.scaffold import detect; print(detect(__import__('pathlib').Path(r'<path>')))"`
   to see the guessed name, stack and test command (empty for a brand-new folder).
3. **Confirm with the user** before writing anything: project name, stack (comma-separated, e.g.
   `python,node`) and test command. Use their answers; never invent a test command.
4. **Preview.** Run `python -m hub new-project <path> --name <name> --stack <stack> --test-cmd "<cmd>" --dry-run`
   and show the list of files that would be created. Ask "Go ahead?".
5. **Write.** Run the same command without `--dry-run`.
6. **Show the result:** the created files, any `note:` line, and whether it was registered. "not registered"
   means there is no git `origin` remote yet: offer `git init` and `git remote add origin <url>`, then run
   `python -m hub adopt <path>` to register (it changes nothing else).
7. **Onboarding.** Ask these, one short batch, then write the answers into AGENTS.md (keep it under
   100 lines, index style; details go in `docs/`) and the test command into `.hub/project.yml`:
   - What is this project for, and who uses it? (replaces the "Purpose" line)
   - How do you build, run and test it? (Commands section)
   - Any rules agents must follow: paths not to touch, style, things that need your OK?
   - Where are the important docs or specs? (Where things are table)
   - What's being worked on now and next? (write into `.hub/state.md` Now/Next)
8. Show the final AGENTS.md diff and stop.
