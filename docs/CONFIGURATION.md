# Configuring a Pirate

One file per Pirate, `/etc/boring-pirates/NAME/config.json`, written by the
install and owned by the administrator from then on. The Pirate reads it at
start: restart `boring-pirate@NAME` after a change (an active assignment is
interrupted). `pirate_describe` shows a flavour's effective configuration.
The file holds no secret.

## The file

```json
{
  "provider": "mistral",
  "checkout": "/home/ACCOUNT/work",
  "descriptor_file": "/home/ACCOUNT/handbook/descriptor.json",
  "default_timeout_seconds": 120,
  "max_timeout_seconds": 600,
  "retention_seconds": 604800,
  "provider_request_timeout_seconds": 300,
  "provider_idle_timeout_seconds": 120,
  "execution": {
    "name": "NAME",
    "default_cwd": "/home/ACCOUNT/work",
    "allowed_roots": ["/home/ACCOUNT/work"],
    "task_socket_path": "/run/boring-pirate-tasks/NAME.sock",
    "task_unit_prefix": "boring-pirate-task-NAME",
    "task_cgroup_parent": "/system.slice/system-pirateNAME.slice",
    "output_limit_bytes": 65536
  },
  "service_authority": {"...": "from pirate-add"},
  "caps": {"max_turns": 60, "max_output_tokens": 8192},
  "profiles": {
    "default": {
      "active": true,
      "model": "mistral-small-2603",
      "workdir": ".",
      "handbook": "/home/ACCOUNT/handbook/INSTRUCTIONS.md",
      "allowed_tools": ["file_list", "file_patch", "file_read", "file_read_bytes",
                        "file_search", "file_write", "file_write_bytes"],
      "max_turns": 12
    }
  }
}
```

| Part | |
|---|---|
| `provider` | mistral, openai, anthropic, openai_compat or script. One provider per Pirate. |
| `provider_endpoint` | HTTP(S) API base URL: required for openai_compat, optional for openai and anthropic (defaults `https://api.openai.com/v1`, `https://api.anthropic.com/v1`; for a gateway), refused for mistral and script. Routing/access policy belongs to the deployment. |
| `checkout`, `descriptor_file` | Where it works and finds its self-description. |
| `service_authority` | Required: the Crocodile controller's authority socket and UID, from `pirate-add`. Used to verify Pond registration identities and obtain service grants. |
| timeouts, `retention_seconds` | Assignment default and maximum, one provider request, how long transcripts are kept. |
| `execution` | Where its commands run (`exec`): working roots, task socket, units, slice, output limit. Optional; without it no flavour can have `exec`. |
| `caps` | Upper bounds for per-call overrides: `max_turns` (default 60) and `max_output_tokens` (default 8192). Optional. |
| `profiles` | The flavours, by name. |

Where it listens, keeps its transcripts and finds its key is the unit's, not the
file's: systemd makes the directories of `boring-pirate@NAME.service` and names
them to the Pirate. The socket is `$RUNTIME_DIRECTORY/pirate.sock`
(`/run/boring-pirate-NAME/`), the transcripts are in `$STATE_DIRECTORY`
(`/var/lib/boring-pirate-NAME`), the key is `$CREDENTIALS_DIRECTORY/PROVIDER-api-key`
(`LoadCredential=`; the key itself is in `/etc/boring-pirates/NAME/credentials/`,
root only). `socket`, `history_dir` and `key_file` in config.json are refused
(before 0.3.9 they were required: remove them when you upgrade).

## Pond admission

The Crocodile description owns each Pirate's admitted `ponds` under
`[pirate_services.callers.NAME]`. `pirate-add NAME --ponds a,b` adds Ponds to
an existing Pirate. There is no worker UID list in the Pirate configuration;
legacy `client_uids` is refused.

Discovery alone grants no access. Before registration the Pirate asks the
configured controller to vouch for its admission and the registration socket's
worker UID, then verifies that socket's actual peer UID. It sends its installed
version and trusts the worker only after an explicit acceptance naming the
Pirate and Pond. The Crocodile checks the Pirate's version at registration;
a refusal names the unsupported version and required range. The Pirate's
ordinary deploy requirement sets its Crocodile floor.

A removed or replaced registration socket loses its accepted identity. Before
handling work the Pirate also verifies that the controller still admits the
pair, so a lingering worker socket cannot preserve a withdrawn grant. An
unavailable controller prevents that request from running.

## The API key

The provider's key never goes into `config.json`, a Pond or a chat.

| | |
|---|---|
| Kept in | `/etc/boring-pirates/NAME/credentials/PROVIDER-api-key` (for example `mistral-api-key`), owner root, mode 0600, in a folder of mode 0700: not even the Pirate's own account can read it |
| Handed over | by systemd when `boring-pirate@NAME.service` starts (`LoadCredential=`), as `/run/credentials/boring-pirate@NAME.service/PROVIDER-api-key` (`$CREDENTIALS_DIRECTORY`) |
| Read | once, when the Pirate starts; it keeps the key in memory |
| Set | by the installer: typed at the terminal (hidden), or `--key-file FILE`; a key already there is kept, also on reinstall and redeploy |

**Changing the key** (a new key from the provider, or the old one revoked).
As root, on the Pirate's host; replace NAME and PROVIDER (`mistral` unless
`--provider` said otherwise). The key is typed at a hidden prompt, so it never
shows in the terminal, the shell history or a process list; the new file is
written next to the old one, set to 0600 explicitly (a default ACL on the
folder would override the umask) and then moved over it:

```bash
sudo bash -c 'umask 077; read -rsp "New API key: " k; echo; [ -n "$k" ] || exit 1; printf "%s\n" "$k" > /etc/boring-pirates/NAME/credentials/PROVIDER-api-key.new && chmod 600 /etc/boring-pirates/NAME/credentials/PROVIDER-api-key.new && mv /etc/boring-pirates/NAME/credentials/PROVIDER-api-key.new /etc/boring-pirates/NAME/credentials/PROVIDER-api-key'
sudo stat -c '%U %a %n' /etc/boring-pirates/NAME/credentials/PROVIDER-api-key
sudo systemctl restart boring-pirate@NAME.service
```

Expected: `root 600 ...`. The restart fails the assignments running at that
moment (as every restart of a Pirate does), so choose a quiet minute. Then
check from a Pond: `pirate_list` shows the Pirate `available` again; a short
assignment answers instead of ending with `provider_unauthorized`.

An AI working in a Pond cannot do this itself (it needs root, and the key must
not pass through the chat): it prepares the three lines with NAME and
PROVIDER filled in, the person runs them and types the key.

## Flavours

Each entry of `profiles` is one flavour; only `active` ones are offered.

| Key | |
|---|---|
| `active`, `model` | Required. |
| `workdir` | Relative to `checkout`; default `.`. |
| `handbook` | One file, or null: what the model is told first. Read at the start of every assignment; its hash is recorded. It must lie outside the checkout. Never give a flavour a writable file root over it (or over its digest_file): the model could rewrite the rules every later run starts from. exec cannot, its sandbox keeps the home read-only except the work root; the installer makes `handbook/` root's (readable by the Pirate's group). |
| `allow_overrides` | Default false. True: a run may carry `overrides` (below); false: a run with overrides is refused `forbidden`, never run without them. |
| `allowed_tools` | Omitted: no tools. |
| `allowed_services` | Omitted: every service currently granted to the Pirate. A list narrows those grants; `[]` allows none. |
| `files` | File roots (named, read/write, deny, limits; the Crocodile's file policy). Omitted: one root `work` at `workdir`. Roots may not overlap. A root may be as wide as `/` (read-only, for looking around); the Pirate's UID and its units' sandbox are the boundary. A root strictly inside the checkout is refused (the Pirate can replace folders there, and the root's own path is resolved once, at start), so a flavour with another `workdir` than `.` needs explicit roots. Protected directories: the key's, the state directory (the transcripts), `/run/credentials`, `/proc`, `/sys` and `/dev`. A root equal to or inside one is refused; a root containing one gets it as a `deny` entry automatically. They stay protected because the file tools run inside the Pirate process, which holds the key (its own memory is readable to it under `/proc`) and writes the transcripts. |
| `max_turns` | Default 12. |
| `max_service_calls` | Optional: after this many `service_call`s in one assignment, further ones are refused with a message to write the result. |
| `write_reminder_after` | Optional: after this many tool calls without a file write, one user message asks to write the result now. |
| `digest_file` | Optional: a short text file (at most 4 KiB, outside the checkout) of key rules. On every model call it is appended to the end of the last message (the prompt on the first call, then the latest tool result) and not kept in the conversation, so the rules stay next to the answer in long assignments without reading as a new task. Its sha256 is part of the profile revision. |
| `"mistral": {...}` | The provider's own settings: `max_tokens` (default 8192), `temperature`, `reasoning_effort`, `top_p`, `random_seed`, `stop`, `presence_penalty`, `frequency_penalty`, `safe_prompt`, `service_tier`, `prompt_mode`, and `stream` (default true: streamed, with the idle timeout; false: one answer at the end). Only the provider folder knows these; another provider has its own block. |

A flavour needs service tools in `allowed_tools`. Crocodile owns the service
and role grants; `allowed_services` is only an optional local restriction.
Grant changes need no Pirate restart: listing and tokens read the current
Crocodile authority. A flavour description reports `allowed_services: null`
when there is no local restriction; use `service_list` for actual grants.
Follow [Let a Pirate call a service](https://github.com/the-boring-crocodile/boring-crocodile/blob/main/docs/SERVICES_AND_PIRATES.md#let-a-pirate-call-a-service).
Restart only when changing the Pirate configuration itself.

## Per-call overrides

A flavour with `allow_overrides: true` takes an optional `overrides` object
with a run (through the Crocodile: `job_start(pirate={..., "overrides": ...})`).
Everything is optional. Tools and services only narrow the flavour's; turns
and output tokens may go above the flavour's own values, up to the Pirate's
`caps`:

| Key | |
|---|---|
| `system` | Text (at most 32 KiB) that replaces the handbook for this run. |
| `tools`, `services` | Only narrow the flavour. With no local service restriction, an explicit list selects within current Crocodile grants; it grants nothing by itself. |
| `max_turns` | 1 to `caps.max_turns`. |
| `settings` | The provider block for this run, merged over the flavour's and checked by the provider folder; `max_tokens` at most `caps.max_output_tokens`. Any key of the block can change (for Mistral also `safe_prompt` and `stream`). |

Unknown keys, a tool or service outside the flavour's and values above the
caps are refused `invalid_request`. The model, the endpoint and the key are the
Pirate's and cannot be overridden, nor can the file roots, the timeouts or the
service grants. With `system` the flavour's `digest_file` is not sent (it
repeats the handbook's rules). The model is told the effective tool policy.
The transcript's `assignment` record keeps the overrides in full (the system
text included) and `system_sha256`; the result reports `overrides_used` and
`system_sha256`. `pirate_describe` shows `allow_overrides` and `caps`.

## Local script provider

Set `"provider": "script"` for a dedicated Pirate. Install it with an absolute
`--script-command` pointing to an administrator-installed executable. Omit
`--key-file` and `--endpoint`. Install Bubblewrap at `/usr/bin/bwrap` and
enable user namespaces for it. The provider checks sandbox startup before
offering a flavour. A newly installed default flavour has empty tool and
service allowances.

In the flavour set `"script": {"command": ["/opt/runner/bin/replay"]}`.
The command is an argv list with no shell expansion. Its executable must be
under `/usr/bin`, `/usr/local/bin` or an installed `/opt` package directory.
It and its ancestors must be root-owned and unwritable by other users, and
its executable or mounted bundle must be outside the Pirate's writable roots.
For an `/opt` command, its executable directory is visible to the program
read-only. Keep its supporting files in that directory. The caller cannot
override the script settings.

Each turn starts a fresh process with a private network and PID namespace.
It sees read-only system executables and libraries and an empty `/tmp` for
scratch. The sandbox omits the Pirate's checkout, home, authority socket,
transcripts and credentials. Its input consists of the assignment
conversation and the effective tool schemas. Existing Pirate permissions
and the Pond's service grants apply to each proposed call.

One UTF-8 JSON object on stdin supplies `protocol: "pirate-script/1"`,
`pirate`, `flavour`, `model`, `messages`, `tools`, `turn`, `max_turns` and
`workdir`. Write one UTF-8 JSON object to stdout with `text`, or with
`tool_calls` using `id`, `name` and object `arguments`. Use a fresh ID for
each call in the assignment. The next turn includes the tool results.
An optional terminal `finish_reason` of `length` marks the job incomplete.
The conversation carries replay state across turns. The result counts
script turns as `model_calls` with zero tokens.

Optional settings include `timeout_seconds` (defaults to 60 s or the
shorter provider request budget), `max_stdout_bytes` (up to 1 MiB),
`max_stderr_bytes` (up to 64 KiB), and `env` for explicit string values.
The sandbox supplies its own home, locale and executable search path.
Oversized or invalid stdout fails the turn. Stderr is bounded and recorded
in the transcript, outside the conversation. A timeout or job stop tears
down the sandbox.

## Requests to the provider

HTTP providers use the shared client (`boring_pirates/common/chat.py`).
Mistral and OpenAI-compatible servers use Chat Completions, OpenAI uses
Responses, and Anthropic uses Messages. The API key goes in an
`Authorization: Bearer` header.

Direct completions are streamed by default. Each has an absolute budget of
provider_request_timeout_seconds, covering HTTP attempts and waits; a local
model may generate for minutes, so set it to the longest answer you allow. A
streamed completion also fails when no data has arrived for
provider_idle_timeout_seconds (default 120, at most the request budget), so a
server that stopped is noticed long before the budget ends. Local servers are
silent while they read a long prompt and while they generate a tool call:
Ollama 0.40.10 sends a whole tool call as one chunk at its end (26 s for about
1500 tokens on an RTX 4070). Set the idle time above the longest of those; for
a 131k context, 300 s. A server that answers a streamed request with
plain JSON is read as JSON. Connection failures and
HTTP 429/500/502/503/504 retry with doubling waits from 1 to 16 seconds, but a new
attempt starts only within the first 60 seconds of the call. After each wait,
the retry window is checked again; when it has closed, the last provider failure
is returned without another request. An attempt admitted within that window may
finish later, within the independent request budget.
Read timeouts and other HTTP errors are not retried. The assignment's own
deadline/cancellation still wins. Failures use the existing provider_* reasons.
[OpenAI background flavours](#discounted-openai-background-requests) and
[Anthropic batch flavours](#anthropic-message-batches) apply the request budget
to each HTTP exchange (including retries where enabled), not to the wait
between polls. Both need a long Pirate `max_timeout_seconds` (currently 1800 s
for these flavours) and a job timeout that allows for all turns. This is a job
limit, not a guarantee that the provider will finish within it.

Before rolling back to code that predates these settings, remove
`completion_window` and `background_poll_seconds` from affected `openai` blocks
and `batch` and `batch_poll_seconds` from affected `anthropic` blocks. Older
code refuses unknown keys at startup, even if a setting is disabled.

At start the Pirate asks once (10 seconds, no retry) about each flavour's model:
Mistral's model card (a model Mistral does not know, cannot call tools while
the flavour allows tools, or cannot see images while it allows view_image is
not offered; a planned retirement is logged as a warning), an
OpenAI-compatible server's model list (below). No answer is no reason to
refuse a flavour.

## OpenAI-compatible chat servers

Use provider openai_compat with provider_endpoint set to the server's API base,
for example http://model-server.example.test:11434/v1. The endpoint accepts
HTTP or HTTPS; embedded credentials, query strings and fragments are refused.
The operator configures reachability and access control. There is no separate
host allow-list in Pirate code.

An openai_compat flavour has an openai_compat block:

```json
{
  "max_tokens": 2048,
  "reasoning_effort": "none"
}
```

`max_completion_tokens` replaces `max_tokens` for a server whose reasoning
models require it (set one of the two). Other optional keys are temperature
(0–2), top_p (0–1), seed (integer >=0), stop (nonempty text or list of
nonempty texts), reasoning_effort (none, minimal, low, medium, high, xhigh,
max; servers take subsets), keep_reasoning (boolean, default false), stream
(boolean, default true; false only for a server that cannot stream) and
nullable_type_list (boolean, default false; see below).
Unknown settings are refused. The server/model must support the requested
settings; OpenAI compatibility is not proof of every API feature.

By default, returned reasoning is removed from conversation messages; only
its character count is recorded in the transcript's per-turn usage. With
keep_reasoning=true, the returned reasoning field remains in the message and
is sent back on later turns. This explicit option also stores that text in the
transcript. The adapter supplies zero for missing prompt/completion token counts.

The tools describe an argument that may be null, such as `expected_sha256`
when a file is created, as `anyOf` with a null branch. Some servers offer the
model only the other branch: llama.cpp serving Gemma 4 (observed 2026-11) then
sends the text "null" or an invented hash, the tool refuses it and the model
repeats the call. With nullable_type_list=true this flavour sends such an
argument as `"type": ["string", "null"]` instead. Only plain fields are
rewritten, where both forms accept the same values: one type, with nothing
beyond enum, title, description and string or number limits. Other shapes keep
`anyOf`. Leave the option off unless the server needs it: some hosts refuse
type lists.

Startup asks /models once, for at most10 seconds. A successful list without the
configured model keeps that flavour from being offered. An unreachable server
is a warning: the flavour remains available for a later assignment. The list
does not establish tool/vision capabilities; verify those with actual tasks.
For `view_image`, `openai_compat` sends `image_url` as a Chat Completions
object (`{"url": "data:..."}`); Mistral still receives the data URL as a string.

Ollama ignores the local credential placeholder; it does not provide endpoint
authentication. Keep its credential file/systemd handoff so the Pirate's startup
contract is the same for every provider. Local setup:
[Ollama OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility).

## OpenAI (Responses API)

Provider `openai` reaches OpenAI's own API through its Responses endpoint
(`POST /v1/responses`), not chat completions: on 2026-11-19 OpenAI's model
pages said gpt-6.1-terra calls tools only through Responses and gpt-6-luna
only at reasoning effort `none` in chat completions, and a Pirate needs tools.
The Pirate translates its conversation; flavours and tools are as for every
provider. The key's credential name and file are `openai-api-key`.

```json
"provider": "openai",
"profiles": {
  "luna":  {"active": true, "model": "gpt-6-luna",    "allowed_tools": ["..."], "openai": {"reasoning_effort": "low"}},
  "terra": {"active": true, "model": "gpt-6.1-terra", "allowed_tools": ["..."], "openai": {"reasoning_effort": "medium"}},
  "sol":   {"active": true, "model": "gpt-6.2-sol",   "allowed_tools": ["..."], "openai": {"reasoning_effort": "high", "max_output_tokens": 32000}}
}
```

An `openai` block takes `max_output_tokens` (default 8192; it includes
reasoning tokens, so give a high effort room), `reasoning_effort` (none,
minimal, low, medium, high, xhigh, max), `verbosity` (low, medium, high),
`service_tier` (auto, default, flex, priority), `stream` (default true for
ordinary requests), `completion_window` (`2h` or `8h`, off when omitted),
and `background_poll_seconds` (default 30, minimum 5).
Unknown settings are refused. Not every model takes every effort (gpt-6.2-sol
refuses `none`): the API's refusal ends the assignment as `provider_rejected`
with OpenAI's words in the transcript.

The Pirate sends its opening instructions (the handbook or its per-call
replacement, plus the tool policy) as a `developer` message at the start of
`input` so OpenAI can cache them with the rest of the shared prompt prefix.
Later system messages stay in conversation order as `developer` messages.
The Pirate does not send top-level `instructions`. Each request sends a
`prompt_cache_key` based on the opening system message alone (the handbook or
its per-call replacement, plus the tool policy), not on the prompt: every run
of a flavour with the same system text shares one key, so a later run can
reuse the instructions an earlier run cached, and a different system text gets
a different key. The `mistral` provider keys its requests the same way. The
Pirate keeps OpenAI's default prompt-cache policy; no configuration change is
needed.

Requests set `store: false` (but see background mode below). The Pirate sends
OpenAI's encrypted reasoning items back on the next turn; they stay in
the Pirate's memory and the transcript records only a reference
(`openai_reasoning`) and the count. After a restart, or about a thousand
turns later, a reference is forgotten and that turn is sent without its
reasoning; the conversation is otherwise complete. [Run usage](#run-usage)
includes reasoning tokens as a breakdown of output tokens.

At start the Pirate asks `GET /models/MODEL` once: an unknown model (404)
keeps that flavour from being offered; no answer is only a warning. The entry
does not say what the model can do; tools and images are proven by tasks.

### Discounted OpenAI background requests

Set `"completion_window": "2h"` or `"8h"` in the flavour's `openai` block
for [background mode](https://developers.openai.com/api/docs/guides/background).
OpenAI targets completion within the selected window at 30% or 40% below
Standard model token rates, respectively. Check the linked provider guide for models that support discounted windows.
GPT-6.2 Sol does not offer Flex. Leave `stream` unset or set it to `false`;
leave `service_tier` unset or set it to `"default"` (Standard). The Pirate
refuses other values for these settings with a window configured.

Each model turn submits a response and polls every `background_poll_seconds`
while it is queued or running. Tools still work, but the next turn with the
tool results has its own wait, so use these flavours for jobs that need few
turns. The Pirate sends the conversation again on follow-ups; it does not request
higher queue priority with a continuation ID. Set a job timeout that allows for
those waits, within the Pirate's `max_timeout_seconds`. In this mode
`provider_request_timeout_seconds` bounds each submit, poll (including retries)
or cancel exchange separately; it does not bound the wait between requests.
Poll GETs use the [usual retry window and backoff](#requests-to-the-provider).
Submission and cancellation POSTs are not retried. On job stop or timeout,
polling stops and the Pirate makes one best-effort cancellation request if it
has the response ID and the response has not reached a terminal status.
Cancellation has a three-second cap and uses the remaining cleanup time if shorter.
An uncertain outcome logs the response ID and a short cause. A completed response
continues the model loop. Failed, incomplete or cancelled responses end the assignment
as provider failures. Their reported tokens count toward run usage.

OpenAI temporarily stores background response data for retrieval even with
`store: false`. Standard requests outside the discounted windows cannot
reuse prompt-cache entries created by discounted requests. Without
`completion_window`, ordinary OpenAI requests are unchanged.

## Anthropic (Messages API)

Provider `anthropic` reaches Claude through Anthropic's Messages API
(`POST /v1/messages`, API version `2026-10-21`). The key's credential name and
file are `anthropic-api-key`; it goes out as `Authorization: Bearer`, which the
API accepts.

```json
"provider": "anthropic",
"profiles": {
  "haiku":  {"active": true, "model": "claude-haiku-5-5",  "allowed_tools": ["..."], "anthropic": {"effort": "medium"}},
  "sonnet": {"active": true, "model": "claude-sonnet-5-5", "allowed_tools": ["..."], "anthropic": {"effort": "medium"}},
  "sonnet-batch": {"active": true, "model": "claude-sonnet-5-5", "allowed_tools": ["..."], "anthropic": {"effort": "medium", "batch": true, "cache_ttl": "1h"}},
  "opus":   {"active": true, "model": "claude-opus-5-5",   "allowed_tools": ["..."], "anthropic": {"effort": "high", "max_tokens": 64000}}
}
```

An `anthropic` block takes `max_tokens` (default 32000; thinking counts
toward it, so give a high effort room), `effort` (low, medium, high, xhigh,
max; without it the model's default applies, and not every model takes every
level), `cache_ttl` (`5m`, the API's default, or `1h`), `stream`
(default true), `batch` (default false) and `batch_poll_seconds` (default 30,
minimum 5). Unknown settings are refused; sampling settings such as
temperature do not exist for this provider (API version 2026-10-21 refuses them).

Thinking is adaptive: the model decides how much to think, steered by effort.
Each assistant turn goes back to the API exactly as it was returned, thinking
blocks and their signatures included; the turns stay in the Pirate's memory and
the transcript records only a reference (`anthropic_content`) and the number of
thinking blocks. After a restart, or about a thousand turns later, a turn is
sent rebuilt from the transcript's form, without its thinking.

Claude's newest models check that nothing before a returned thinking block has
changed. The Pirate's loop changes an earlier message in two cases: a newer
image replaces an older one with a note, and a flavour's digest rides on the
latest message only. Requests therefore ask the API to drop such a block
instead of failing (`prefix_mismatch_behavior: "drop_block"`, beta
`thinking-binding-controls-2026-08-01`), and the turn's usage counts each drop
(`thinking_dropped`). Prompt caching is automatic (a top-level
`cache_control`). [Run usage](#run-usage) totals cache reads, cache writes,
and dropped thinking blocks.

At start the Pirate asks `GET /models/MODEL` once: an unknown model (404)
keeps that flavour from being offered; no answer is only a warning.

### Anthropic Message Batches

Set `"batch": true` to use Anthropic's [Message Batches API](https://platform.claude.com/docs/en/build-with-claude/batch-processing),
priced at 50% of standard rates. A batch flavour submits one request per
model turn and polls every `batch_poll_seconds` until the batch ends. It
preserves the regular Messages parameters, including prompt caching, but
always sets `stream` to false. Tools are still allowed: the next turn, with
the tool results, is another batch and has its own wait. Use `"cache_ttl": "1h"`
as in the example: five-minute cache entries usually expire before the next
batch runs.

Most batches finish within an hour; Anthropic expires them after 24 hours.
Use batch flavours for work with few turns, such as reviews with the brief
inline. Batch flavours need a long `max_timeout_seconds` on the Pirate so jobs
can request a timeout that covers all their batch waits.
`provider_request_timeout_seconds` applies to each submit, poll, result
download or cancellation (including any retries and backoff), not the overall
wait. Poll and results GETs retry connection failures and HTTP
429/500/502/503/504/529 with the [usual retry window and backoff](#requests-to-the-provider).
Submission retries only when the connection could not be established; it is
not retried after a lost response or HTTP error that might conceal an accepted
batch. Status bodies over 64 KiB and result bodies over 4 MiB are rejected.

On job stop or timeout the Pirate stops polling and attempts to cancel an
unfinished batch if Anthropic has returned its ID. Cancellation has a three-second
cap and uses the remaining cleanup time if shorter. An uncertain outcome logs the
batch ID and a short cause. The Pirate accepts a gateway results URL only on the
configured provider's origin.

## Run usage

The run result's `usage` sums the counts supplied by the provider adapter in
each turn's usage:

| Field | What it counts |
|---|---|
| `input_tokens` | Input tokens. For Anthropic, this includes both cache reads and cache writes. |
| `output_tokens` | Output tokens, including any reasoning tokens. |
| `cached_input_tokens` | Input tokens read from the prompt cache. |
| `cache_write_input_tokens` | Input tokens written to the prompt cache, billed by Anthropic at a higher rate than ordinary input. |
| `reasoning_tokens` | The reasoning portion of `output_tokens`, not additional output. |
| `thinking_dropped` | Thinking blocks dropped by the Anthropic API. |

On answered calls, missing prompt/completion counts default to zero. OpenAI
and Anthropic also default missing cache-read counts to zero. For
`cached_input_tokens`, `cache_write_input_tokens`, `reasoning_tokens`, and
`thinking_dropped`, if any answered turn lacks a valid count from the adapter,
the run total for that field is `null` (unknown), not a partial sum. A reported
zero stays zero: for example, an empty Anthropic `input_transformations` list
reports zero drops, but an omitted list leaves the count unknown.

If a provider call goes unanswered, all six totals are `null`. If OpenAI
reports a terminal background failure, the transcript's `provider_failure`
record includes its usage; counts OpenAI didn't report stay `null`, not zero.

For discounted turns, the transcript's per-turn `usage.discount` has the same
shape for both providers:

| Provider and mode | `mode` | `window` | `id` |
|---|---|---|---|
| Anthropic Message Batches | `"batch"` | `null` | Batch ID |
| OpenAI background | `"window"` | `"2h"` or `"8h"` | Response ID |

The run's `usage.discount` holds the last reported marker. The transcript
records `provider_submission` before an asynchronous create and
`provider_accepted` with its ID before polling. Both carry the turn number.
A submission without an accepted ID leaves the provider outcome unknown.
Use known IDs to look up the existing response or batch under the original
provider account while the provider retains it. Use the Anthropic `custom_id`
to find that turn in the batch results. The transcript is a receipt for
recovery and does not resume a stopped assignment or replay its tools.

`provider_cancel_attempt` records whether cancellation was requested,
confirmed or unknown. An unknown outcome includes a short `cause`, such as
`HTTP 503` or `cancellation timed out`. The HTTP attempt has a three-second cap.
Token counts come from `provider_response` or a provider failure with reported usage.
The `completion_window` field names the requested OpenAI window.
Anthropic successful turns include `batch_id` and `custom_id` in their usage.

What each provider reports, so which totals can be `null` in practice:

| Field | anthropic | openai | mistral, openai_compat |
|---|---|---|---|
| `cached_input_tokens` | always (0 if not sent) | always (0 if not sent) | only if the server sends `prompt_tokens_details.cached_tokens` |
| `cache_write_input_tokens` | if the API sends it | never: always `null` | never: always `null` |
| `reasoning_tokens` | never: always `null` (thinking is billed as output) | if the API sends it | only if the server sends `completion_tokens_details.reasoning_tokens` |
| `thinking_dropped` | if the API sends `input_transformations` | never: always `null` | never: always `null` |

A count that is present but not a whole number of at least 0 counts as not sent.

## Checking a configuration

`boring-pirate check-config --config PATH` reads what `serve` reads before it
listens: the configuration, every active flavour's context and digest files,
the descriptor and the history directory, and refuses as `serve` would. It
prints a report (active flavours, their revisions and context files) or the
first problem, and exits 1 on a problem. It checks as the account that runs
it, so run it as the Pirate, in a unit of its own with the Pirate's key and the
paths of its state and runtime directories (the running Pirate is not touched).
Do not pass StateDirectory= or RuntimeDirectory=: systemd would apply that
unit's mode (0755 by default) to the live state directory, and remove the live
runtime directory, with the Pirate's socket, when the check ends.

```
systemd-run --wait --pipe --quiet --collect -p User=ACCOUNT -p Group=pirate-clients \
  -p Environment=STATE_DIRECTORY=/var/lib/boring-pirate-NAME \
  -p Environment=RUNTIME_DIRECTORY=/run/boring-pirate-NAME \
  -p LoadCredential=PROVIDER-api-key:/etc/boring-pirates/NAME/credentials/PROVIDER-api-key \
  /opt/boring-pirates/current/bin/boring-pirate check-config \
  --config /etc/boring-pirates/NAME/config.json
```

For OpenAI's API, set PROVIDER to `openai` (credential `openai-api-key`); for
Anthropic's, `anthropic` (credential `anthropic-api-key`).
For the OpenAI-compatible provider, set PROVIDER to `openai_compat`.
The credential name and file basename are both `openai_compat-api-key`.

Inside such a unit the key is `$CREDENTIALS_DIRECTORY/PROVIDER-api-key`, and
check-config checks it there (present, not empty); a
missing key file keeps the unit from starting. The deploy's release check runs
exactly this for every Pirate, with the new code, before any restart. Run
without LoadCredential, the report says the key is "absent here".

## Limits

| | |
|---|---|
| Assignment, answer | 32 KiB each |
| Starting context, whole conversation | 128 KiB, 2 MiB |
| One tool result, IPC frame, history record | 512 KiB, 1 MiB, 4 MiB |
| Files | per flavour's file policy; default 512 KiB per file, 96 KiB output |
| Images (`view_image`) | 768 KiB, 4096 px per side, 12 Mpx |
| Service calls | at most 98 s, less when the assignment has less left (`save_to` keeps 5 s for the write); file references at most 16 and 512 KiB per call |
| Provider requests | provider_request_timeout_seconds per direct completion or per background/batch HTTP exchange; provider_idle_timeout_seconds without data while streaming; see [Requests to the provider](#requests-to-the-provider) |

A turn-limit result keeps state `incomplete` and reason `turn_limit`. Its bounded partial answer includes tool and write counts and the last available assistant update. Use `write_actions`, `tool_errors` and the assignment history to verify work.
