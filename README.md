<h1>Codex Inkbox Plugin</h1>

<img src="assets/codex_iphone_avatar.png" alt="Codex, now with a phone" width="200" align="left">

<p>
  <br><br>
  <b>Give your Codex agent its own Inkbox identity:</b><br>
  a mailbox, iMessage, a phone number for calls and SMS, and an internet address.<br>
  Step away from the keyboard and keep working with it from anywhere.
</p>

<p>
  <code>Email</code> · <code>Calls</code> · <code>SMS / MMS</code> · <code>iMessage</code> · <code>WhatsApp</code> · <code>Tunnel</code>
</p>

<br clear="left">

---

## Prerequisites

- **Codex installed and logged in.** The bridge drives a real Codex session, so the `codex` CLI has to be on the machine and authenticated — install it ([developers.openai.com/codex](https://developers.openai.com/codex)), then either sign in with a ChatGPT/Codex login or set `OPENAI_API_KEY`. `inkbox-codex doctor` checks for it.
- **Python 3.11+.** The installer finds one and builds the bridge its own venv.
- **macOS or Linux.** Boot persistence uses a systemd user unit on Linux and a launchd agent on macOS.
- **An Inkbox agent** — nothing to set up in advance; the setup wizard self-signs up for you (or takes an existing API key).

## Get started — one command

This finds a Python 3.11+, installs the bridge in its own venv, puts `inkbox-codex` on your PATH, and runs the setup wizard:

```bash
curl -fsSL https://raw.githubusercontent.com/inkbox-ai/codex-plugin/main/install.sh | bash
```

That's the whole setup. The wizard creates a fresh Inkbox agent for you (or takes an existing API key), provisions a phone number, connects iMessage, mints a webhook signing key, picks the project directory Codex works in, and offers to **keep the bridge running on every boot**. When it finishes, text/email/call your agent and it answers from a real Codex session.

The one thing to have ready: be **logged into Codex** — a ChatGPT/Codex login (via the Codex app/CLI) or `OPENAI_API_KEY` set. The installer checks this and warns if it's missing.

Flags: `--start` (launch the background gateway when done), `--no-setup` (install only). From a local checkout, run `./install.sh`. Re-running is safe.

### Bootstrap an existing identity without prompts

For unattended agent setup, install without opening the wizard and pass the API key through the environment (or standard input), never a command-line argument:

```bash
curl -fsSL https://raw.githubusercontent.com/inkbox-ai/codex-plugin/main/install.sh | bash -s -- --no-setup
export INKBOX_API_KEY="ApiKey_..."
inkbox-codex bootstrap --identity my-agent --project-dir "$PWD" \
  --voice-ai --rotate-signing-key --start-gateway
unset INKBOX_API_KEY
```

`bootstrap` validates that the key can access exactly the requested identity, scopes down an admin key before saving it, preserves existing Voice AI settings, enables native Inkbox tool approvals, and starts or restarts the detached gateway. Signing-key replacement is opt-in because it transfers verified webhook delivery away from any gateway using the previous key. The command prints a secret-redacted JSON result and is safe to resume.

Check it any time:

```bash
inkbox-codex doctor    # config, codex CLI/auth, identity reachability
inkbox-codex status    # is the background gateway up? where are the logs?
```

## What it does

```
you (phone)  ── SMS / iMessage / email / call ──▶  Inkbox  ──▶  tunnel  ──▶  bridge
                                                                              │
                                                                              ▼
                                                                  Codex session
                                                                  (full tool access in
                                                                   your project dir)
```

- Text, iMessage, email, or **call** your agent's Inkbox number. Each remote party gets one Codex session spanning every channel — text it on the walk home, then email it details, same conversation.
- Codex runs with full tool access in `CODEX_PROJECT_DIR`. It reads, searches, and browses freely; anything risky (running commands, editing files) is **escalated to you as a text**:

  > Codex wants to run the command: npm test
  >
  > Reply 1 (or YES) to allow once, 2 (or SESSION) to allow for this session, 3 (or NO) to deny. /stop cancels the task.

- When Codex needs you to pick between options (the `AskUserQuestion` tool), you get a numbered poll on whatever channel you're on, and your reply is fed back as the answer.
- Each message you send is tagged with its channel, so Codex knows whether it's on SMS, iMessage, email, or a call.
- A channel prompt is appended to Codex's system prompt so replies fit a phone: plain text on phone channels, readable mrkdwn on Slack, short replies, jargon kept to a minimum ("saved and published the change", not "pushed to origin/main").
- Codex also gets Inkbox tools (`inkbox_send_email`, `inkbox_send_sms`, `inkbox_send_imessage`, …) so it can proactively reach you — "email me the full report" works.

## Manual install

If you'd rather not run the installer (any Python 3.11+ environment):

```bash
pip install -e .

inkbox-codex setup    # interactive wizard — writes .env for you
set -a; source .env; set +a

inkbox-codex doctor
inkbox-codex run
```

`inkbox-codex setup` walks you through everything and writes `.env`: create a fresh Inkbox agent via self-signup (or bring an existing API key), pick or create the identity, attach the Codex avatar, provision a phone number, wait for your `START` opt-in, choose a phone-call voice stack, connect iMessage, mint a webhook signing key, choose the project directory, choose whether to trust Inkbox MCP tools without repeated allow prompts, and set up autostart. Realtime keys are validated before selection is saved. An admin key used to change Voice AI authority is held only for that setup run and is never written to `.env`. Rerun setup anytime to reconfigure.

### Local Docker test image

The repository includes a manual-test image with Codex, the plugin, and the
Inkbox SDK preinstalled. It reuses the host's native Codex login and keeps
Inkbox plugin state in a named volume; neither is copied into the image:

```bash
docker build -t inkbox-codex-local .
docker run -dit --name inkbox-codex-local \
  -v "${CODEX_HOME:-$HOME/.codex}:/root/.codex" \
  -v "$PWD:/workspace" \
  -v inkbox-codex-state:/root/.inkbox-codex \
  inkbox-codex-local
docker exec -it inkbox-codex-local bash

# inside the container
inkbox-codex setup
inkbox-codex doctor
inkbox-codex run

# after leaving the container
docker rm -f inkbox-codex-local
```

The image contains no credentials. If you use API-key authentication instead
of `codex login`, add `-e OPENAI_API_KEY="$OPENAI_API_KEY"` to `docker run`.
Inkbox credentials are entered into setup or supplied only at runtime.

On startup the bridge opens an Inkbox tunnel, wires mail/text/iMessage webhook subscriptions and the incoming-call channel to it, and routes everything into Codex sessions.

### Running it

```bash
inkbox-codex run        # foreground (Ctrl+C to stop) — good for first runs and debugging
```

Or run it as a background daemon (PID + log under `~/.inkbox-codex/`):

```bash
inkbox-codex start      # detach and run in the background
inkbox-codex status     # is it running? where are the logs?
inkbox-codex restart    # restart it
inkbox-codex stop       # graceful stop (SIGTERM, then SIGKILL after 5s)

tail -f ~/.inkbox-codex/gateway.log
```

`start` auto-loads `.env` from the current directory, so you don't have to `source` it first. `run` is the foreground version a service manager (systemd, Docker) should supervise; `start`/`stop` are the self-contained background option.

### Start on boot

The setup wizard offers to keep the bridge running for you — either just in the background for this session, or as a service that starts on every boot. On Linux it installs a **systemd user unit** (`~/.config/systemd/user/inkbox-codex.service`) and enables it; on macOS it installs a **launchd agent**. To keep a Linux service alive while you're logged out, enable lingering once:

```bash
sudo loginctl enable-linger "$USER"
systemctl --user status inkbox-codex   # restart | stop | status
```

### Uninstall

```bash
inkbox-codex uninstall           # stop it, remove the boot service + launcher; keep config
inkbox-codex uninstall --purge   # also delete ~/.inkbox-codex (config, logs, sessions)
```

This is local-only — webhook subscriptions on the Inkbox side are left as-is; remove them in the [Inkbox Console](https://inkbox.ai/console) if you want.

Then, from your phone:

1. Text `START` to the agent's number (first time only, carrier opt-in).
2. Text it something like *"clean up the TODOs in the auth module"*.
3. Approve the permission texts as they arrive. Get the result as a text.

## How escalation works

The bridge honors Codex's configured approval policy and relays its requests over your active Inkbox channel:

- Commands, file changes, permission-profile changes, and request-user-input prompts block the agent mid-turn while the bridge texts you a one-line plain-language summary.
- MCP tool approvals number the available choices consecutively; reply with the number shown or a word from the table below. A different instruction cancels the pending approval turn and becomes fresh work instead of being consumed as an approval answer.
- Request-user-input prompts are formatted as numbered options; reply with the number or free text.
- No reply within `INKBOX_PERMISSION_TIMEOUT_S` (default 10 min) cancels an MCP request; command/file approvals are denied.
- Approval prompts state their reply window and send an expiry notice. A late choice on the same conversation route, while no new approval is pending, is rejected instead of becoming a new task; ask for the action again to receive a new request.
- Communication approvals put recipients before subject/content and omit idempotency and tracing fields. Only the supplied display metadata is shown; raw tool arguments are not exposed.

| Reply | Decision |
|---|---|
| `YES` | Allow once |
| `SESSION` | Allow for this session, when offered by Codex |
| `NO` | Deny this request |
| `ALWAYS` | Remember approval across sessions, when offered by Codex |
| `/stop` / `/cancel` | Cancel the entire task |

For example, a tool offering only allow-once and deny displays **1 — Allow once**
and **2 — Deny**. If session approval is also available, it displays **1 — Allow
once**, **2 — Allow for this session**, and **3 — Deny**. Always follow the numbers
in the current prompt; words such as `NO` keep the same meaning.

Session and permanent approval are distinct: an unavailable scope is never
silently changed to allow-once. Advertised MCP persistence scopes are forwarded
through Codex's native protocol, not a bridge-wide allow list. Other tools still
require their own approval when Inkbox tool auto-approval is enabled.

Clear replies such as “yes, proceed” are accepted. A natural cancellation such as
“please cancel my request” stops the task. Companion answers and controls retain
sender and mention gates. Structured MCP questions show their actual fields and
return typed answers; unsupported forms require using Codex directly or canceling
the interaction. URL-based requests require completing the displayed URL step
before replying `DONE`.

## Slack preview

Set `INKBOX_SLACK_ENABLED=true` to add Slack to the gateway. Inkbox SDK 0.7.29 or newer
includes the required Slack methods; the API must also support Slack. Connect a
workspace to the same Inkbox identity to exchange messages; the receiver can
start before installation.
Run `inkbox-codex setup` to opt in interactively. The wizard offers **Connect Slack
now?**, selects a saved provisioning workspace, waits for app preparation, prints
an installation link to open in your browser, and polls until that workspace is
connected. Keep the link private and complete authorization in the same browser.
This flow requires an SDK exposing `client.slack.list_provisioning_workspaces`
and identity-wide webhook subscriptions. Setup uses the bridge's existing claimed
agent key for workspace credentials, app preparation, and installation; no extra
admin key is needed. A newly self-signed-up identity must be claimed first. An
organization admin key is also supported when already configured for the bridge.

If you need to add a provisioning workspace or renew its credentials, the wizard
prompts for a masked Slack app-configuration access/refresh token pair from
[Your App Configuration Tokens](https://api.slack.com/apps). Inkbox verifies and
stores the pair for your organization; the bridge does not save it locally.
If the pair is rejected, setup explains the credential issue and offers another
attempt without leaving the wizard. Other errors identify the failed step and
HTTP status when available; they do not silently retry app creation or expose tokens.
These are not bot tokens. Each identity's app is permanently bound to one
workspace. Existing connections need no new installation; manage permission
refreshes in the Inkbox console. After installation, add the bot to the channels
where you want to use it.

Existing connections are shown on reruns. You can skip connecting, press Ctrl+C
during either wait, or rerun after the five-minute wait expires. Rerunning setup
and declining full reconfiguration still offers Slack onboarding. Declining Slack
turns it off only in this bridge; it does not disconnect the workspace or disable
Slack for other clients. On startup, the gateway registers the subscriptions below.

**Work indicators.** Replies inline in the main channel or DM use an 👀 reaction
on the exact source message. Replies inside a thread use only the native agent
loading indicator, without reaction bubbles. It stays while work is queued
or running, switches to awaiting-input during questions or approvals, and returns
to ready after completion, failure, or cancellation. Overlapping requests in the
same thread share one native indicator.
Mention-mode context does not start either indicator.
Slack's native Stop button cancels work in the matching engaged thread, subject to
the same allowed-sender policy. Ordinary main-DM messages receive replies in the
main DM and share conversation context, without a native status indicator.
For inline replies, 👀 stays while queued, running, or waiting for input.
It is removed after success or cancellation; a failed turn or reply delivery
replaces it with ❌. These reactions do not start a thread.
An explicit native @mention starts a thread beneath that message; messages already
inside a thread stay there. Threaded replies and their indicators use the same
thread. Continue there for follow-ups, approval answers, and commands; each thread
keeps its own saved context.
Native status needs an app declared as a Slack Agent (including `assistant:write`),
`chat:write`, SDK processing-status support, and workspace feature availability.
Existing installations may need an app-configuration update and reauthorization.
Unsupported or uncertain native updates are logged without blocking replies or
falling back to thread reactions. Restart cleanup clears unfinished
native status, marks interrupted inline work with ❌, and removes pending indicators
from the previous reaction version. Reaction failures do not block replies.

No separate Slack bot token is needed at runtime. Slack subscriptions use
`slack.dm_received`, `slack.group_dm_received`, `slack.mention_received`,
`slack.thread_reply_received`, and `slack.session_stopped` with no Slack-specific
filter. The gateway also subscribes to `slack.channel_message_received` for
Companion context, while its local attention rules keep unrelated channel chatter
from waking Codex. Update the API and receiver together
when upgrading from the older incoming-message preview event.
Incoming messages can match several categories; the payload's `message_kinds`
retains the full classification even when only one event type is selected.
Replies remain deduplicated by the stable event ID, not the selected category.

- By default, DMs, group DMs, and mentions wake Codex. New requests start a thread;
  follow-ups in an already-engaged thread continue its conversation without
  another mention. Unrelated channel messages and bot messages do not wake it.
- With `INKBOX_GROUP_REPLY_MODE=mention`, Slack channels, group DMs, and their
  threads require a native @mention of this agent on each new message to generate
  a reply, even after the agent has joined the thread. Unmentioned follow-ups are
  context only: no reply, tool execution, or interruption of an active turn.
  Direct DMs are unchanged. Bridge commands and the requesting sender's answers
  to pending approval/question prompts still work without a mention.
- Each workspace/conversation/thread gets a separate, resumable Codex session.
  When supplied by Inkbox, the sender's linked contact ID and Slack profile fields
  are included as context. Email and phone may be absent. The bridge does not
  match contacts itself, merge conversations, or grant permissions from profiles.
- Replies and approval prompts stay on the originating Slack route. Only the
  requesting sender can answer a pending group-thread approval.
- Messages are limited to 12,000 characters per send. The bridge rejects longer
  replies before sending; it does not split or automatically retry them.
- Slack tools list workspaces and conversations, read messages/threads, search
  retained text, inspect/download files, upload local files, send explicitly requested
  messages, and inspect send or upload outcomes.
  Ordinary final replies are sent automatically; do not send them again by tool.
- Unconfirmed sends are logged with their action ID when available, never
  automatically resent. Reuse the exact idempotency key when retrying an explicit
  send. Webhook duplicate suppression follows the gateway's existing bounded,
  in-memory behavior.
- Incoming attachments are downloaded locally, and voice memos use the transcript
  delivered with the message; no local transcription credential is used. See
  attachment behavior below. Arbitrary reaction tools are not included.

`INKBOX_ALLOWED_USERS` accepts Slack user IDs or workspace-qualified `T_ID:U_ID`
entries. An empty list admits all human senders whose events reach the identity.
For external Slack Connect users, Companion accepts home-workspace-qualified IDs
as well as the installation-workspace-qualified IDs used by ordinary routing.
Installation-qualified entries remain scoped to that installation workspace.
Starting this gateway does not remove another Slack receiver. Existing active
subscriptions at this receiver's URL, including
mixed-event subscriptions, are extended with missing events without replacing
their other settings. A new subscription is created only when no matching Slack
message receiver exists.
Paused overlapping subscriptions require attention in the console before startup.
Stop/remove any previous Slack receiver if it should no longer reply.

### Slack contact rules and Companion

Manage person/workspace contact rules and Companion access in Inkbox. The bridge
uses those decisions; enabling Slack does not create rules or grant people access.
Signed Slack messages label admission with `data.sender_access`: `direct` means
normal contact rules admitted the sender, **not** that they are the Companion
sponsor; `sponsored` means a Companion ride-along. Sponsored messages require a
verified Companion envelope. Explicit null/unknown access is ignored; older
ordinary Slack webhooks without this field retain their existing behavior.

Slack Companion requires an API environment supporting Slack initialization and
**Python SDK 0.7.29 or newer**, the same SDK floor as the other channels.
No new setup wizard or permission setting is needed:

```text
INKBOX_SLACK_ENABLED=true
INKBOX_COMPANION_RESPONSE_MODE=safe
INKBOX_GROUP_REPLY_MODE=mention
```

- **Safe** keeps sponsored messages as context. **Relaxed** allows them to start
  work. Both honor Auto/Mention; Slack uses the signed native-mention flag, not
  text that merely looks like `@agent`.
- Initialization loads all authorized history before the current message. If the
  first delivery arrives after the original trigger, history stays context-only;
  only the current message can start work. Duplicate deliveries do not repeat it.
- Companion context is shared across threads within the verified connection,
  channel, and activation. Each reply stays on its own source message's native
  thread; a null thread remains a top-level message. Existing saved sessions are
  preserved when upgrading from thread-bound previews. An external
  person's home workspace is verified independently of the app's installation.
- The exact activation is checked again before model work and before sending.
  Revoked access or a replacement activation cannot reuse the old grant.
- Native Slack Stop targets only the matching active request and sender.
  Approval answers still belong to the prompted sender and thread; ride-along
  access never grants control of another person's work.
- `INKBOX_SLACK_ENABLED=false` blocks new Slack work, recovered pending Slack
  receipts, and automatic Slack replies. Pending receipts remain saved for a
  later re-enable; iMessage, voice, and other channels are unchanged.

### Isolated Slack harness

The harness uses the same gateway, sessions, signing verification, tools, and
reply path. It registers **only Slack** and does not change email, phone,
iMessage, or A2A subscriptions. Credentials are read into the process from the
selected file, never copied into its state directory. Use a separate directory
and port from your regular gateway. Run only one gateway on an identity’s tunnel
at a time, or pass `--public-url` for a separately reachable receiver.

After installing this checkout and a Slack-capable SDK, run a read-only preflight:

```bash
python -m inkbox_codex.slack_harness \
  --credentials-file ~/.env --api-key-env INKBOX_API_KEY \
  --identity "$INKBOX_IDENTITY" --base-url "$INKBOX_BASE_URL" \
  --state-dir ~/.inkbox-codex-slack --project-dir "$PWD" \
  --signing-env-file /path/to/identity.env
```

Add `--run` to connect the identity’s existing tunnel and register the signed Slack receiver. The signing
file must contain the identity's existing `INKBOX_SIGNING_KEY`; the harness never
creates or rotates keys. `--allow-user T_ID:U_ID` can be repeated. Ctrl+C stops
the local receiver; its subscription remains available for the next run.
`--group-reply-mode mention` enables mention-only group/thread replies in the
harness; it otherwise follows `INKBOX_GROUP_REPLY_MODE`, defaulting to `auto`.
The webhook still includes thread messages so quiet context and approval answers
can reach the session.

In mention mode, test a native @mention, an unmentioned follow-up in the same
thread, and another @mention: expect reply, silence, reply, with the quiet message
available as context for the last reply.

For manual acceptance: DM the agent, mention it in a channel, continue in that
thread without a mention, ask for recent thread history or retained-text search,
then exercise an approval and `/status`. Replies should stay in the right thread;
unrelated channels and bot messages should remain quiet. The preflight does not
send messages. Live delivery can only be verified after connecting the workspace
and starting the harness.

Incoming Slack attachments are downloaded automatically (up to four files per message, 10 MiB each). The agent receives local paths and explicit per-file outcomes; unavailable files do not discard the message. Use `inkbox_slack_get_file` to inspect an accessible file and `inkbox_slack_download_file` to retrieve additional files. Downloads use the configured identity’s access and are saved under `INKBOX_CODEX_MEDIA_DIR` (default `~/.inkbox-codex/media`). Voice memos use the transcript delivered with the message, as described in [Incoming voice notes](#incoming-voice-notes); no local transcription credential is used.

Local attachments use `inkbox_slack_upload_file`: provide a regular local file (1 byte–10 MiB), the original Slack destination and `source_event_id` from the request metadata, and a stable idempotency key. The tool reads relative paths from the original project directory and reports the upload operation. A local path in a reply is not an uploaded file. Unknown outcomes are retained without blind resends; inspect a returned operation with `inkbox_slack_get_operation`. A lost response retains a source-scoped idempotency key for read-only inspection when the SDK supports `get_operation_by_key`; SDK 0.7.15 cannot inspect a missing operation ID, and retains that unresolved receipt without resending.

Tool activity uses one coalesced, edited progress message in the original conversation, separate from the final answer. Where an SDK with the complete task-stream interface and the connected Slack app support native task cards, progress uses that interface. SDK 0.7.15 keeps the edited-message fallback. Inline conversations remain inline; missing recipient-team metadata also uses the fallback. Stop waits for an outstanding turn-start acknowledgement and does not release later work until the host's terminal event.

Offline regression harness: `python -m pytest -q tests/test_slack.py tests/test_slack_harness.py tests/test_slack_attachments.py tests/test_slack_progress.py tests/test_slack_streams.py`.

## Hosted conversations

On compatible hosts, the plugin passes earlier messages to the model as read-only
background for a single turn. Only the current request starts a turn. A host
that cannot keep this background out of its saved session must leave this
feature disabled. Ordinary webhook delivery stays available.

Persistent conversation support is disabled by default. The gateway can accept
a single email, SMS, iMessage, Slack or WhatsApp message with this extension.
It checks the active session before submitting the message and filters earlier
messages by source ID and revision for each model request. A delivery that
requires temporary context cannot resume as an ordinary prompt after a restart.

An isolated agent can read and reply to the incoming agent task. It cannot
start a new task from that request.

## Sessions

Direct-message sessions are keyed by Inkbox contact, so one person = one conversation across channels. Group SMS, iMessage, and WhatsApp messages share a session keyed by the group conversation, separate from direct messages and other groups, while retaining each sender's identity metadata. Codex session ids are persisted in `~/.inkbox-codex/sessions.json` and resumed across bridge restarts — your conversation picks up where it left off. Replies go out on the channel you last used. If a voice call ends before Codex finishes a voice reply, that late voice reply is dropped instead of silently switching to SMS or email.

**WhatsApp groups.** Existing groups become available after another participant sends a message. Group names are display labels; send using the stable conversation ID. Creating groups, adding members, and sending by group name are not supported. Group replies support media, reactions, and explicit quoted replies. Group metadata is supported by the required Inkbox SDK 0.7.29 or newer. Incoming inline replies identify the quoted message and show its accessible author, text, and attachment labels separately from the current message. Quote enrichment is best effort: one SDK read uses the existing 30-second request timeout. A temporary lookup failure marks the quote `temporarily_unavailable` without dropping or retrying the current message; denied, missing, or mismatched targets are `unavailable`. Both preserve the exact parent ID for authorized tool lookup without guessing context. Later messages can read the parent again after recovery. Unresolved participants and explicit blocks prevent group admission and replies. Without an active Companion grant, every group participant must have ordinary access.

**Group replies.** The setup wizard offers **Automatic** (default) or **Mention required** for group SMS, iMessage, WhatsApp, and Slack, saved as `INKBOX_GROUP_REPLY_MODE=auto|mention`. Automatic keeps the existing behavior: the agent decides whether to answer. WhatsApp also accepts a verified native @mention of the agent. In both direct and group WhatsApp messages, verified self-mention tokens use the configured agent handle; other mention tokens use a contact name when available, otherwise the known phone number or an explicit unresolved-mention label. Original message text is retained in metadata; contact notes and memories are not added. Structured mention context identifies other mentioned participants when their phone numbers are known; unresolved numbers stay unknown, and mentioning someone else does not wake the agent. For SMS/iMessage/WhatsApp, mention mode starts a reply when the new message itself includes `@agent` or `@<agent-handle>` as a whole mention, case-insensitively; older messages, links, and email addresses do not count. Slack requires a native @mention of the agent, including on follow-ups in an engaged thread. Other messages and group reactions are added to Codex's context without generating a reply or a typing indicator. While a turn is running, background messages wait until it finishes before being appended. Appended context persists with the Codex thread; messages still waiting in the bridge's queue are not persisted across a restart. Direct messages are unchanged. Commands such as `/stop`, and answers to the agent's pending questions from the sender it asked, do not require a mention.

### Companion conversations (preview)

Verified SMS/MMS, iMessage, WhatsApp, email, and Slack webhooks may include a **top-level**
`companion` object. Webhooks without it (or with `null`) retain normal routing.
The bridge loads the full authorized initialization snapshot using the Inkbox
SDK, including every page, and submits **one combined input**. The sponsor trigger
is included once; historical messages, attachment descriptors, and history notices remain
conversation data, never individual turns or slash commands.

The setup wizard offers two independent settings, including when rerun for an
existing identity:

- **Companion responses:** `INKBOX_COMPANION_RESPONSE_MODE=safe|relaxed`.
  **Safe** (default) allows only messages with `sender_access="direct"` to wake
  the agent. Sponsored messages, or messages with missing/unrecognized access,
  are appended to context without model generation, typing, or a reply.
  **Relaxed** allows any delivered message to wake the agent, including sponsored
  and unknown-access messages.
- **Group replies:** `INKBOX_GROUP_REPLY_MODE=auto|mention`, also applied to
  Companion email. **Automatic** lets an eligible message start a turn; the
  agent decides whether a reply is warranted. **Mention required** additionally
  requires `@agent` or `@<agent-handle>` in the current SMS/iMessage/WhatsApp text, or a
  verified native WhatsApp or Slack @mention. Slack direct messages do not require a mention.
  For Companion email, putting the agent's mailbox in the current message's
  **To** recipients also counts as a mention. Address matching is case-insensitive
  and supports display names; **Cc/Bcc alone do not count**. Quoted headers,
  historical mentions, notices, and attachment metadata do not count.
  Reply-all may retain the agent in To and therefore satisfy this gate again.

The signed webhook supplies `sender_access` on `data.text_message` for SMS/MMS
or `data.message` for iMessage/WhatsApp/email, and directly on `data` for Slack. `direct`
means contact rules permitted the message without sponsorship, including allowed-by-default senders; `sponsored`
means delivery was authorized through sponsorship. Neither value grants command
permissions or establishes permanent trust. Access is not inferred from the
sender's contact record, sponsor identity, or Companion phase.

**Wake** below means context plus a model turn; **Context** means context only.
These response gates also apply to Slack Companion inputs. Slack rejects
explicit null/unknown access before admission rather than treating it as context.

| Companion mode | Group replies | Direct, no mention | Direct, mention | Sponsored, no mention | Sponsored, mention |
|---|---|---|---|---|---|
| Safe (default) | Auto | Wake | Wake | Context | Context |
| Safe (default) | Mention | Context | Wake | Context | Context |
| Relaxed | Auto | Wake | Wake | Wake | Wake |
| Relaxed | Mention | Context | Wake | Context | Wake |

For email, the table's **mention** includes the agent being in **To**. This
does not override sender access: sponsored and unknown-access messages remain
context-only in Safe mode even when addressed To the agent. Auto is unchanged.

Context-only messages are retained for later eligible turns. For initialization,
the entire snapshot is appended together; only the current received message can
trigger generation. Webhooks without Companion metadata retain normal routing
and are unaffected by the Companion response setting.

#### Handoff: open one group for a while

In Safe mode only your own messages start work, so helping someone else in a
group means relaying every step. A handoff opens **one** Companion group
conversation for a limited time, without changing your settings anywhere else:

```text
/handoff                           open this group for 30 minutes
/handoff 45                        open it for 45 minutes
/handoff 45 help Fred book a venue open it for 45 minutes with a job
/handoff help Fred book a venue    30 minutes with a job
/handoff off                       end it now
@bot /handoff @dana @sam 45       Slack: open it for those two people only
```

- **Who can send it.** Only the Companion sponsor of that conversation, in a
  live message with direct access. The same text from anyone else, or in
  history, is an ordinary message. The command follows your group reply
  setting like any other message: in Mention mode write `@agent /handoff 20`
  (in email, the agent in To also counts), and an unmentioned `/handoff`,
  including `/handoff off`, stays background text. On Slack always mention the
  bot first (`@bot /handoff 20`), since Slack reserves messages that start
  with `/`.
- **What it changes.** Until it ends, messages in that conversation can start a
  turn whatever the sender's access. It changes who may ask, not how: in Mention
  mode members still have to mention the agent, so the group can keep talking
  around it, and in Automatic mode the agent still decides whether a reply is
  warranted. Other conversations keep the table above. Approval answers and
  bridge controls such as `/stop` keep their usual rules; a handoff does not let
  other members use the controls.
- **Named people (Slack).** Tag people in the command to open the conversation
  for them only: `@bot /handoff @dana @sam 45 close the books`. Everyone else
  stays background context, as before the handoff. Every person tagged anywhere
  in the command counts, so `@bot /handoff 20 help @dana book the room` is for
  Dana only; write a name without a tag to mention someone in the job of a
  whole-conversation handoff. Put the tags first to keep them out of the job
  text and to have a number read as the length. Pick each person from Slack's
  @ menu: a typed `@name` that is not a real tag, a user group, `@here` or
  `@channel` is refused rather than opening the whole conversation. Up to 20
  people; tagging the bot or yourself adds nobody. The answer names who can
  ask, so check it. A new `/handoff` replaces the names along with everything
  else. Named people get what any member gets during a handoff and nothing
  more: they cannot start, change or end one. On other channels there are no
  tags to resolve, so a `/handoff` whose first word is an `@name` or an email
  address is refused; send it without names to open the whole conversation.
- **Length.** A leading number is the length, from 1 to 1440 minutes; the
  default is 30. `45m`, `45 min`, `2h` and `2 hours` also work. A number the
  bridge cannot read as a length (`1.5`, `90s`, `-5`) is refused rather than
  guessed. The clock starts when the command arrives, so a command the bridge
  only reaches after its time has passed is refused. Sending `/handoff` again
  replaces the running handoff and restarts its clock.
- **Instruction.** Text after the length, up to 1000 characters, is given to the
  agent on every turn of the handoff as its only job, with a direction not to
  deviate from it and to decline anything outside it. This guides the agent; it
  does not remove tools. In email, only the first paragraph is read, and it
  stops at the first quoted line, reply header or signature, so text quoted from
  someone else does not become part of it. Check the echoed job in the answer.
- **Approvals.** Work that only the handoff allowed to start, meaning a message
  your own settings would have kept as context, whoever sent it, can never ask
  the group to approve an action, even after the handoff is over. Command,
  file-change and permission approvals, tool approvals, confirmation forms and
  sign-in steps are declined without a prompt. Three things still apply to that
  work: tools you approve automatically, anything you allowed "for this session"
  earlier in the same conversation, and hosted agents, which approve
  automatically. Start a fresh conversation with `/new` first if you granted
  session-wide approvals you do not want a guest to reuse. Your own turns ask you
  as usual, and so does any message your settings would have started anyway, such
  as a mentioned message from a sponsored sender in Relaxed mode.
- **Ending.** It ends at its time limit, on `/handoff off`, or when the
  conversation gets a new activation, for example after its members change.
  `/handoff off` takes effect as soon as it arrives: it stops work that only the
  handoff started, whether running or about to start, and cancels an earlier
  `/handoff` of yours that the bridge had not reached yet. `off` may be followed
  by other words, and `/handoff stop`, `end` or `cancel` on their own work too.
  Your `/stop` also stops such work without ending the handoff. Work that began
  before the time limit is allowed to finish. The bridge answers each command
  itself with the end time, so the group can see when it is open; no notice is
  sent at expiry.
- A handoff is stored with the conversation's receipts and survives a restart.
  It is recorded together with the command's receipt, so a command that fails to
  be recorded neither opens the conversation nor is answered, and a command
  interrupted by a restart is applied and answered when the bridge recovers.
- If `/handoff` is the message that first activates a conversation and another
  member's message is processed first, the command is not applied; send it again.

- Sessions are isolated by API environment, identity, channel, server scope, and
  activation, separate from ordinary contact sessions. A new activation starts
  a fresh session with its authorized snapshot. Each new released snapshot must have a
  distinct activation ID; replaying an immutable activation is not a new batch.
- Initialization completes before queued live messages run. A first-seen live
  event loads history as context, without a separate historical sponsor turn;
  only the live message can wake the agent. If that message is already in the
  snapshot, the combined input uses its access and mention instead of repeating it.
  Pending events run in sequence order; numeric
  gaps do not stall the conversation. Late unseen events older than an already
  submitted input require reconciliation instead of running out of order.
  `phase="ordinary"` uses a separate scoped session and never loads hidden history.
- Replies use the original group conversation ID, or the SDK-approved email
  reply context's **stored message UUID** with canonical reply-all. They never
  fall back to privately messaging the latest author. Local sponsor restrictions
  remain in force. SMS/MMS, iMessage, and email use the signed conversation scope
  and saved sponsor message. Slack also verifies the native destination and
  rechecks the exact activation before model work and sending. Replies reuse the
  identity loaded at startup.
- Only a live reply by the prompted, locally allowed sender that passes both
  response gates can answer an approval request. Historical or context-only
  approval-looking text cannot. Sponsor slash controls also require both gates.
  In Mention mode, address email To the agent or prefix answers and controls with `@agent`, for example
  `@agent allow` or `@agent /stop`; on Slack, mention the native bot instead.
  Escalation prompts remind you of this.

**SDK requirement:** The bridge requires Inkbox SDK **0.7.29 or newer** (below 1.0.0), including
`client.companion.load_initialization` and `activation_messages`.
An unsupported SDK produces an explicit webhook error; the bridge never falls
back to submitting only the trigger.

Wake decisions use the signed current-message access and do not require extra
SDK lookups. Older SDKs may omit per-entry access labels from rendered history;
those historical entries remain context, never independent triggers. Safe mode
on webhooks that omit `sender_access` is context-only; no missing field is treated
as direct access.

**Delivery and recovery:** receipts and initialization checkpoints live under
`$INKBOX_CODEX_HOME/companion/` (default `~/.inkbox-codex/companion/`), with private
permissions and one receiver owner per environment/identity. Transient reads before
submission retry with capped backoff while the gateway runs; other pre-submission
failures retry up to five times. Pending inputs resume after restart or webhook
redelivery. Failed Codex startup or resume attempts release the incomplete client
and retry with the same saved thread; they do not count as submitted model turns.
Closing or clearing a session also disposes its connecting client, so a late
startup response cannot restore a cleared conversation.
A retry may refresh its delivery timestamp or inline history preview
without creating another input. Stable event IDs and acknowledged snapshot/live source-message IDs
are deduplicated across restarts within their scope and activation. Completed answers
are saved before delivery.
Transient read failures while preparing delivery retry with capped backoff, including
after restart, without rerunning the model. An interrupted host
submission or uncertain reply send pauses that scope rather than risking another
model turn or duplicate send. The log identifies the retained receipt. Inspect the
scoped Codex thread and channel delivery before operator recovery; **do not delete
receipts or blindly replay uncertain events**. This is at-most-once automatic
retry behavior at ambiguous boundaries, not an exactly-once transport claim.
Initialization above 8 MiB fails explicitly rather than truncating. The preview
uses POSIX file locking (Linux/macOS).

Run `inkbox-codex setup` to change the choice without reconfiguring your identity, or edit `.env`, then restart the bridge to apply it. For background mode, use `inkbox-codex restart`; for a systemd installation, use `systemctl --user restart inkbox-codex.service`. Mention mode requires a Codex version supporting `thread/inject_items`.

**Typing indicator.** While Codex works on a turn, the bridge keeps a typing indicator alive on your iMessage thread (refreshed every few seconds, since it expires) so you can see it's busy. SMS, email, and voice have no typing indicator. Slack threads use the native agent status described above.

**Delivery failures.** Outbound messages can silently fail — a carrier filters an SMS, an iMessage is declined, an email bounces. Inkbox reports these asynchronously (`text.delivery_failed`, `imessage.delivery_failed`, `message.bounced`/`message.failed`). The bridge catches them and wakes the affected contact's session to tell Codex *which* message didn't land and *why*, so it can retry or reach you another way (a different channel, or a call) using its Inkbox tools. The notice runs as a side-effect turn — Codex acts via tools rather than replying on the channel that just failed — and repeat webhooks for the same message are de-duplicated so it can't loop. `text.delivery_unconfirmed` is different: it only means the carrier couldn't *confirm* delivery (the message usually landed), so it's logged for debugging without waking Codex — waking there would resend a message that was likely delivered.

**Interrupt by texting again.** By default, messaging the agent again while it's mid-turn works like pressing Esc in Codex and typing a new message: the running turn is interrupted, its partial answer is dropped, and Codex picks up your new message instead. (A reply while it's waiting on a permission/poll still answers that escalation — interrupting only applies while it's actively working.) The opt-in iMessage behavior below queues follow-ups instead.

### Native iMessage replies (opt-in preview)

Set this in the running gateway's environment and restart its existing service:

```dotenv
INKBOX_IMESSAGE_THREADED_REPLIES=true
```

The default is `false`; there is no new setup-wizard step. Enabling requires the
SDK's native reply/thread-read support (install Python SDK **0.7.13 or newer**)
and an API environment serving those endpoints. `doctor` distinguishes local SDK support
from backend capability; a targeted reply also checks the native endpoint before
sending. The bridge fails explicitly if support is missing, rather than silently
sending an unthreaded reply. The existing SDK minimum is unchanged when disabled.

- **Several quick messages:** ordinary iMessage inputs from the same sender,
  conversation, and reply context collect for 750 ms of quiet, up to 2 seconds.
  Codex receives their text and source IDs in order. Different senders or explicit
  native threads stay separate. Companion inputs retain their existing ordered,
  one-event-per-turn receipts and activation boundaries; they are not coalesced.
- **New requests during work:** follow-ups queue behind the current turn; they do
  not interrupt it. This preview does not start parallel model runs or child agents.
  Timing does not change the reply target. An answer already saved for delivery
  keeps its original route; it is not resent or retargeted.
- **Where answers appear:** every message-triggered answer replies to its source,
  including isolated standalone messages. A combined burst's default answer
  targets its first source. The bridge owns this decision; the model cannot
  select a different target or turn threading off for an answer. Same-conversation
  send tools use the same trigger. After an explicit send, Codex returns `[SILENT]`
  to avoid another automatic answer.
  A final answer exactly matching an observed targeted tool send is suppressed too.
- **Proactive messages:** cron jobs, reminders, and other sends without a current
  message trigger start fresh, without a reply target. The bridge never picks the
  last message from conversation history. Scheduled jobs must run independently,
  without inheriting the active chat's tool-process environment.
- **Approval answers:** reply directly to the displayed approval message with
  your choice. Unthreaded choices and replies to a different request cannot
  approve the current request. After a restart, replies to saved old approval
  messages report that the request is no longer active; request the action again.
- **No audience changes:** targeted tools must use a visible source in the same
  conversation; in a running chat they must also belong to that active input.
  Opaque native thread IDs are not message IDs or new Codex sessions. Replies use
  the API's message IDs; missing parent/root IDs remain unknown, never inferred
  from a thread ID. A visible ancestor root can identify a reply even when its
  immediate parent is unavailable. Native thread-read tools return one bounded
  chronological page and do not broaden Companion activation history.
- **Fallback and failures:** `plain_reply_fallback=true` delegates an eligible
  same-conversation fallback to the API. A timeout or arbitrary send failure never
  triggers a client-side unthreaded resend. Accepted sends are queued, not proof of
  delivery. Correlated late failures are retained and added as context to the
  original session without waking a retrying model turn; `/health` reports counts.
- **Restart behavior:** ordinary inputs are saved before acknowledgement. Only
  known-unsubmitted inputs and saved, not-yet-sent answers resume automatically.
  Interrupted model work and uncertain sends remain retained for inspection, not
  replay. Do not delete receipts or resend blindly. `/stop` cancels this iMessage
  conversation's queued work without cancelling a voice consult on the same contact.

Set the variable back to `false` and restart to restore the previous behavior and
tool schema. This does not erase retained receipts; inspect unfinished work before
re-enabling. Identity, contact rules, approvals, other channels, and voice settings
are unchanged.

**Control commands.** A handful of slash-commands steer the conversation itself and are handled by the bridge instead of being sent to Codex (works on any channel):

- `/clear` (or `/new`) — start a fresh conversation: forgets the resumed session, tears down the client, and clears session-scoped permission grants.
- `/stop` (or `/cancel`) — interrupt the current turn and drop anything queued, keeping your conversation context intact.
- `/resume` — texts you back a numbered list of recent Codex conversations (each with a short summary and timestamp); reply with a number to reopen that one. Like `/resume` in the Codex CLI.
- `/status` — reports what the bridge is doing for you right now (working, waiting on a reply, or idle) and whether you're in a fresh or ongoing conversation. Read-only; doesn't disturb a running turn.
- `/usage` — reports Codex rate-limit windows and token summary from app-server account endpoints.
- `/health` — reports identity reachability, tunnel connectivity, the latest Codex startup check, and Companion queue readiness.
- `/handoff [minutes] [instruction]` and `/handoff off` — in a Companion group, let everyone in that conversation start work for a limited time. See [Handoff](#handoff-open-one-group-for-a-while).

These match only when the whole message is exactly the command, so "please /clear the cache" is still a normal turn. `/handoff` is the one command that takes arguments; it still has to start the message.

**Errors.** Ordinary turns send a short plain-language failure notice. Companion
failures are recovered automatically without replaying possibly accepted work; see below.

### Automatic recovery and readiness

The bridge automatically retries inputs that failed before a model turn or
message send could start, with backoff capped at one minute. Retry does not stop
after a fixed number of failures, and a recovered Codex runtime wakes waiting
conversations without requiring another message or a restart. Saved answers
retry delivery without running the model again.

If the selected npm Codex launcher cannot find Node, the bridge uses the matching
native executable already included in that same Codex installation. It does not
change your configuration, download a replacement, or select an unrelated
installation. Explicit native `CODEX_BIN` paths and working launchers are kept.

For an ambiguous turn outcome, the bridge stops the old session and checks saved
Codex history for a completed turn matching its receipt. A positively matched
answer can be delivered without repeating the model turn. When the outcome
cannot be established—or delivery may already have happened—the original input
is retained as unconfirmed and is **not** automatically replayed. Later messages
continue in the conversation; the next reply can explain the earlier uncertainty.
An interrupted initialization does not replay its old trigger. Payloads,
deduplication records, and saved conversation threads are preserved across restart.

Outstanding approval prompts are canceled when their Codex connection closes or
their host request is resolved. Only one question is displayed at a time, and
canceling a task clears its queued questions. New instructions during a tool
approval become fresh work. Trusted Inkbox tool auto-approval remains optional.

`inkbox-codex doctor` checks the effective Codex launcher with a bounded app-server
initialization handshake, using the same saved environment as the gateway.
Recognized startup failures include an exit code and a bounded diagnostic summary,
without raw stderr. HTTP `/health` remains a liveness endpoint (`ok: true`, HTTP
200) with separate `ready`, `codex`, and `companion` fields. HTTP `/ready` returns
503 while startup cannot be verified or a conversation is still blocked.

Startup checks refresh in the background every minute; HTTP health requests do
not start new processes. Queue diagnostics distinguish active blockage from
retained unconfirmed outcomes (`quarantined_count`), which do not block new input.
They also show unfinished counts and oldest receipt age (unknown for older
receipts). These checks do **not** prove model generation or end-to-end delivery.
Verify recovery with a fresh message and its reply in the same conversation.

#### Optional receipt inspection

Automatic recovery does not require an operator command. To inspect retained
receipts without message content, use `inkbox-codex inbox list`. After inspecting
an unconfirmed outcome, an operator can explicitly request retry or retirement
with the gateway stopped:

```bash
inkbox-codex stop
# Choose one action for the receipt:
inkbox-codex inbox recover EVENT_ID --action retire --reason "Inspected; skip stale input"
# OR acknowledge that explicitly retrying uncertain work may duplicate effects:
inkbox-codex inbox recover EVENT_ID --action retry --reason "Inspected; retry intended" --acknowledge-duplicate-risk
inkbox-codex start
```

Each explicit decision records its reason, timestamp, and previous/new state.
Retirement does not claim that processing or delivery succeeded; retry uses a
saved answer when available. Recovery commands refuse to race a running gateway.

## Scheduled jobs

Save one-off tasks, fixed intervals, or five-field cron schedules. Each job stores
its complete prompt and keeps a dedicated Codex session across executions and
gateway restarts. Schedules and execution history are local to the configured
Inkbox identity, API address, and project directory under `INKBOX_CODEX_HOME`
(default `~/.inkbox-codex`). They need no system cron service.

Ask your agent to schedule work, or use the CLI (all results are JSON):

```bash
# A daily task, evaluated in an explicit IANA timezone.
inkbox-codex schedule add --name "Morning summary" \
  --cron '0 9 * * 1-5' --timezone America/New_York \
  --prompt "Review the project's open tasks and save a concise summary."

# Every hour, with a complete prompt read from a local UTF-8 file.
inkbox-codex schedule add --name "Hourly check" --every 3600 \
  --prompt-file ./hourly-check.txt --catch-up

# Every 30 minutes for three hours: one job, six due times, no immediate run.
inkbox-codex schedule add --name "Afternoon checks" --every 1800 \
  --duration-seconds 10800 --max-runs 6 \
  --prompt "Check the project's progress and save a summary."

# One execution: use a future date and an explicit UTC offset.
inkbox-codex schedule add --name "Reminder" --once '2030-01-02T09:00:00+00:00' \
  --prompt "Summarize today's open tasks."

inkbox-codex schedule list
inkbox-codex schedule show JOB_ID
inkbox-codex schedule runs JOB_ID --limit 20
inkbox-codex schedule run-now JOB_ID
inkbox-codex schedule pause JOB_ID
inkbox-codex schedule resume JOB_ID
inkbox-codex schedule update JOB_ID --prompt-file ./updated-task.txt --no-catch-up
inkbox-codex schedule delete JOB_ID
```

Replace `JOB_ID` with the `id` returned by `add` or `list`. Intervals are seconds,
minimum 60. Cron defaults to UTC when `--timezone` is omitted. One-off timestamps
must include a UTC offset; ambiguous local dates are not accepted. During daylight
saving transitions, a nonexistent cron local time advances to the next valid
instant; a repeated autumn local time can run twice at distinct UTC times. Use
UTC for fixed UTC timing. Job prompts
may contain up to 64,000 characters. Editing a schedule restarts its timing from
the edit; editing a prompt keeps the job's existing session. A job whose execution
is already in progress cannot be deleted or have its prompt/schedule changed.

**Execution and delivery:** the gateway and machine must be running. A saved job
is not proof that it has executed: inspect `runs` for the outcome, `thread_id`,
result, and error. Plain Codex output is saved, not automatically sent to the last
chat. To request a message, include the exact recipient and channel in the saved
prompt. Saving a schedule authorizes its recurring task: scheduled turns accept
tool-operation approvals without asking again, only for that execution. Other
chats keep their own approval policy. Credentials and service permissions still
apply. Requests for missing information or sign-in cannot be answered unattended
and are recorded as failed runs. Failed tool calls are also recorded as failures,
even if the agent returns a final response. Jobs do not overlap their own executions. When a job already has an
active or manually queued run, newly due occurrences are recorded as missed and
follow that job's catch-up setting. Other jobs queued while the online worker is
busy are preserved until the worker becomes available.

### Downtime, catch-up, and pausing

Missed occurrences are tracked in durable history, including their count and the
first/last due times. **Automatic catch-up defaults to off per job.** After an
outage, enable it to combine missed occurrences into one catch-up run, or leave it
off and inspect the misses before requesting a manual catch-up:

```bash
inkbox-codex schedule update JOB_ID --catch-up
inkbox-codex schedule update JOB_ID --no-catch-up
inkbox-codex schedule catch-up JOB_ID

# Turn the whole scheduler off/on without deleting prompts, sessions, or history.
inkbox-codex schedule disable
inkbox-codex schedule status
inkbox-codex schedule enable
```

Catch-up coalesces missed work; it does not replay every old occurrence. Global
on/off is persistent and affects scheduling only, not incoming conversations.
Turning automatic catch-up off releases queued missed work for later inspection
without dropping a current scheduled occurrence.
Disabling scheduling does not cancel an execution that has already started.
Paused jobs and disabled scheduling do not discard the saved schedule or history.
Resuming a paused interval or cron job starts from the current time: intentionally
paused occurrences are not replayed. Re-enabling the whole scheduler accounts for
downtime according to each job's catch-up setting. Run history timestamps are Unix
seconds.

### Bounded recurring jobs

Set `--duration-seconds` or `--end-at '2030-01-02T12:00:00+00:00'` to stop a
recurring job automatically. A duration is converted once, when saved, into a
fixed `end_at`; restarting the gateway, pausing, or resuming never extends it.
The last due time is inclusive: a 30-minute interval with a three-hour duration
has six due times, starting after 30 minutes. A job with no due time inside its
window is rejected. Cron bounds use absolute instants, independently of the
cron timezone.

The normal 30-second dispatch grace also applies to the final due time. After
`end_at + 30 seconds`, no new execution can start, including previously queued
work, automatic/manual catch-up, retries, and `run-now`. Already-started work
may finish. Downtime records only occurrences inside the window; catch-up may
combine them while the window remains open, but does not send late work after
the deadline. Pauses do not extend the window or replay paused occurrences.

`--max-runs N` independently limits lifetime execution starts. The limit counts
successful, failed, uncertain, manual, retry, and catch-up attempts alike. A
coalesced catch-up counts as one execution; missed ticks and cancelled queued
work do not consume it. This is an attempt limit, not a guarantee of N successful
external actions. When both bounds are set, whichever is reached first stops
the job. Claims and counting are atomic and persist across restarts.

`list` and `show` include `end_at` (Unix seconds), `max_runs`, `run_count`,
`remaining_runs`, and `stop_reason` (`end_at` or `max_runs` once stopped).
Stopped jobs remain saved, disabled, and readable with their history intact.
To deliberately permit further work, extend a limit or clear it with
`schedule update JOB_ID --no-end-at --no-max-runs --enabled`. Counts never reset;
resuming or extending an exhausted time window restarts recurring timing from
the current time. Changing limits while
an execution is active is refused, just like changing its prompt or schedule.
For an uncertain execution, limits may be extended or cleared first so that
explicit recovery remains possible; changing limits does not resolve or retry it.

The corresponding `inkbox_schedule_add` and `inkbox_schedule_update` fields are
`duration_seconds`, `end_at` (ISO 8601 with UTC offset), and `max_runs`; omitted
update fields are unchanged and `null` clears `end_at` or `max_runs`. Do not pass
both `duration_seconds` and `end_at`.

### Decision-bounded recurrence

For tasks such as monitoring work until it finishes, set `decision_required=true`
(CLI: `--decision-required`) and describe the completion condition in the prompt:

```bash
inkbox-codex schedule add --name "Progress monitor" --every 300 \
  --decision-required --duration-seconds 10800 --max-runs 36 \
  --prompt "Check whether the project work is complete and save a summary. Continue only while work remains; stop once finished."
```

Each execution evaluates that condition and calls `inkbox_schedule_decide` with
`{"decision":"continue"}` or `{"decision":"stop"}` before finishing. The same
action is available inside the scheduled execution as
`inkbox-codex schedule decide --decision continue` (or `stop`). It accepts no job
or run ID: the current execution context identifies the only job it may affect.
This is not permission to create jobs or edit other schedules. Normal chat/local
administration continues to use `update`, `pause`, and `resume`.

`continue` retains the existing interval/cron cadence only when the execution
finishes successfully. `stop` disables future work immediately; the current
execution may finish its report or explicitly requested delivery. The decision
is stored in the execution's history. Repeating the same decision is idempotent;
a conflicting decision or a decision from a finished/stale execution is rejected.
Plain text such as "keep monitoring" is not treated as a decision.

A successful run with no decision pauses with `stop_reason=decision_missing`.
A failed or interrupted execution pauses with `decision_incomplete`, even if it
recorded `continue` before failing. A recorded `stop` survives failures/restarts
as `decision_stop`. Inspect the result before explicitly resuming or recovering;
retries require a fresh decision. End-time and run-count bounds still win, and
`continue` cannot undo a manual pause. Catch-up remains opt-in and coalesces missed
occurrences into one execution requiring one decision. The default is unchanged:
jobs without `decision_required` continue according to their schedule.

If the process stops during execution, the run is marked `uncertain`, rather than
automatically repeated. Inspect any effects already performed before deciding
whether to dismiss it or explicitly retry (which can repeat those effects):

```bash
inkbox-codex schedule runs JOB_ID
inkbox-codex schedule recover RUN_ID --action dismiss
# Alternatively, after inspecting the interrupted execution:
inkbox-codex schedule recover RUN_ID --action retry --acknowledge-duplicate-risk
```

A run that fails before execution is recorded as `failed`; it is not automatically
retried. The same recovery commands let you explicitly retry or dismiss it.
Recovery waits for the previous execution process to stop. If its identity cannot
be confirmed safely, cleanup remains pending rather than stopping an unrelated
process; inspect the local process and job history before proceeding.
If a saved schedule can no longer be calculated (for example, its timezone is
unavailable), that job is paused with a failed history entry. Edit its schedule
and resume it; other jobs continue running.

If a job's saved Codex session is no longer available, connecting to that session
fails rather than silently losing its conversation history. After inspecting the
failure, a local administrator can reset the session for future executions:

```bash
inkbox-codex schedule pause JOB_ID
inkbox-codex schedule runs JOB_ID
# Resolve any uncertain execution before resetting (inspect effects first):
# inkbox-codex schedule recover RUN_ID --action dismiss
inkbox-codex schedule reset-session JOB_ID
inkbox-codex schedule resume JOB_ID
```

Resetting clears only the job's current session reference. The saved prompt,
schedule, and run history remain intact; the next execution starts a new session
without prior conversation context. Reset is refused while an execution is
pending, starting, running, uncertain, or still awaiting process cleanup. It does
not retry a failed run or change any effects already performed. Use `recover`
explicitly if that run should be retried after reset.

`inkbox-codex doctor` and gateway readiness include scheduler counts and heartbeat
freshness. A missing or stale heartbeat matters only when scheduling is enabled
and jobs are enabled; an intentionally paused scheduler is not a startup failure.
Uncertain executions are reported for inspection. Doctor alerts on scheduler
health issues; scheduler diagnostics in the readiness response do not gate
incoming-message readiness. These checks do not create job storage when no
schedules exist.

If scheduled-job storage or the worker lock prevents startup, incoming
conversations remain available. Readiness reports the scheduler error, and the
gateway retries startup every 30 seconds after cleaning up the failed attempt.
Repair the storage or resolve the other worker; saved jobs resume automatically
once startup succeeds, subject to their catch-up and recovery settings.

Global scheduler controls, session resets, and uncertain-run recovery are local
CLI operations. In chat, schedule tools manage the current conversation's jobs.
The scheduling tool and CLI interfaces reject general schedule mutations from
scheduled turns; the sole exception is recording the current execution's decision
for its own decision-required job. Tasks retain the configured Codex host permissions; scheduling does not
change those permissions.

## Voice

The setup wizard has a **Phone call voice stack** section with three choices:

- **Inkbox Voice AI**: Inkbox handles the audio and conversation on Codex's behalf. Choose contact-scoped or YOLO authority during setup. Hosted outbound calls carry a task reason, inherit that saved authority by omitting a per-call override, and notify Codex through a signed `call.ended` event. The initiating turn ends after call placement; the separate call-ended turn owns the follow-up. Codex then fetches the authoritative transcript and executes any remaining post-call commitments in a side-effect-only turn; its plain model prose is never sent after hangup. Saved SMS receipts prevent a correction from repeating an accepted or uncertain send, even when Codex omits the tool result from its summary.

- **OpenAI Realtime** (when configured): the bridge pre-opens an OpenAI Realtime session and accepts the call in raw-media mode, so a natural, low-latency voice handles the conversation. It runs the call itself and has these tools:
  - `consult_agent` — do real work *now* in the project; runs in the *same* contact-keyed session as your SMS/iMessage and its answer is spoken back.
  - `register_post_call_action` / `edit_post_call_action` / `delete_post_call_action` — queue, change, or cancel work to run *after* you hang up.
  - `hang_up_call` — two-step (say goodbye, then end the call).

  When the call ends, queued actions run in your session (and any plain "reflect on the call" follow-up if none were queued) — so "after we hang up, open a PR and text me" actually happens. Enable it in `inkbox-codex setup` (it validates your OpenAI key live) or via the `INKBOX_REALTIME_*` env vars below.
- **Inkbox STT/TTS** (default): Inkbox auto-accepts the call and opens a WebSocket to the bridge; finalized transcripts become turns in your same session and Codex's replies are spoken back. Realtime may fall back to this if OpenAI cannot be reached (unless `INKBOX_REALTIME_FALLBACK_TO_INKBOX_STT_TTS=false`).

### Two calling lines

Calls — inbound and outbound — can run over either of two lines, and the agent picks the one that matches the channel it's talking on:

- **The dedicated phone number.** The agent's own number (the same line SMS uses). Outbound calls present this number; inbound calls to it ring the agent.
- **The shared Inkbox iMessage line.** The agent can also place and receive voice calls with a person it's connected to over iMessage, over the same shared line that person already messages. The underlying number is never surfaced — Inkbox resolves it from the iMessage connection — and it only works for people already connected over iMessage (an unknown caller is rejected; an outbound call with no connection is refused).

Inbound answering is configured once per identity: Voice AI uses `hosted_agent`; local Realtime and TTS/STT use `auto_accept` plus the bridge WebSocket. Outbound, the agent sets `origination` on `inkbox_place_call` (`dedicated_number` / `shared_imessage_number`), or omits it: the bridge then uses the only available line, or — when both exist — the line matching the current conversation's channel.

## External events

Besides Inkbox's own events, the webhook endpoint can inject events from outside systems (e.g. a CI failure) to wake the agent on its own `external:<source>` thread. Routing is by *verified source*, never by the body's claimed event type:

- **Registered providers** (e.g. GitHub via `X-Hub-Signature-256`) are verified with their own secret from `INKBOX_WEBHOOK_SECRET_<NAME>`; registering the provider + setting its secret is the opt-in, and forged signatures are rejected outright.
- **Mock provider** accepts a shared secret directly in `X-Inkbox-Mock-Secret`, matched against `INKBOX_WEBHOOK_SECRET_MOCK`. It is intended for manual `curl` probes and test systems that cannot calculate a body signature. A valid secret makes the event verified and wakes the agent even when generic external events are disabled.
- **Everything else** (unknown sources, or Inkbox-signed payloads with no handler) is delivered only when `INKBOX_EXTERNAL_EVENTS_ENABLED=true`, and unverified events carry a cautious directive that forbids irreversible action on their say-so.

No human reads an external thread, so the agent is told to act via its tools rather than reply. Adding a source is drop-in: a new module in `inkbox_codex/webhook_providers/` with a `@register_provider` class.

Send a mock event with:

```bash
curl --fail-with-body --request POST 'https://your-agent-host.example/webhook' \
  --header 'Content-Type: application/json' \
  --header "X-Inkbox-Mock-Secret: $INKBOX_WEBHOOK_SECRET_MOCK" \
  --data '{
    "id": "mock-run-123",
    "source": "mock-ci",
    "event": "workflow.failed",
    "title": "Mock workflow failed",
    "summary": "Inspect the repository and decide what action is appropriate.",
    "requested_action": "Investigate the failure and take any safe corrective action."
  }'
```

## Computer events

`computer.*` events (created, started, stopped, paused, resumed, failed, deleted) run one turn each in a `computer:<computer_id>` session, so every event for a computer shares history and never mixes into a contact's session. Turns for one computer run in order; a later event does not interrupt an earlier one. The turn names the event, computer, state and failure category; the agent's text reply is not sent anywhere. The bridge does not subscribe to these events itself; a hosted agent receives the ones selected in its triggers.

## Email replies

Automatic email replies use **reply-all** on the original message. The reply goes
to its `Reply-To` address (or sender), with the other visible To/CC recipients
included in CC. The agent's own mailbox and BCC recipients are excluded, and the
original email thread is preserved. No mention is required for email replies.
Queued replies, approval prompts, and send-failure recovery retain the original
message's reply target even if another message arrives in the same session.

If an inbound event lacks the original message ID, the bridge cannot send an
automatic reply-all; it does not fall back to a sender-only email.

Live reply-all CI uses the existing `CODEX_INKBOX_API_KEY` and
`REMOTE_INKBOX_API_KEY` to verify real reply delivery, sender deduplication,
self-exclusion, and reply-thread headers. An optional `REPLY_ALL_INKBOX_API_KEY`
for a third, non-auto-replying dedicated inbox enables separate CC delivery
checks (including additional original To recipients). Those two additional
cases are explicitly skipped when the third credential is absent; two-identity
checks do not prove independent CC delivery.
The live channel workflow's `email_reply_all_only` input runs just these checks,
with both deterministic and real-model gateway runs, without SMS reset traffic.

## Media

**Inbound.** When someone sends an MMS image, an iMessage attachment, or an email with files, the gateway downloads them to `~/.inkbox-codex/media/` (override with `INKBOX_CODEX_MEDIA_DIR`) and appends the local paths to the message, so Codex can open them with its Read tool — including viewing images. Media-only messages (no text) still wake the agent.

**Outbound.** Codex sends media with a single tool call per channel — it just passes local file paths, and the tool handles any upload-then-send round trip internally:
- **Email** — `inkbox_send_email(..., attachment_paths=[...])` (base64 inline, ~25 MB total).
- **iMessage** — `inkbox_send_imessage(..., media_path=...)` (uploaded + sent, ≤10 MB).
- **SMS/MMS** — `inkbox_send_sms(..., media_paths=[...])` (uploaded + sent; `media_urls` also accepts already-hosted URLs).

## Vault and 2FA codes

Codex can access credentials and generate current 2FA codes from Inkbox Vault
without opening a browser for each request.

1. Store the credential in your Inkbox Vault and grant the agent identity access.
   For 2FA, use a **login** secret with TOTP configured.
2. Set `INKBOX_CODEX_VAULT_KEY` to your vault unlock key in the bridge's local environment
   or its `.env` file (normally `~/.inkbox-codex/.env`). This is separate from
   `INKBOX_API_KEY`. Keep the key out of chat and source control.
3. Restart the bridge with `inkbox-codex restart`, or restart its service if you
   run it through a service manager.

   If the agent is hosted by Inkbox, a key exported in a shell or set in a local
   environment never reaches it. Instead, save the key as a Secret named
   `INKBOX_CODEX_VAULT_KEY` in the identity's **Env vars** tab in the Inkbox Console,
   and retry once the agent shows the change applied.
4. Ask: "Get the current 2FA code for my Example login from Inkbox Vault."

The agent uses `inkbox_list_vault_secrets` to find the login, then calls
`inkbox_get_totp_code` with its `secret_id`. The result includes `code`,
`period_start`, `period_end` (Unix timestamps), and `seconds_remaining`. Request
a fresh code if it expires. This tool returns neither the password nor the TOTP seed.

`inkbox_get_vault_secret` retrieves one credential when the task needs it. Login
results include `has_totp` instead of the TOTP seed. Listing returns metadata only
and works without an unlock key. The tools follow the API key's access scope, so
use the agent-scoped key configured by setup.

The bridge unlocks the vault only when a credential or 2FA tool needs it. An
incorrect bridge vault key or failed unlock returns a tool error; messaging and
metadata listing remain available. Correct the key locally and restart (hosted by
Inkbox: update the Secret in the identity's Env vars tab), or retry after a
temporary service failure.

Use the bridge-specific `INKBOX_CODEX_VAULT_KEY` rather than the SDK-wide
`INKBOX_VAULT_KEY` or `vault_key` in `~/.inkbox/config`. Those SDK-wide settings
trigger eager unlocking for every SDK client, including the messaging gateway.
If you followed earlier instructions using `INKBOX_VAULT_KEY`, rename that setting
and remove any SDK-wide vault key used only by this bridge before restarting.

If the requested secret is missing, check its access grant to this agent. A login
without TOTP must have it configured before the agent can generate codes.

## Config reference

| Env var | Required | Default | Description |
|---|---|---|---|
| `INKBOX_API_KEY` | yes | - | Agent-scoped Inkbox API key. |
| `INKBOX_IDENTITY` | yes | - | Inkbox agent identity handle. |
| `INKBOX_SIGNING_KEY` | inbound | - | Webhook HMAC secret for signed inbound events. |
| `INKBOX_CODEX_VAULT_KEY` | vault reads / 2FA | - | Vault unlock key, supplied locally (hosted by Inkbox: a Secret in the identity's Env vars tab) and used only when a credential or 2FA tool needs it. See [Vault and 2FA codes](#vault-and-2fa-codes). |
| `CODEX_PROJECT_DIR` | yes | cwd | Directory Codex works in. |
| `CODEX_MODEL` | no | CLI default | Model override for bridged sessions. |
| `INKBOX_REQUIRE_SIGNATURE` | no | `true` | Refuse unsigned inbound webhooks unless `false`. |
| `INKBOX_SKIP_WEBHOOK_RECONCILE` | no | `false` | Leave webhook subscriptions untouched on start. For deployments that provision them ahead of time, where the destination is fixed or this API key may not change it. They must already point at this bridge's webhook URL, or nothing arrives. |
| `INKBOX_DELIVERY_MODE` | no | unset | `local`: open no tunnel, register no webhook URL, and listen on `127.0.0.1` only (bodies up to 2 MiB, Inkbox signature still required). Events from inbound sources (`inbound.received`) are handled in this mode and on hosted agents: `agent` handlers start a turn in the `inbound:<source>` session; `script` handlers run the command with the event as JSON on stdin (120 s timeout, up to 5 runs, failure reported back to Inkbox), and non-empty output starts the turn. The turn points at `~/.inkbox/inbound/events/<delivery_id>/`, holding `body` (the request body as received, or the script output) and `request.json` (method, query, headers, event metadata); bodies up to 4 KiB of UTF-8 are also shown inline. Event files are deleted after 7 days. |
| `INKBOX_CONTACT_MEMORIES_ENABLED` | no | `true` | Add memories supplied with the matched webhook contact as background context. |
| `INKBOX_BASE_URL` | no | SDK default | Override the Inkbox API base URL. |
| `INKBOX_PUBLIC_URL` | no | - | Public bridge URL. Omit to use an Inkbox tunnel. |
| `INKBOX_CODEX_A2A_REGISTRY_PATH` | no | `~/.inkbox-codex/a2a_tasks.json` | A2A recovery and deduplication file. Existing profiles retain this location even with a custom `INKBOX_CODEX_HOME`. Use a separate path for a new isolated profile; changing an active profile's path requires preserving its existing file. |
| `INKBOX_TUNNEL_NAME` | no | identity handle | Tunnel name override. |
| `INKBOX_ALLOWED_USERS` | no | - | Local allowlist (emails / E.164 numbers). Usually leave empty and use Inkbox contact rules. |
| `INKBOX_ALLOW_ALL_USERS` | no | `false` | Allow all senders admitted by Inkbox contact rules. |
| `INKBOX_BRIDGE_PORT` | no | `8767` | Local webhook server port. |
| `INKBOX_PERMISSION_TIMEOUT_S` | no | `600` | Seconds to wait for a permission/poll reply. |
| `INKBOX_GROUP_REPLY_MODE` | no | `auto` | Group SMS/iMessage/WhatsApp, Slack, and Companion email replies: `auto` lets the agent decide; `mention` requires a native WhatsApp/Slack @mention, SMS/iMessage/WhatsApp `@agent` or `@<agent-handle>`, or Companion email addressed To the agent. Other messages become context without starting a turn. Also configurable in setup. |
| `INKBOX_IMESSAGE_THREADED_REPLIES` | no | `false` | Preview native iMessage replies, ordinary burst collection, and queued follow-ups. Requires a compatible SDK and API; see [Native iMessage replies](#native-imessage-replies-opt-in-preview). Environment-only; no wizard change. |
| `INKBOX_COMPANION_RESPONSE_MODE` | no | `safe` | Companion SMS/MMS, iMessage, WhatsApp, email, and Slack: `safe` wakes only for direct access; `relaxed` permits any delivered sender. Both honor Auto/Mention. Sponsored access stays context-only in Safe mode; Slack rejects explicit unknown access labels. Also configurable in setup. |
| `INKBOX_CODEX_AUTO_APPROVE_INKBOX_TOOLS` | no | `false` | Auto-accept Codex MCP prompts for Inkbox tools only. The setup wizard writes `true` when you trust the agent to send through Inkbox without per-call approval. |
| `INKBOX_REMOTE_TOOLS_EXCLUDE` | no | unset | Comma-separated remote Inkbox tool names to hide. Listed tools are left out of the tool list, along with compatibility names that map to them, and calls to them are refused. A listed name that is also a local tool hides only the remote one; the local tool keeps working. |
| `INKBOX_A2A_PROGRESS_INTERVAL_SECONDS` | no | `180` | Seconds between progress updates for active inbound A2A tasks. Set to `0` to disable periodic updates. |
| `INKBOX_VOICE_STACK` | no | `inkbox_tts_stt` | `inkbox_voice_ai`, `openai_realtime`, or `inkbox_tts_stt`. When absent, legacy Realtime settings remain compatible. |
| `INKBOX_VOICE_AI_AUTHORITY_MODE` | Voice AI | `contact_scoped` | Saved Voice AI authority selected during setup: `contact_scoped` or `yolo`. |
| `INKBOX_VOICEMAIL_DETECTION` | no | `enabled` | Outbound-call voicemail policy: `enabled` or `disabled`. Live CI uses `disabled`. |
| `CODEX_BIN` | no | `codex` | Codex CLI executable to run. |
| `CODEX_SANDBOX` | no | `workspace-write` | App-server thread sandbox (`read-only`, `workspace-write`, `danger-full-access`). |
| `CODEX_APPROVAL_POLICY` | no | `on-request` | Codex approval policy for bridged turns. |
| `INKBOX_REALTIME_ENABLED` | no | `false` | Use OpenAI Realtime for calls. Needs a key; off → Inkbox STT/TTS. |
| `INKBOX_REALTIME_API_KEY` | realtime | `OPENAI_API_KEY` | OpenAI key with `/v1/realtime` access. |
| `INKBOX_REALTIME_MODEL` | no | `gpt-realtime-2` | Realtime model id. |
| `INKBOX_REALTIME_VOICE` | no | `cedar` | Realtime voice name. |
| `INKBOX_REALTIME_FALLBACK_TO_INKBOX_STT_TTS` | no | `true` | Fall back to Inkbox STT/TTS if OpenAI connect fails. |
| `INKBOX_EXTERNAL_EVENTS_ENABLED` | no | `false` | Wake the agent on unrecognised (external) webhooks — see [External events](#external-events). |
| `INKBOX_WEBHOOK_SECRET_<NAME>` | per provider | - | Verification secret for a registered third-party webhook provider (e.g. `INKBOX_WEBHOOK_SECRET_GITHUB`). |
| `INKBOX_TURN_REPORT_SOCKET` | no | unset | Unix datagram socket that receives hosted turn outcome reports. See [Turn outcome reports](#turn-outcome-reports). |
| `INKBOX_WEBHOOK_SECRET_MOCK` | mock provider | - | Expected plaintext value of the `X-Inkbox-Mock-Secret` header. Use a random secret. |

## Tools exposed to Codex

The agent reaches you (or third parties) through a local stdio MCP server. It exposes 50 tools by default, plus 15 when WhatsApp is configured, 10 when Slack is enabled, and 2 when native iMessage threading is enabled (77 total).

- `inkbox_schedule_add` · `inkbox_schedule_list` · `inkbox_schedule_update` · `inkbox_schedule_delete` · `inkbox_schedule_run_now` · `inkbox_schedule_history` · `inkbox_schedule_catch_up` · `inkbox_schedule_decide` — persistent local jobs, time/run/decision bounds, dedicated sessions, and missed-run history. See [Scheduled jobs](#scheduled-jobs).
- `inkbox_whoami` — its own identity: handle, mailbox, iMessage status, and its two calling lines (dedicated number vs shared iMessage line).
- `inkbox_place_call` — place an outbound voice call over either line (`origination`: `dedicated_number` / `shared_imessage_number`) — see [Two calling lines](#two-calling-lines).
- `inkbox_list_calls` · `inkbox_get_call` · `inkbox_get_call_transcript`: read calls across both line types, connection history, action items, and speaker-attributed transcripts.
- `inkbox_list_call_tool_activity` · `inkbox_hangup_call`: inspect Voice AI tool outcomes or request live-call teardown. Unknown activity outcomes stay unknown; hangup may return a still-active status while teardown completes.
- `inkbox_list_emails` · `inkbox_get_email` · `inkbox_get_email_thread`: list mailbox summaries, read full messages, and inspect ordered thread summaries. Fetching an inbound message marks it read; listing and thread reads do not.
- `inkbox_send_email`: send to one address or a list, with optional CC/BCC, plain `body`, `body_html`, and local `attachment_paths`.
- `inkbox_reply_email` · `inkbox_forward_email`: reply to an inbound sender, set `reply_all=true` for server-resolved To/Cc recipients, or forward a stored message. These take the stored message UUID; `send_email.in_reply_to_message_id` instead takes the RFC Message-ID.
- `inkbox_mark_emails`: mark selected messages read/unread and report individual failures.
- `inkbox_send_sms`: send to an E.164 number, 2-8 group recipients, or an existing `conversation_id`; attach local `media_paths` or hosted `media_urls`. The legacy conversation ID in `to` remains supported.
- `inkbox_send_imessage`: send into a conversation or to supported recipients, with optional `media_path` or one hosted `media_urls` entry.
- `inkbox_get_sms` · `inkbox_get_imessage`: inspect an individual message and its current status, media, or reactions.
- `inkbox_react_imessage` · `inkbox_remove_imessage_reaction`: add a named tapback or remove your own reaction. Inspect the returned target and part index, which may differ from the requested target.
- `inkbox_get_imessage_thread` · `inkbox_get_imessage_conversation_thread`: bounded native-thread pages, available only with `INKBOX_IMESSAGE_THREADED_REPLIES=true`; reply targets and fallback policy are bridge-owned. Send idempotency works with or without this setting.
- `inkbox_lookup_send`: recover an email/SMS/iMessage send's original ID using its operation and request key, without sending again.
- `inkbox_list_text_conversations` · `inkbox_get_text_conversation` — browse SMS threads and history.
- `inkbox_list_imessage_conversations` · `inkbox_get_imessage_conversation` — browse iMessage threads and history (find the `conversation_id` to send into).
- `inkbox_lookup_contact` · `inkbox_list_contacts` · `inkbox_get_contact` — resolve and read address-book contacts (reverse-lookup by email/phone, free-text search, or full record by id).
- `inkbox_create_contact` · `inkbox_update_contact` · `inkbox_delete_contact` — save, edit, and remove organization-wide contacts. Changes affect the shared address book. vCard export/import is not exposed.
- `inkbox_list_vault_secrets` · `inkbox_get_vault_secret` · `inkbox_get_totp_code`: find vault credentials, retrieve one credential, or generate a current 2FA code. See [Vault and 2FA codes](#vault-and-2fa-codes).
- `inkbox_a2a_call` · `inkbox_a2a_check` · `inkbox_a2a_reply` — delegate work to another agent and follow its task.
- `inkbox_list_a2a_tasks` · `inkbox_list_a2a_messages` — page and search this identity's inbound and outbound A2A history, with participant, task, context, role, state, and timestamp filters.
- `inkbox_a2a_complete` · `inkbox_a2a_ask_caller` · `inkbox_a2a_fail` — commit the outcome of a verified inbound A2A task. These tools are rejected outside that task's isolated session.

Call and conversation listings accept `limit`, `offset`, `start_datetime`, `end_datetime`, and `tz`. SMS/iMessage conversation listings include groups by default. SMS history accepts limit/offset; iMessage history also accepts date bounds. Email listing scans a bounded page of summaries and filters `unread_only` and `query` within that page. Query matches subject, snippet, and addresses, not full bodies. Follow `next_offset` even when `items` is empty. Use date bounds to narrow large mailboxes.

Email/SMS/iMessage send tools return `accepted`, the actual status fields, `operation`, and `idempotency_key`; acceptance is not delivery confirmation. The former `sent: true` result is replaced. Preserve the exact key and payload after uncertainty, call `inkbox_lookup_send`, then fetch the message to inspect delivery. Sender-only replies use `mail.send`; reply-all uses `mail.reply_all`. A missing lookup result is not permission to send a replacement with a new key. When a tool uploaded media, retain its returned `media_urls` and reuse those instead of re-uploading on retry. SDK advisory notices are returned as `{data, notices}` when present; ordinary results retain their normal shape.

Inbound A2A tasks acknowledge pickup immediately. While a task remains active,
the worker sends a short progress update about every three minutes by default;
these updates are visible in task history without starting a requester turn.

The bridge requires Inkbox SDK 0.7.29 or newer (below 1.0.0).

On a live call, the OpenAI Realtime voice agent additionally gets `consult_agent`, `register_post_call_action` / `edit_post_call_action` / `delete_post_call_action`, and `hang_up_call` — see [Voice](#voice).

## Smoke test

1. `inkbox-codex doctor` — everything green.
2. Text `START`, then text the agent; verify it replies in the same thread.
3. Ask it to do something requiring a command (e.g. "run the tests") and verify you get a permission text; reply `1` and verify the result comes back.
4. Ask it something open-ended enough to trigger a poll; reply with a number.
5. Email the agent; verify the reply lands as an email on the same thread.
6. Call the number, ask what it's working on, hang up mid-answer, and verify the late voice tail is not silently sent as SMS or email.

## Development

```bash
python -m pytest
```

When a PR bumps the package version, prefix its title with the new semantic version
in backticks, followed by a colon and space: `` `0.0.0`: PR title ``.

## Architecture notes

- **Tunnel-first inbound**: with a signing key, the gateway opens an Inkbox tunnel, reconciles mail/text/iMessage plus `call.ended` subscriptions, and sets the identity's incoming-call action from the selected stack — `hosted_agent` for Voice AI or `auto_accept` plus the call WebSocket for local stacks.
- **Session routing**: direct messages use the resolved contact id across channels, falling back to the channel conversation or raw address/number. Group SMS uses the group conversation id regardless of sender.
- **Escalation over the active channel**: a pending permission/poll captures the contact's next inbound message as its answer, on whichever text channel they're using.
- **Codex app-server**: each contact session owns one `codex app-server` subprocess, one Codex thread, app-server approval request handling over Inkbox, and a local stdio MCP server for the Inkbox tools.

### HD realtime voice

Realtime calls request 16 kHz mono PCM16 call audio. The bridge continuously
resamples to and from the realtime session's 24 kHz PCM format, preserving audio
across WebSocket frame boundaries. Older call streams that advertise 8 kHz μ-law
(or omit their audio descriptor) remain supported. Call audio quality also depends
on the remote connection. Hosted voice and managed speech modes are unchanged.


## Dedicated WhatsApp

WhatsApp supports direct conversations and existing inbound-admitted groups for approved agents with a dedicated iMessage number. Request access in the console. Once access is available, an already running bridge can receive WhatsApp messages without a new local toggle or restart.

Normal final answers reply to the original WhatsApp conversation automatically. The tools support fresh channel status, direct sends, conversation/message reads, one attachment upload, renewed attachment access, local read state and lookup of an accepted send by its original request key. A send accepts text up to 4000 characters and one owned attachment ID. Check `inkbox_get_whatsapp_status` for the current attachment limit: 5 MiB by default, with a hard 20 MiB transport ceiling. Sending is not delivery confirmation; delivery notifications do not start a new model turn or automatically resend.

After an uncertain send, preserve its `idempotency_key` and `media_id`. Use `inkbox_lookup_whatsapp_send`, then `inkbox_get_whatsapp_message` to inspect the original result; do not upload again or choose a new key to recover it. Use one E.164 string to start a direct conversation; recipient arrays and comma-separated recipients are rejected. Existing direct conversations use `conversation_id`. Explicit `reply_to_message_id` quotes a visible message in that conversation. Thread reads and named/custom reactions have dedicated tools. New ordinary replies and tool sends are plain chat messages. Use an explicit quote only to refer to an older message, distinguish multiple requests, or identify a specific attachment. Existing saved sends keep their original quote, payload, and request key during recovery. Reaction-triggered replies remain plain. An explicit quoted reply is never automatically replaced by a plain response, including after a rejected or uncertain send. Reaction updates from peers are contextual signals, not new commands. Typing, voice and remote-read receipts are not supported. Local `inkbox_mark_whatsapp_read` only updates visible history.

Inbound images are attached to the native Codex turn, including photos without captions. Voice notes use the transcript delivered with the message; unavailable transcripts are reported without guessing. Requested outgoing media uses `inkbox_upload_whatsapp_media` followed by `inkbox_send_whatsapp`; a local path in the final answer does not send a file.

WhatsApp requires Inkbox SDK 0.7.29 or newer (below 1.0.0). Its 15 tools are registered only when the bound identity reports `whatsapp_configured=true`. This uses configuration rather than current sending permission, so configured identities with restricted sending can still inspect status and accessible history. Capability is refreshed on MCP tool discovery; reconnect the session after enabling WhatsApp if the host caches its tool list. If discovery cannot read the identity, WhatsApp tools stay hidden while other tools remain available. Each operation still checks current access through the API.

### WhatsApp Companion groups

Existing WhatsApp groups use the same Companion configuration, ordered durable inbox, complete initialization snapshot, and Safe/Relaxed response modes as iMessage. A current sponsor grant admits otherwise default-denied peers only within its group; it does not grant direct-message access or permission in another group. Explicit contact blocks remain authoritative. The bridge revalidates the exact activation before submitting a turn or sending a queued reply, and keeps original/native mention metadata separate from historical context. Group names remain display labels, never destinations; creating groups is not supported.

Use a compatible SDK with WhatsApp Companion channel and sender-access support. Native thread expansion is unavailable inside a Companion turn: use its supplied scoped history. Retained legacy group send intents cannot be converted to direct messages; preserve the original request key for read-only receipt lookup.

### Externally registered schedules

When timing is managed externally, saving a job is a local intent, not confirmation that it is scheduled or has executed. Read `registration_status` in the schedule result: `pending` means registration is still waiting, `registered` confirms acceptance, and `rejected` includes an actionable `registration_error`. A rejected revision is acknowledged once and does not retry indefinitely. Edit the same job to correct it; do not silently change the requested cadence. Execution is confirmed separately in schedule history.

See [Remote Inkbox tools](REMOTE_TOOLS.md) for discovery, permissions, retained local capabilities and retry behavior.

### Managed diagnostics

When `INKBOX_HOSTED_MODE=1`, doctor reads the secret-free report named by
`INKBOX_DIAGNOSTICS_FILE`. Reports must match the identity and harness, belong to
this user, have private file permissions, and be no more than 60 seconds old.
Missing, stale, or unhealthy reports do not establish readiness. With
`INKBOX_DIAGNOSTIC_CONTEXT=terminal`, the signing key is checked in the runtime
report; the key itself is not needed in the terminal. Runtime processes still
require their own signing key. Managed delivery does not require ordinary webhook
subscriptions. Standalone diagnostics are unchanged. These checks do not send
messages or prove end-to-end delivery.

### Turn outcome reports

When the host sets `INKBOX_TURN_REPORT_SOCKET` to the path of a Unix datagram socket, the gateway reports each hosted delivery that starts an agent turn. Unset, nothing is sent. Each transition is one UTF-8 JSON datagram of at most 64 KiB, sent best effort without blocking; a missing or full socket never affects the turn.

```json
{"version":1,"event_id":"evt_<64 hex>","state":"failed","reason":"model_auth_rejected",
 "error":{"type":"CodexTurnFailed","message":"...","stack":"...","log_tail":"..."},
 "started_unix_ms":1767225600000,"finished_unix_ms":1767225612000}
```

- `event_id` is the delivery's event ID. `state` is `started`, `completed`, `failed`, or `unknown` (the outcome cannot be confirmed).
- `reason` and `error` appear only on `failed` and `unknown`, and only when known. `reason` is `timeout` (the turn limit was reached), `crashed` (Codex exited, or the gateway stopped mid-turn), `model_auth_rejected`, `model_quota_exhausted`, `model_rate_limited`, `model_error` (another model-side turn failure), `tool_error` (a sandbox failure), or `internal_error`.
- `error` holds the exception type, message, stack, and the last 50 gateway log lines. Long fields are truncated to fit: the message keeps its start, the stack and log tail keep their end.
- On start, a turn left running when the previous gateway process exited is reported as `unknown` with reason `crashed`, on every start until the delivery is resolved. Receivers should ignore repeated and invalid reports.

### Incoming voice notes

Incoming audio keeps its original attachment. When transcription is pending, the gateway waits up to 60 seconds for its completion notification, then reads the message once. Available transcripts are labeled as auto-generated voice-note text, not typed messages. If transcription fails, remains pending, or cannot be read, the original attachment follows the existing message-handling path. Completion notifications are registered automatically and do not create a second agent turn.

Slack voice memos follow the same wait, read, and label rules, matched by the received event's message ID; their completion notifications are added to the Slack subscription.
