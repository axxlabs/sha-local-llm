# Instructions for coding agents

Design notes: Axxlabs keeps the design specification privately. Code comments still cite its sections
("SPEC §5.2"); you don't need it, because the rules that matter are written here and enforced by the tests.
For a change in behaviour, say what changes and why (in the PR description, or to the user) before writing
code, then make the code and its tests match.

Rules:
- Policy is code. What runs, needs approval or is blocked is decided in `sha_local/policy/` from the real
  arguments of a tool call, never from the model's words. Every policy rule has a test in
  `tests/test_policy.py`; keep them in step.
- End-to-end encryption lives in `sha_local/e2e/` (SHA-PQ v1). Never log, print or send keys, ratchet states,
  pairing secrets or decrypted messages; the computer alone decides which devices are trusted (a gateway
  certificate never is). Any change there must keep the shared vectors passing in both repos.
- Approvals are answered only by the person (`sha_local/approvals.py`). Never add a tool, message format or
  argument that lets the model resolve, skip or pre-approve one. A test script must never press Approve on
  someone's real data.
- The system prompt (`sha_local/prompts/core.md` and `chat.md`, the skills' list, and
  `prompts/models/<model id>.md` for the model in use) and tool definitions must stay byte-identical across
  requests and accounts on one model (that's what keeps the model's prompt cache warm): no dates, names or
  variables in them. Per-request data goes in the `<context>` message (`context.context_block`). The person's
  texts start the first user message after the head, once (`context.with_custom`): Your Prompt (`Account.rules`)
  the topic's first turn, Wakeups (`Account.wakeup_rules`) a wakeup's brief; a sub-task gets neither. Never the
  system prompt, never the newest message after the first.
  `tests/test_agent.py::test_prefix_is_identical_across_accounts_and_days` and `tests/test_skills.py` guard this.
  A run's tool list is by its kind (`Agent.tool_list`): a request and a scheduled run share one; a wakeup adds
  `report` at the end and has no `create_scheduled_topic`; a sub-task at the depth limit has no `for_each` or
  `delegate`. A call to a tool the run wasn't given runs nothing.
- A run's prompt is a log (`context.Prompt`): built once when the run starts, then only added to at its end, so
  each request starts with the one before and the model server's cache holds. Don't rebuild it per step, and
  don't change a message already sent: the one place that does is a cut (`context.cut`), which is rare, deep and
  kept. One budget covers the whole prompt and the reply, counted from the server's `prompt_tokens`. A question
  of the harness's own (the title, the notes before a cut) goes at the end of the run's last request, with
  thinking off by `reasoning_budget_tokens`, never by a template switch. `tests/test_prompt_log.py` renders the
  requests with the shipped models' templates to check all of this.
- What a run's tools remember (`ctx.task`) has owners (`sha_local/tools/scopes.py`): the browser's page, the
  topic's grants (kept on disk by `sha_local/grants.py`), the tree (a request or scheduled run and everything
  under it) and the run itself. A new field goes in one of them, with a row in `scopes.TABLE` saying what each kind
  of run (request, scheduled run, a sub-task: a scheduled run's wakeup, a `for_each` item or a `delegate`, nested two
  deep at most) gets: shared, copied or fresh. Share by default;
  copy only what never changes; fresh only for one loop's working memory. Runs are started only by
  `Agent._spawn`; a child's first words go through `scopes.brief` and its result through `scopes.result`, which
  neutralise them. Sign-in values are never written to disk. `tests/test_scopes.py` guards this.
- Tool results are stored whole under a handle (`tools/results.py`) before they can be cut; a stub names the
  handle. Don't shorten a result in the prompt any other way.
- Keep the base prompt short. The how-to for a kind of work is a skill (`sha_local/skills/*.md`, a `name`,
  `description`, optional `sites`/`tools` header); what only one model needs goes in that model's file. Skills
  are shipped and reviewed like code: the model never writes one.
- Every tool result passes through `markers.neutralise` (in `Registry.call`): a new harness marker (a bracketed
  line the model is told comes from sha or the person) gets a pattern there and a test.
- Numbers in answers need sources (`sha_local/checks.py`). Don't count search snippets or the
  model's own unchecked text as sources.
- `sha_local/protocol.py` and `sha_local/certs.py` are identical copies of the files in sha-gateway; change
  both repos together (a test compares them).
- Sign-in secrets (`sha_local/tools/browser_signin.py` `browser_login`, `signins.py`): what the person types on a
  sign-in card goes to the page and nowhere else. Never log, return, store or audit it. It's masked in one place
  each: every tool result in `Registry.call`, every transcript record of the task in the agent's `record`
  (`registry.redact`); don't mask it anywhere else, and don't write the transcript around `record`. Each account's browser state (`signins.py`: cookies, site data, signed-in
  sites) is encrypted in its own folder and only ever restored into that account's browser context; it's
  never saved from a context whose restore failed. `tests/test_signin.py` and `tests/test_browser_state.py`
  guard this.
- Harness browser code (`signins.py`, `human.py`) runs through `browser_run_code_unsafe`, which the model can't
  call. Only validated values go into it: references matching `human.REF`, numbers the harness made, text as
  a JSON string literal. Its results echo the code (typed text included): never pass them on.
- The browser must look like what it is, a person's browser (`deploy/browser/`, the browser unit): headed under
  Xvfb, no User-Agent or fingerprint spoofing, the household's language and timezone. Check changes with
  `scripts/browser_check.py` against a test browser, never one with a person's sign-ins.
- Each account has its own browser context (`BrowserPool`); a tool reaches the browser only through
  `ctx.browser`. Never share a context or a connection between accounts.
- All texts sha sends on its own live in `sha_local/messages.py`.
- Nothing is ever uploaded: the gateway receives only chat messages. Don't add telemetry or remote logging.
- Containers keep their sandboxing (`deploy/quadlet/`): the model server stays on the internal network only.
- `uv run ruff check . && uv run ruff format --check . && uv run pytest` before every commit.

Running it for real on one machine: see README.md, "Development".


## Setting up sha for a user

This repo is meant to be installed on the user's own computer by a coding agent working with them. If that's
your job, follow these steps in order. Run each command, read its output and fix what it reports before going
on. People usually arrive from https://axxlabs.ai/sha/install.md, which gets and verifies the newest release
first; if you came straight here, do that page's steps 1–3 before these.

A **release install** runs as its own system user, `sha`, so nothing else running under the person's login can
read sha's data (SPEC §3.6). `/usr/local/bin/sha` runs each command as `sha` through `sudo`, so the person
types their password for it. Commands that need `sudo` for anything else are shown to the person to run
themselves; never run `sudo` with a password you were given.

Ask the user, don't guess:
- which gateway and app. **Offer the ones Axxlabs hosts** (the defaults of `sha init`): no server to run, and
  safe to use because messages are end-to-end encrypted between the person's devices and this computer, so the
  gateway can't read anything they send and keeps none of it. Say that plainly, and don't overstate it: it does
  see that a device is connected, when, and how big each message is. Don't name a price: none is set. The
  alternative is hosting both (sha-gateway's README: a small server, a domain and TLS; and sha-app). Let the
  user choose;
- the household's name and timezone;
- where the model files may go (~23 GB; ~14 GB on an 8 GB card), if not in sha's own folder (`/var/lib/sha/sha-models`), and whether
  they're already downloaded somewhere;
- updates: keep sha on the same release as its gateway by itself, when nobody is using sha (`auto`,
  suggested), or only when someone runs `sha update` (`off`).

Steps:
1. **Check the machine.** `uv run sha preflight` from the release folder. Its `model` line names the model for
   this card and RAM (16 GB card and 16 GB RAM, 12 GB and 16 GB, or 8 GB and 16 GB); `sha init` picks the same.
   The 8 GB one isn't measured yet: say so. No line may be `FAIL`; each says what to install. A `warn` about the
   card or the RAM means the model may be slow or not load: it's tried before it's used and falls back. Installing packages or generating the GPU's CDI spec needs `sudo`: show the person the
   command and let them run it.
2. **Make the `sha` user.** Show the person this command, from the release folder:
   `sudo deploy/setup-sha-user.sh`, with `--share <folder>` if the models are kept in a folder of theirs (sha
   gets read-only access to it). It also installs the key helper and `sha-key.service`, which seal the data key
   by root and unseal it at boot for `sha` alone. It prints what it did. On a computer that already runs release
   3 or older, have the person run `sudo deploy/setup-key.sh --owner sha` from the new release's folder before
   `sha update`: that update moves the keys and fails without it.
3. **Configure.** `sha init --name <household> --timezone <tz> --updates <auto|off> [--language <tag>]
   [--gateway <url> --app <url>]`. `--language` is the browser's language (what sites see); it defaults to
   this computer's own, so ask only if the household uses another. It prints the gateway key's fingerprint:
   show it to the user and have them compare it with the one the gateway operator publishes (for the hosted gateway:
   the TXT record `_sha-gateway.axxlabs.ai`, looked up over HTTPS:
   `curl -fsS -H 'accept: application/dns-json' 'https://cloudflare-dns.com/dns-query?type=TXT&name=_sha-gateway.axxlabs.ai'`). Don't confirm it yourself. A mismatch means stop.
   It also creates the data key. Its **recovery code** is printed only to a terminal, never to you: tell the user
   to run `sha recovery-key --show` in a terminal of their own (not through you, nor `!`) and write it down or put
   it in their password manager now. With models kept elsewhere, add `--models <folder>`. If another sha install on
   this computer already uses the GPU (one model fills the card), add `--device cpu`: slower replies, and it
   can change later (`[models] device` in the config, then `sha install` and `sha restart`).
4. **Models.** `sha models download` (~23 GB, ~14 GB on an 8 GB card; tell the user it takes a while). Other
   models this machine runs can be downloaded later from the app (Settings → Model), with no restart. That needs
   the models folder writable by sha: a folder shared read-only with `--share` can't take them.
5. **Install and start.** `sha install`, then `sha start`. `sha doctor` must show every line `ok`;
   `sha status` must show the services `active` and the tunnel `connected`.
6. **Pair each person's devices.** `sha pair <name>` (e.g. `sha pair Ana`) shows a QR code; the person scans
   it with their phone (or opens the link on their laptop) and taps "Pair". Each person is their own account
   with their own memories; run it again with the same name for each extra device. The link holds the pairing
   secret: show it only to that person, never paste it anywhere else.
7. **Optional: email.** Ask whether anyone wants sha to use their Gmail. If so, follow "Connecting email"
   below; if not, skip it.

Updates then come by themselves (SPEC §3.9): sha matches its gateway's release. The gateway says which release
it runs each time sha connects; when that is newer, sha fetches that release from GitHub, checks its signature
with the keys of the release it runs, and installs it when nobody is using it. It never goes back to an older
release. `sha status` shows both releases, and `sha update` matches the gateway now (`sha update <N>`: that one).
While the two releases differ (both numbered), sha is in **wrong-version mode**: it stays connected and serves
nothing (no chat, no tasks, no scheduled checks); the app shows both releases, how the update stands and
`sha update`. Pairing still works, and devices can be listed and revoked. `sha status` (`mode` line) and
`sha doctor` say so. It ends by itself when the releases match: after the update, or, when sha is the newer
one, once the gateway is updated. A hot-staging computer or gateway is never in it.

**Development (hot-staging)** is different: a source checkout (`git clone`), run with `uv run sha …` under the
developer's own login, updated by pulling and `sha install --when-idle`; `loginctl enable-linger $USER` keeps
it running when they're logged out. Don't set that up for someone who just wants to use sha.

While setting up, never read, print or send the user's email, memories or chats, never press Approve on
their behalf, and don't change the sandboxing in `deploy/quadlet/` to make something work: fix the cause.
`sha logs <service>` and `sha doctor` are the place to start when something fails.


## Connecting email

sha reads and writes Gmail, Calendar and Drive through Google's API, per person: each person signs in to their
own account, and their tasks only ever reach it. Every email, event or file change it makes is shown on a card
and happens only once they approve it. Other providers (Outlook, Fastmail, IMAP) aren't supported.

Google needs an OAuth client, an "app" registered in Google Cloud. Each household makes its own once. It's
free and takes about 15 minutes. The user does it in their browser; you guide them, one step at a time. The
console's wording changes now and then, so go by meaning, not exact labels.

**A. Make the household's Google app (once).** Any Google account can own it, for example the person
setting up. Everyone in the household can then connect their own Gmail through it.
1. Open https://console.cloud.google.com, accept the terms if asked, and create a project, for example "sha".
   No billing is needed.
2. Enable three APIs: APIs & Services → Library → "Gmail API", "Google Calendar API", "Google Drive API" →
   Enable each.
3. Google Auth Platform (or "OAuth consent screen"):
   - **Branding**: app name "sha", a support email and a developer contact email (theirs).
   - **Audience**: choose "External". Then press **Publish app**, so the status reads "In production". This
     matters: in "Testing", Google ends every sign-in after 7 days. Published, the app stays "unverified".
     That's fine for a household; it allows up to 100 people.
     A Google Workspace account (a company or school domain) can choose "Internal" instead, if everyone
     is in that domain. Its admin may have to allow the app.
   - **Data access**: Add or remove scopes. Paste these six, add them, then Save. Don't add others.
     `https://www.googleapis.com/auth/gmail.readonly`, `…/auth/gmail.compose`, `…/auth/gmail.modify`,
     `…/auth/calendar.events`, `…/auth/calendar.calendarlist.readonly`, `…/auth/drive`
     (each starting `https://www.googleapis.com`).
4. **Clients**: Create client → application type **Desktop app** (not "Web application") → any name →
   Create → **Download JSON**. The file is named like `client_secret_….json`.

**B. Give it to sha (once).** `sha mail setup --client <path to the downloaded JSON>`. It stores the
client encrypted on this computer. Then have the user delete the downloaded file. Don't open, print or
commit it.

**C. Connect each person.** Each person does this themselves, at this computer if possible:
- Ask them what sha may use: **Gmail** (read, draft and send, archive and label), **Calendar** (see and
  change events), **Drive** (files, Docs and Sheets). Any of the three, or all; sha copes with what it's
  given and says so when asked for something it wasn't.
- Have the user run it in their own terminal: `sha mail connect <person> --services gmail,calendar,drive`
  (only what they chose) `[--email them@gmail.com]`. In Claude Code that's `! uv run sha mail connect
  <person> --services …`. It prints a Google sign-in link and waits.
- They open the link, pick their Google account and sign in.
- Google warns "Google hasn't verified this app". That's expected: it's the household's own app. Advanced →
  Go to sha (unsafe).
- They tick the boxes for what they chose (they may untick any) and press Continue. sha keeps what Google
  actually granted, and prints what it may do and what wasn't given.
- In a browser on this computer, the page then says "Done" and the command finishes.
- Signing in on another device (a phone) is fine too: the last page won't load. They copy that page's
  address (it starts with `http://127.0.0.1`) and paste it into **the terminal** running the command. Never
  into the chat with you.
- `sha mail status` shows each person's connected address and what it was given. To add a service later,
  connect again with it in `--services` (the address's permissions are replaced by the new ones).

**D. Check it works.** The person asks sha in the app, for example "what's my latest email about?".
Don't test it by reading their mail yourself.

**When something goes wrong**
- "Access blocked" or `access_denied` at sign-in: the app is still in Testing (publish it), or a Workspace
  admin blocks it.
- "No permission was given": every box was left unticked. Run connect again and tick at least one.
- sha says it wasn't allowed to do something (send, change the calendar, use Drive): that permission wasn't
  given. Connect again with it in `--services` if the person wants it.
- "didn't return a long-lived token": remove "sha" at https://myaccount.google.com/permissions and
  connect again.
- `redirect_uri_mismatch`, or setup says the file "isn't a Desktop app client": the client was made as
  another type. Make a Desktop app client (step A4) and run setup again.
- Later, sha says email isn't connected for someone who had connected: Google ended the sign-in. That
  happens after a password change, when the person removed the app, or after 6 months unused. Run
  `sha mail connect <person>` again.
- To stop: `sha mail disconnect <person>`. It revokes sha's access at Google and deletes the token.

Never ask for, type or see anyone's Google password or 2-Step code, or the address Google redirects to.
Never read, search or send their email to check the setup.
