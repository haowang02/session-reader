# JSON output

`--format json` prints a single object, while `--list --format json` returns an array of session summaries.
Passing `--no-raw` omits `raw`, `raw_tables`, and each subagent's `raw` field while keeping the normalized
`events`. Check `notes` for gaps in the source history or incomplete exports.

## Top-level fields

| Field | Content |
|---|---|
| `agent`, `session_id`, `title`, `project`, `created_at`, `updated_at` | Session identity (times in UTC ISO 8601) |
| `parent_id`, `is_subagent` | Set when the session belongs to a subagent |
| `notes` | Caveats about this export, such as partial or missing data (report these to the user) |
| `stats` | Event counts by type |
| `metadata` | Agent-specific details such as model, working directory, and git branch |
| `events` | Normalized timeline in chronological order |
| `raw` | Original records as stored by the agent, with an agent-specific shape |
| `subagents` | Subagent sessions for Claude Code and Pi, each with its own `events` |
| `raw_tables` | Additional per-generation records for Antigravity |

## Events

Every event has `type` and `raw_index` (its position in `raw`). The timestamp is included when known.

| `type` | Fields |
|---|---|
| `message` | `role` (`user`, `assistant`, `developer`, `system`), `text`, and `visible`. `visible: true` marks dialogue shown in Markdown, and `false` marks injected context, meta, or synthetic messages. |
| `thinking` | `text`. Empty with `encrypted: true` when the agent stored only encrypted reasoning. |
| `tool_call` | `name`, `call_id`, and `input` |
| `tool_result` | `call_id`, `name`, `output`, plus `is_error`, `error`, and `status` when known |
| `execution` | A Codex action, or an OpenCode or Pi user shell command (`name: "user_shell"`). Fields include `command`, `cwd`, `exit_code`, and `output` when available. Pi can report `full_output_error` for truncated output. |
| `event` | `subtype` (for example `error`, `api_error`, `compact_summary`, `compaction`, `branch_summary`, `task_complete`, `turn_aborted`, `aborted`, `checkpoint`, `system_message`, `model_change`, `idle`), plus `text`, `data`, or both |

A `tool_call` and its `tool_result` share the same `call_id`.

For Codex and Antigravity, `metadata.forked_from_id` identifies a recorded fork source. `inherited: true`
marks events from a known parent prefix. Codex `raw` follows the page chain in history order up to each
recorded boundary. Antigravity side questions carry `metadata.side_question`. Claude Code can store session
links in `metadata.derived_from`. Forks are separate from subagents.

Pi events also carry `entry_id`, the ID of the session entry they come from (`label` and `context_edit` events
refer to entries by this ID). Pi sessions form trees, so events with `off_branch: true` belong to an inactive
branch left with `/tree`.

## Where shell commands appear

| Agent | Events |
|---|---|
| Claude Code | `tool_call` with `name: "Bash"` and `input.command` |
| Codex | `execution` events. The model's `tool_call` may be a wrapper script (`exec`) that runs several commands. |
| OpenCode | `tool_call` with `name: "shell"` or `"bash"` and `input.command`. User shell commands are `execution` events. |
| Antigravity | `tool_call` with `name: "run_command"` and `input.CommandLine` |
| Pi | `tool_call` with `name: "bash"` and `input.command`. Commands the user ran with `!` are `execution` events. |

## Queries

```bash
F=/tmp/session.json
jq '.stats' $F
jq '.events[] | select(.is_error == true or .subtype == "error" or .subtype == "api_error")' $F
jq -r '.events[] | select(.type == "tool_call") | "\(.timestamp) \(.name) \(.input | tostring | .[0:200])"' $F
jq '.events[] | select(.type == "execution") | {timestamp, command, exit_code}' $F
jq '[.events[] | select(.call_id == "CALL_ID")]' $F                 # one call and its result
jq '.events[] | select(.type == "thinking" and .text != "") | .text' $F
```

Without `jq`, use Python.

```bash
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); [print(e.get("timestamp"), e.get("name"), str(e.get("input"))[:200]) for e in d["events"] if e["type"]=="tool_call"]' $F
```
