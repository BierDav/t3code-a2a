# t3code-a2a

Exposes [T3 Code](https://github.com/pingdotgg/t3code) as an
[A2A](https://a2a-protocol.org) (Agent2Agent, protocol 1.0) agent. An A2A
client sends a coding task; t3code-a2a runs it in a T3 Code thread through
T3's [outside-agents MCP server](https://github.com/pingdotgg/t3code/blob/main/docs/user/outside-agents.md)
and returns the agent's reply, an optional structured result and every file
the agent delivers, as A2A artifacts.

It is generic: any coding task that fits a T3 thread works.

```
A2A client ──JSON-RPC / HTTP+JSON──▶ t3code-a2a ──MCP (OAuth)──▶ T3 Code ──▶ Claude / Codex / …
             ◀─ task, artifacts ───             ◀─ thread state ─
```

Built on the official [`a2a-sdk`](https://github.com/a2aproject/a2a-python)
1.x (JSON-RPC and HTTP+JSON bindings, A2A 1.0 with 0.3 compatibility).
[hybroai/a2a-adapter](https://github.com/hybroai/a2a-adapter) was considered
as a base; it does not fit a backend whose work outlives the adapter process:
its executor ties each task to an in-process coroutine (no resuming after a
restart), drops messages without text (file- or data-only tasks), and returns
one `response` artifact.

## Setup

With Nix:

```sh
nix run github:BierDav/t3code-a2a -- --help
```

With uv:

```sh
uv sync
uv run t3code-a2a --help
```

The flake has `packages.<system>.default`, `overlays.default` and a dev shell
(`nix develop`: uv, Python, ruff).

## Sign in to T3 Code

T3's MCP server uses OAuth without a client id or secret; a sign-in is
approved with a one-time pairing code and lasts 30 days (T3 issues no refresh
tokens).

**On T3's own machine (unattended).** `login --auto` mints the pairing code
itself with the owner's `t3` CLI: a five-minute T3 session that may create
pairing codes (`t3 auth session issue --scope access:write …`), revoked right
after, then the same OAuth flow. Run it before the server starts and daily,
so the session is renewed well before it runs out:

```sh
t3code-a2a -c config.toml login --auto --renew-before-days 15
```

It does nothing while the stored session has more than 15 days left, and
revokes the previous session after a renewal. `--t3` (or
`T3CODE_A2A_T3_CLI`) names the CLI; the default is `~/.t3/bin/t3`, then `t3`
on `PATH`.

**From anywhere (by hand).**

1. In T3 Code open **Settings → Sharing & access**, create a pairing code
   for an app and choose **Supervised** (or create one on the host with
   `t3 auth pairing create`).
2. On the host that runs t3code-a2a:

   ```sh
   t3code-a2a -c config.toml login                       # asks for the code (hidden)
   t3code-a2a -c config.toml login --pairing-code-file f  # or from a file
   t3code-a2a -c config.toml login --browser              # or approve on T3's sign-in page
   ```

`login` registers a client, completes the PKCE flow with the pairing code and
saves the session in `<state_dir>/t3-credentials.json` with mode 0600
(`t3.credentials_file` to move it). `--access` picks another access level
(`read-only`, `approval-required` = Supervised, `auto-accept-edits`, `auto`,
`full-access`); it caps the permission mode of every thread t3code-a2a starts.

`t3code-a2a status` shows when the session expires, the server warns in its
log in the last 5 days and `/healthz` reports `t3Credential: ok | expired |
missing`. The running server picks up a new credential file by itself.
`t3code-a2a logout` revokes the session.

## Run

```sh
openssl rand -hex 32 > ~/.config/t3code-a2a/bearer-token   # inbound token
t3code-a2a -c config.toml serve
```

- Agent card: `GET /.well-known/agent-card.json` (also `/.well-known/agent.json`), no auth.
- JSON-RPC: `POST /` (`SendMessage`, `GetTask`, `ListTasks`, `CancelTask`, …).
- HTTP+JSON: `POST /message:send`, `GET /tasks/{id}`, `POST /tasks/{id}:cancel`, …
- Every A2A call needs `Authorization: Bearer <token>`.
- `GET /healthz`: liveness and T3 credential state, no auth.

Clients should send `A2A-Version: 1.0`.

## Configuration

A TOML file (`-c` or `T3CODE_A2A_CONFIG`); see
[examples/config.toml](examples/config.toml) for every key.

| Key | Env override | Default | Meaning |
|---|---|---|---|
| `server.bind`, `server.port` | `T3CODE_A2A_BIND`, `T3CODE_A2A_PORT` | `127.0.0.1`, `8765` | Listen address |
| `server.public_url` | `T3CODE_A2A_PUBLIC_URL` | `http://<bind>:<port>` | URL in the agent card |
| `server.auth_token_file` | `T3CODE_A2A_AUTH_TOKEN_FILE` | required | Inbound bearer token (≥ 16 chars) |
| `server.allow_unauthenticated` | `T3CODE_A2A_ALLOW_UNAUTHENTICATED` | `false` | Only for loopback testing |
| `server.force_return_immediately` | | `true` | `SendMessage` never waits for the run |
| `server.state_dir` | `T3CODE_A2A_STATE_DIR` | `~/Library/Application Support/t3code-a2a` or `$XDG_STATE_HOME/t3code-a2a` | Task folders, credential, SQLite |
| `t3.mcp_url` | `T3CODE_A2A_T3_MCP_URL` | `http://127.0.0.1:3773/mcp` | T3's MCP endpoint |
| `t3.credentials_file` | `T3CODE_A2A_T3_CREDENTIALS_FILE` | `<state_dir>/t3-credentials.json` | Written by `login` |
| `t3.project_id` | `T3CODE_A2A_T3_PROJECT_ID` | none: a Scratch folder per thread | T3 project the threads run in |
| `t3.runtime_mode` | `T3CODE_A2A_T3_RUNTIME_MODE` | `approval-required` | Permission mode of launched threads |
| `t3.placement_profile` | | none | Used when no model is chosen |
| `t3.title_prefix` | | `A2A: ` | Thread titles |
| `t3.use_attachments` | | `false` | Also upload input files as T3 attachments |
| `models.allowed.<id>` | | none | A T3 `modelSelection` (`instanceId`/`provider`, `model`, `options`) |
| `models.default` | | none | Model id used when the client names none |
| `prompt.prefix` | | empty | Text in front of every task |
| `prompt.template_file` | `T3CODE_A2A_PROMPT_TEMPLATE_FILE` | built in | `string.Template` with `$prefix $task $attachments $input_dir $output_dir $task_dir $output_note $follow_up` |
| `files.max_input_bytes`, `files.max_artifact_bytes` | | 50 MiB | Limits |

## Sending a task

A message's parts:

- **text**: the task.
- **file** (`raw` bytes): saved to the task's `in/` folder; the prompt lists
  the paths. `url` parts are listed in the prompt, not downloaded.
- **data**: passed to the agent as JSON in the prompt (large ones as a file).
  A data part `{"outputSchema": {...}}` (or one with metadata
  `{"kind": "outputSchema"}`) sets the output schema instead.

Message metadata (all optional): `outputSchema` (JSON Schema), `model` (an id
from `models.allowed`), `title`.

Each task gets a folder `<state_dir>/tasks/<task id>/` with `in/` and `out/`.
The prompt tells the agent to put every deliverable into `out/`. When the run
completes, the task carries these artifacts:

- `response`: the agent's final reply (text/markdown);
- `output`: the structured result as a data part, when an output schema was given;
- one artifact per file in `out/` (sub-folders kept in the name), as raw bytes
  with its media type (e.g. `application/wasm`, `text/plain`). Symlinks and
  files over the size limit are skipped and named in the status message.

`SendMessage` returns the task right away (state `WORKING`, metadata
`t3.threadId`, `t3.runId`, `t3.link`). Poll `GetTask` until it reaches a final
state or `INPUT_REQUIRED`.

Example (JSON-RPC):

```sh
curl -s http://127.0.0.1:8765/ \
  -H "Authorization: Bearer $(cat ~/.config/t3code-a2a/bearer-token)" \
  -H 'A2A-Version: 1.0' -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{
        "messageId":"m1","role":"ROLE_USER",
        "parts":[{"text":"Write the word pong into pong.txt."}]}}}'
```

## How A2A maps to T3

| A2A | T3 |
|---|---|
| First message of a new `contextId` | `t3_thread_launch` (project or Scratch, model, runtime mode, output schema) |
| New task in a known `contextId` | `t3_thread_send` to the same thread, `mode: queue` |
| Reply to an `INPUT_REQUIRED` task | text: `t3_thread_send` `mode: auto`; data `{"requestId", "answers"}`: `t3_pending_request respond` |
| `GetTask` | the task store, which the tracker keeps current with `t3_thread_wait` long-polls |
| `CancelTask` | `t3_thread_interrupt` of the task's run |

| T3 run status | A2A task state |
|---|---|
| `preparing`, `queued`, `starting`, `running` | `WORKING` |
| `waiting` with an open question | `INPUT_REQUIRED` (the questions as text and a `pendingRequests` data part) |
| a pending permission approval (T3 keeps the run `running`; the thread's `pendingRequestCount` shows it) | `INPUT_REQUIRED` with the command or edit to approve; continues by itself once you approve in T3 |
| `completed` | `COMPLETED` with the artifacts above |
| `failed`, `rolled_back` | `FAILED` (with the agent's last reply) |
| `interrupted`, `cancelled` | `CANCELED` |
| T3 credential missing or expired | new tasks `FAILED` with a sign-in hint; running ones wait |
| message without content, model not allowed | `REJECTED` |

The tracker's bookkeeping (context → thread, task → run) is in
`<state_dir>/bridge.sqlite` and A2A tasks in `<state_dir>/a2a-tasks.sqlite`,
so tasks that were running when the server stopped are followed again after a
restart.

## Limitations

- **Permission mode.** With a Supervised sign-in, threads run in
  `approval-required` mode: the agent asks in T3 before edits and commands, and
  the A2A task sits in `INPUT_REQUIRED` until you approve in T3 Code (desktop
  or phone). Approvals cannot be given over A2A (T3's MCP cannot approve a
  permission request). For unattended use, sign in with a higher access level
  and raise `t3.runtime_mode` to match, e.g. `auto-accept-edits` or `auto`.
- **No streaming or push notifications.** The card says so; clients poll
  `GetTask`.
- **Cancel** interrupts the T3 run; work the agent already did stays.
- **Files** are handed over by path on the same machine. `use_attachments`
  also uploads them to T3 (images and files up to T3's limits, at most 8).
  `url` parts are not downloaded.
- **One owner.** One bearer token; every caller sees every task.
- **Sessions expire after 30 days** (T3 has no refresh tokens); `login --auto
  --renew-before-days` renews them on T3's machine, otherwise sign in again.
- The model of a context is fixed by its first message.

## Development

```sh
uv sync
uv run pytest            # unit tests against a fake T3 MCP server
uv run ruff check . && uv run ruff format --check .
```

The smoke test runs one real task (`a2a-smoke`, a Scratch thread writing
`pong`) against the local T3 Code:

```sh
T3CODE_A2A_SMOKE=1 uv run pytest -s -m smoke
```

It uses the credential in the default state folder
(`T3CODE_A2A_SMOKE_CREDENTIALS` to change it).
