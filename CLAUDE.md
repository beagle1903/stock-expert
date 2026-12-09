@AGENTS.md

Precedence: user request > AGENTS.md > this file. This file holds only Claude Code specifics.

## Skills

Operator skills in `.claude/skills/`: `/routine`, `/console` (starts the web app and waits for the watchdog; named so it does not shadow the built-in `run` skill), `/refresh-data`, and `/bist`.

## Hooks

`.claude/settings.json` registers the docs Stop hook (`scripts/validate_docs_update.py`). Review it under `/hooks` after changing a hook definition.

## Browser

Browser work, including `/bist` and `/refresh-data`, uses the desktop app's built-in browser pane (`mcp__Claude_Browser__*`), not Claude in Chrome or a standalone browser.

## Subagents

The AGENTS.md subagent roles map to `.claude/agents/`; use them instead of the built-in `Explore` agent:

- Explorer → `se-explore` — Preferred model: haiku
- Implementer → `se-implement` — Preferred model: inherit (the parent session's model)
- Strategy reviewer → `se-strategy-review` — Preferred model: opus
- UI reviewer → `se-ui-review` — Preferred model: sonnet

If the Agent call fails because the model is unavailable or rejected, retry with the Agent tool's `model` override in this order; do not invent a fifth model, and if `inherit` also fails, stop and ask the user:

- se-explore: haiku → inherit
- se-implement: inherit only
- se-strategy-review: opus → sonnet → inherit
- se-ui-review: sonnet → inherit

After each subagent, report the actual model: the requested model, the model that ran if known, and whether that was a downgrade. A downgraded `se-strategy-review` remains a valid review unless the user says otherwise; do not silently re-run it on a stronger model.

`tests/test_project_subagents.py` and `tests/test_project_skills.py` pin the agents, skills, and this mapping.
