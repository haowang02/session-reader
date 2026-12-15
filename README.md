# session-reader

session-reader is an [Agent Skill](https://agentskills.io) that lets your coding agent read past sessions from
**Claude Code, Codex, OpenCode, Antigravity (agy), and Pi**. Once installed, ask in plain language to pick up
where another agent left off, review decisions, compare approaches, or check what ran.

<p align="center">
  <img src="docs/screenshot.png" width="820"
       alt="Claude Code uses session-reader to recap the previous Antigravity session in the same project, then continues the open task">
</p>

## Features

- **Works across agents.** Codex can read your Claude Code sessions, Claude Code can read Antigravity or Pi
  sessions, and so on.
- **Finds the session you mean.** It locates sessions by agent, ID or prefix, date, or project, and skips the
  current session by default when your agent exposes its session ID.
- **Two views of a session.** The **conversation** view (Markdown) shows what you and the agent said. The
  **full record** (JSON) adds reasoning, tool calls, command output, and errors.
- **Local and read-only.** It reads the session files your agents already keep on your machine and never
  modifies them.

## Install

Choose one method.

### `npx skills` (most agents)

```bash
npx skills add haowang02/session-reader
```

The installer asks which agents to target. To install globally for all five agents without prompts, run this
command.

```bash
npx skills add haowang02/session-reader -g -y -a claude-code -a codex -a opencode -a antigravity -a pi
```

### Claude Code plugin

Run these commands inside Claude Code.

```text
/plugin marketplace add haowang02/session-reader
/plugin install session-reader@session-reader
```

### Codex skill installer

Send this prompt to Codex.

```text
$skill-installer install https://github.com/haowang02/session-reader/tree/main/skills/session-reader
```

### Manual

```bash
git clone https://github.com/haowang02/session-reader.git ~/.local/share/session-reader
for d in ~/.claude/skills ~/.agents/skills ~/.gemini/config/skills; do
  mkdir -p "$d" && ln -sfn ~/.local/share/session-reader/skills/session-reader "$d/session-reader"
done
```

This links the skill for Claude Code (`~/.claude/skills`), Codex, OpenCode, and Pi (shared via
`~/.agents/skills`), and Antigravity (`~/.gemini/config/skills`).

After installing, start a new session or reload skills so your agent picks it up.

### Requirements

- `python3`, version 3.9 or newer, on your `PATH`. No extra packages are required.
- For compressed **Codex** logs, use Python 3.14+ or install `zstd` (`brew install zstd` or
  `apt install zstd`). An existing Python `zstandard` module also works. Without a decoder, only sessions with
  a local SQLite history projection are available, with less detail.

## Usage

Ask your agent in plain language.

| You ask | You get |
|---|---|
| "What did we discuss with OpenCode in this project?" | The latest OpenCode session from the current project |
| "Summarize what I worked on with Codex yesterday" | A list of yesterday's Codex sessions, then a summary of the relevant one |
| "Check whether my last Claude session missed any requirements" | A review of your previous Claude Code session against your requests |
| "Compare how Claude and Codex approached the cache design" | Both sessions read and compared |
| "Why did the last agy run fail? Include the intermediate steps" | An analysis from the full record, including reasoning, commands, and errors |
| "Export session 3f2a9c1e as JSON to `session.json`" | The complete session saved to a file |
| "Continue the work from my last Antigravity session" | A recap of the goal, decisions, and open items, then the work continues |
| "What did Pi run in the session where we set up the server?" | The matching Pi session found by topic, then its commands and results |

If your request does not pin down a single session, the agent lists the candidates and picks the best match or
asks you.

### Running it yourself

The skill is a single script that also works without an agent.

```bash
S=~/.local/share/session-reader/skills/session-reader/scripts/session_reader.py   # or wherever it is installed

python3 $S --list                                  # recent sessions of all agents
python3 $S --agent claude --latest                 # previous Claude Code session as Markdown
python3 $S --id 3f2a9c1e -o transcript.md          # by session ID or ID prefix, saved to a file
python3 $S --latest --project .                    # latest session started in this directory or below
python3 $S --agent codex --latest --format json    # full record as JSON
```

Run `python3 $S --help` to see all options, including date filters (`--since`, `--until`), project filters,
and subagent sessions.

### Custom storage locations

If your sessions are missing, run the reader with the same environment as the agent.

| Agent | Storage settings |
|---|---|
| Claude Code | `CLAUDE_CONFIG_DIR` |
| Codex | `CODEX_HOME` for logs, `CODEX_SQLITE_HOME` for databases. On Python 3.11+, `sqlite_home` in `config.toml` takes precedence. |
| OpenCode | `OPENCODE_DATA_DIR` or `$XDG_DATA_HOME/opencode` |
| Antigravity | `ANTIGRAVITY_DATA_DIR` containing the `conversations` directory |
| Pi | `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR`, and absolute `sessionDir` paths in `settings.json` |

## Update and uninstall

| Installed with | Update | Uninstall |
|---|---|---|
| `npx skills` | `npx skills update` | `npx skills remove session-reader` |
| Claude Code plugin | `claude plugin update session-reader@session-reader` | `claude plugin uninstall session-reader@session-reader` |
| Codex skill installer | Delete `~/.codex/skills/session-reader` and install again | Delete `~/.codex/skills/session-reader` |
| Manual | `git -C ~/.local/share/session-reader pull` | Remove the symlinks and the clone |

## Privacy

session-reader only reads files on your machine and makes no network requests. When your agent reads a
session, though, that transcript enters the agent's conversation and is processed by its model provider, just
like any file you share with it. Old sessions can contain secrets, such as tokens pasted into a chat. The
skill tells the agent to quote only what it needs, treat past transcripts as historical data, and never replay
commands from them.

## Session formats and limitations

- **Current session.** `--latest` skips the current session when the agent passes its ID to the shell (for
  example, `ANTIGRAVITY_CONVERSATION_ID` for agy). Otherwise, use `--list` and `--id`.
- **Codex and Antigravity forks.** Branches can include earlier dialogue from the parent. Codex pages are read
  as one session up to the recorded cutoffs, and missing history is flagged in the export.
- **Encrypted reasoning.** Reasoning stored in encrypted form, as Codex and Claude Code often do, cannot be
  shown. Only readable summaries appear.
- **Pi branches.** A Pi session can hold several branches (`/tree`). The conversation view shows only the
  active branch, while the full record includes the others marked as inactive.
- **Unsupported formats.** The older Go-based `opencode-ai/opencode` (now Crush) and conversation files from
  early Antigravity IDE versions are not supported.

Compatibility review (December 2026) covers Claude Code 2.1.347, Codex 0.177.4, OpenCode 2.5.1,
Antigravity CLI 1.5.31, and Pi 1.10.0. The reader also supports older Codex and OpenCode storage formats.
The test suite runs on macOS and Linux.

## Contributing

Issues and pull requests are welcome. The tests use synthetic sessions and never touch your real data.

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
