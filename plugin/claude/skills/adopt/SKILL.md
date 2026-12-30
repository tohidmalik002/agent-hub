---
name: adopt
description: Bring an existing repo under agent-hub without disturbing it (adds AGENTS.md, CLAUDE.md, .hub/ only where missing, appends .gitignore/.gitattributes lines) and register its git remote. Use when the user wants the hub to manage, track or remember an existing project or repo.
---

# Adopt an existing project

Adds the hub layout to a repo that already exists. Nothing existing is rewritten: missing files are
created, missing lines appended, and a CLAUDE.md with its own content is left untouched and reported.
Run the `hub` commands from the agent-hub repo root (two folders above this skill) with that repo's venv.

1. **Get the path** of the repo (ask if the user didn't say). It must already exist.
2. **Detect.** Run `python -c "from hub.scaffold import detect; print(detect(__import__('pathlib').Path(r'<path>')))"`
   and read the repo's README / existing AGENTS.md / CLAUDE.md to understand it.
3. **Confirm with the user** the detected name, stack and test command. If any is wrong, adopt first,
   then fix `.hub/project.yml` and AGENTS.md by hand in step 7 (adopt itself takes no overrides).
4. **Preview.** Run `python -m hub adopt <path> --dry-run` and show what would be created or changed,
   plus any `note:` line (e.g. CLAUDE.md has its own content). Ask "Go ahead?".
5. **Write.** Run `python -m hub adopt <path>`.
6. **Show the result:** created/changed files, notes, and whether it was registered in projects.yml.
   - CLAUDE.md note: it was not changed. If it doesn't import AGENTS.md, offer to add the line `@AGENTS.md`
     (or move its content into AGENTS.md) — only with the user's OK.
   - "not registered": the repo has no `origin` remote; add one, then rerun `python -m hub adopt <path>`.
7. **Onboarding.** If AGENTS.md was just created, ask in one short batch and write the answers into it
   (under 100 lines, index style; facts only, nothing guessed):
   - What is this project for, and who uses it?
   - How do you build, run and test it? Is the detected test command right?
   - Rules agents must follow: protected paths, style, what needs your OK?
   - Where are the key docs, specs and entry points?
   - What's in progress now and next? (goes into `.hub/state.md`)
   If AGENTS.md already existed, only offer to add missing sections (Status, Commands, Rules, Where things are).
8. Show the final diff and stop. Don't commit unless the user asks.
