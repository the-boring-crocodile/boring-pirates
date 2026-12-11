# Changelog

Notable changes per release, newest first ([Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
[SemVer](https://semver.org/); tags `vX.Y.Z`, candidates `vX.Y.Z-rc.N`).

## 0.4.1

### Upgrading

Update Pirates alongside Crocodile 0.5.1 in the same maintenance window
to use the new shared service budget end to end. The optional `script`
provider requires `/usr/bin/bwrap` on the Pirate host.

### Changes

- The keyless `script` provider runs administrator-installed programs in an
  isolated Bubblewrap sandbox. Scripts request the existing Pirate tools
  through a bounded JSON turn protocol. Tokens are zero.

- Assignments that reach their turn limit return an incomplete answer with
  tool and write counts and the last available assistant progress text.

- Provider `openai`: OpenAI's API through its Responses endpoint, with tools,
  images and reasoning carried between turns. Direct responses are not saved
  at OpenAI; background mode stores response data there temporarily for
  polling. The Pirate puts its opening instructions first so OpenAI can reuse
  them across turns and keeps OpenAI's default prompt-cache policy. Key
  `openai-api-key`; see CONFIGURATION, "OpenAI (Responses API)".
- OpenAI flavours can opt into discounted `2h` or `8h` background completion
  windows. Polling retries transient failures. The Pirate attempts cancellation
  when a job stops or times out and logs cancellation failures. The transcript
  records the response ID and window, and terminal failures keep any reported
  tokens for cost accounting.
- Provider `anthropic`: Claude through Anthropic's Messages API, with tools,
  images, adaptive thinking steered by `effort`, and each turn's thinking sent
  back unchanged. Key `anthropic-api-key`; see CONFIGURATION, "Anthropic
  (Messages API)". HTTP 529 (overloaded) is retried like 503.
- Anthropic flavours can opt into half-price Message Batches with `batch`.
  Each model turn runs as its own batch, including turns with tools. Allow a
  long job timeout and use a one-hour prompt cache. Polls and result downloads
  retry transient failures and reject oversized responses. Submissions retry
  only if no connection was made, to avoid duplicate charges. Failed attempts
  to cancel an active batch are logged. The transcript records the batch ID
  and custom ID of each answered batch turn for cost accounting. Discounted
  batch and OpenAI background turns share a `usage.discount` record.
- openai_compat also accepts `max_completion_tokens`. Set either that or
  `max_tokens`. reasoning_effort takes the API's full set (minimal, xhigh and max added).
- `service_call` can save verified inline PNG bytes with `save_to.format: "png"`.
- openai_compat flavour option `nullable_type_list` (default false): sends an
  argument that may be null as `"type": [X, "null"]` instead of `anyOf`, for
  servers such as llama.cpp with Gemma 4 that otherwise let the model send only
  X (a file creation then failed with expected_sha256 "null"). See
  CONFIGURATION, "OpenAI-compatible chat servers".
- `view_image` now works with llama-server: `openai_compat` sends `image_url`
  as an object instead of a string.
- Per-call overrides hold every provider's output limit to the Pirate's cap.
- Providers `openai` and `mistral` key the prompt cache by the system message
  (handbook or per-call replacement, plus the tool policy) instead of by the
  system message and the prompt, so runs of one flavour share a key and a later
  run can reuse the instructions an earlier run cached. Different system texts
  still get different keys.
- Run `usage` now includes totals for prompt-cache write tokens, reasoning
  tokens and dropped thinking blocks. These and cache-read totals are `null`
  if any answered turn lacks a valid count from the adapter for that field.
  Missing input/output counts default to zero on answered calls; an
  unanswered provider call makes all six totals `null`.

## 0.4.0 — 2026-11-19

### Upgrading

Update with Crocodile 0.5.0 in the same maintenance window. Keep Pirate
work stopped until the paired update and site checks succeed. This build
carries Common 0.8.0 and requires x86_64, glibc 2.39 or newer and Python
3.12 or newer.

After adopting the Crocodile site, review the `pirate-add` plans named by
the Pirates check. Apply the intended admissions and replace legacy
`client_uids` with the current authority configuration before retrying.
Apply the Crocodile site render so both Pirate serving processes and their
commands run in slices covered by the protected-port bind policy. See the
[paired update guide](https://github.com/the-boring-crocodile/boring-pond/blob/main/docs/updating.md).

### Changes

- Crocodile owns each Pirate's admitted Ponds. The Pirate verifies live
  worker registration and drops trust when the admission is withdrawn.
- Flavours can narrow the current service grants with `allowed_services`.
  Changes to the Crocodile's grants take effect without restarting Pirates.
- Install and removal show plans for review. Permanent retirement revokes
  the Pirate's service grants and seals the retained home and state.
- Typed outcomes and clearer preflight refusals name what needs attention.

## 0.3.11 — 2026-11-08

0.3.10 on Pond Common 0.7.13, plus documentation fixes (install blocks, release prerequisites, a picture of the whole).

- Relocked on Pond Common 0.7.13: the deploy's numbered step lines are flushed as they are
  printed, so through a pipe they keep their order with the hooks' output and a `FAILED` line.

## 0.3.10 — 2026-10-31

Upgrades from 0.3.5, as the public upgrade test found them (built on Pond Common 0.7.11):

- `deploy --check` reports every shape the deploy would refuse, all at once and read-only: the
  configuration keys and flavour settings an upgrade removes (`socket`, `history_dir`, `key_file`;
  `context_files`, `instructions`), a missing or pre-0.3.9 `rendered.json`, and each unit file the
  deploy may not replace. The deploy starts with the same list, before it prepares anything;
  before, `--check` passed and the deploy then refused one problem at a time.
- The deploy's refusal for a unit `rendered.json` does not name says what fits a clean older
  install too: name the unit with its SHA-256 and the deploy replaces it (keeping a backup); the
  drop-in advice stays for units that were edited by hand.

Upgrade: as for 0.3.9 (below); `deploy --check` now lists what is left to do. From 0.3.9 nothing
changes on the host; the units render as 0.3.9 wrote them.

## 0.3.9 — 2026-10-30

Everything since 0.3.5. Built on Pond Common 0.7.11.

Providers:

- One transport for every provider: chat completions over HTTP. Mistral no longer uses Mistral's
  SDK (the `mistralai` package and five packages only it needed are gone).
- New provider `openai_compat` for operator-configured OpenAI-compatible chat servers (local
  models): tool calls, model discovery, `provider_endpoint` and installer `--endpoint`.
- Completions are streamed and fail after `provider_idle_timeout_seconds` without data (default
  120); `"stream": false` asks for one answer. Retries on 429, 5xx and lost connections start only
  within the first 60 s of a call; a call's own budget is `provider_request_timeout_seconds`. A run
  out of that budget is reported as `timed_out`. An unusable answer ends the assignment `failed`
  with `provider_invalid_response`.
- A model turn with neither text nor a tool call is asked again, at most three times per
  assignment (`empty_turn_retries` in usage).

Flavours:

- `handbook`: one file (or null) per flavour; it replaces `context_files` and `instructions`,
  which are now refused.
- Per-call `overrides` (`system`, `tools`, `services`, `max_turns`, `settings`) for a flavour
  with `allow_overrides: true`, within its `caps`; refused `forbidden` elsewhere, never ignored.
  Results report `overrides_used` and `system_sha256`.
- Budgets: `max_service_calls`, `write_reminder_after`; `digest_file` appends short rules to every
  model call.
- File roots may contain protected directories (`/proc`, `/sys` and `/dev` too), which are then
  denied; a root inside the checkout is refused.
- `service_call` reads `{"$file": ...}` references through the flavour's roots and saves answers
  with `save_to`, as the Crocodile does; a save that fails reaches the model as a failed tool
  result and stops the rest of that turn's calls.
- Refusals the model sees carry a hint (next step, allowed values, expected arguments); answers
  with a FILES line get a `files_check` against what was written.

Service and deploy:

- Commands no longer reach the key or the transcripts (the exec unit hides them; the Pirate
  process is not dumpable).
- The socket, transcripts and key are where the unit puts them: `$RUNTIME_DIRECTORY/pirate.sock`,
  `$STATE_DIRECTORY`, `$CREDENTIALS_DIRECTORY/PROVIDER-api-key`.
- The deploy renders the Pirates' units from the release's templates and the record
  `/etc/boring-pirates/NAME/rendered.json` (the Pirate's account and groups, and the unit bytes
  it may replace). A hand-edited unit stops the deploy at its check before any change; drop-ins
  and config.json are never touched.
- `boring-pirate check-config` runs as each Pirate in the release check, so a missing key stops a
  deploy before any restart. A service stop ends running assignments with reason "Pirate service
  stopping".

Upgrade, before the deploy (its check refuses the old shapes before any change and names one
problem at a time; nothing changes until it passes; 0.3.10's `deploy --check` lists them all):

- In each `/etc/boring-pirates/NAME/config.json`, remove `socket`, `history_dir` and `key_file`,
  and in each flavour replace `context_files` (and `instructions`) with `handbook`: the one file
  it named (a 0.3.5 install: `"handbook": "/home/ACCOUNT/handbook/INSTRUCTIONS.md"`).
- Each Pirate needs `/etc/boring-pirates/NAME/rendered.json`. A Pirate installed by 0.3.5 has none:
  write `{"release": "hand", "account": ACCOUNT, "groups": [...], "units": {...}}`, account and
  groups from the `User=` and `SupplementaryGroups=` of `boring-pirate@NAME.service`, and in
  `units` each of its four unit files in `/etc/systemd/system` (`boring-pirate@NAME.service`,
  `boring-pirate-task-NAME@.service`, `boring-pirate-task-NAME.socket`,
  `system-pirateNAME.slice`) with its current SHA-256 (`sha256sum FILE`): the deploy then replaces
  them, keeping the old files in `units-backup-*`. A unit the record does not name counts as hand
  edited and stops the deploy. A record written by 0.3.6 to 0.3.8 only gains `account` and
  `groups`.
- Back to 0.3.5: put the old `config.json` back first (0.3.5's check refuses the new shape), then
  `/opt/boring-pirates/previous/deploy`. 0.3.5 ignores `rendered.json` and keeps the units 0.3.9
  wrote.

## 0.3.5 — 2026-10-21

First public release of Pirates, local AI agents with their own Unix account that take assignments from a Pond.
