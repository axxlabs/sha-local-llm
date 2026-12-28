# Setting up sha for a user

This repo is meant to be installed on the user's own computer by a coding agent working with them. If that's
your job, follow these steps in order. Run each command, read its output and fix what it reports before going
on. People usually arrive from https://axxlabs.ai/sha/install.md, which gets and verifies the newest release
first; if you came straight here, do that page's steps 1–3 before these.

A **release install** runs as its own system user, `sha`, so nothing else running under the person's login can
read sha's data. `/usr/local/bin/sha` runs each command as `sha` through `sudo`, so the person
types their password for it. Commands that need `sudo` for anything else are shown to the person to run
themselves; never run `sudo` with a password you were given.

Ask the user, don't guess:
- which gateway and app. **Offer the ones Axxlabs hosts** (the defaults of `sha init`): no server to run, and
  safe to use because messages are end-to-end encrypted between the person's devices and this computer, so the
  gateway can't read anything they send and keeps none of it. Say that plainly, and don't overstate it: it does
  see that a device is connected, when, and how big each message is. Don't name a price: none is set. The
  alternative is hosting both (sha-gateway's README: a small server, a domain and TLS; and sha-app). Let the
  user choose;
- with the hosted ones, which updates: the default (as they come, sometimes several a day) or **stable** (about
  once a week): `--gateway wss://stable.gateway.sha.axxlabs.ai/v1/tunnel --app https://stable.app.sha.axxlabs.ai`,
  fingerprint in the TXT record `_sha-gateway-stable.axxlabs.ai`. Stable starts from the release its gateway runs
  (`version` at https://stable.gateway.sha.axxlabs.ai/.well-known/sha-gateway.json), not the newest: a newer
  install serves nothing until stable reaches it;
- the household's name and timezone;
- where the model files may go (~3 GB), if not in sha's own folder (`/var/lib/sha/sha-models`), and whether
  they're already downloaded somewhere;
- updates: keep sha on the same release as its gateway by itself, when nobody is using sha (`auto`,
  suggested), or only when someone runs `sha update` (`off`).

Steps:
1. **Check the machine.** `uv run sha preflight` from the release folder. Its `model` line names the local model
   (a 16 GB card and 16 GB RAM). No line may be `FAIL`; each says what to install. A `warn` about the
   card or the RAM means the model may be slow: Requests at once in the app's Settings can go lower. Installing packages or generating the GPU's CDI spec needs `sudo`: show the person the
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
4. **Model.** `sha models download` (~3 GB; tell the user it takes a while). The user also needs a Privatemode
   API key (https://www.privatemode.ai): they add it in the app, Settings → Model, after pairing. Without it sha
   doesn't answer.
5. **Install and start.** `sha install`, then `sha start`. `sha doctor` must show every line `ok`;
   `sha status` must show the services `active` and the tunnel `connected`.
6. **Pair each person's devices.** `sha pair <name>` (e.g. `sha pair Ana`) shows a QR code; the person scans
   it with their phone (or opens the link on their laptop) and taps "Pair". Each person is their own account
   with their own chats; run it again with the same name for each extra device. The link holds the pairing
   secret: show it only to that person, never paste it anywhere else.
7. **Optional: email.** Ask whether anyone wants sha to use their Gmail. If so, follow "Connecting email"
   below; if not, skip it.

**On a Mac** (Apple silicon, not tested yet): the same steps, with `sudo deploy/macos/setup-sha-user.sh` in step 2.
`sha preflight` lists what to install (Podman, the Xcode command line tools, uv). There is no CDI step.
`sha install` makes a Podman machine named `sha` and downloads the model server builds.

Updates then come by themselves: sha matches its gateway's release. The gateway says which release
it runs each time sha connects; when that is newer, sha fetches that release from GitHub, checks its signature
with the keys of the release it runs, and installs it when nobody is using it. It never goes back to an older
release. `sha status` shows both releases, and `sha update` matches the gateway now (`sha update <N>`: that one).
While the two releases differ (both numbered), sha is in **wrong-version mode**: it stays connected and serves
nothing (no chat, no tasks, no scheduled checks); the app shows both releases, how the update stands and
`sha update`. Pairing still works, and devices can be listed and revoked. `sha status` (`mode` line) and
`sha doctor` say so. It ends by itself when the releases match: after the update, or, when sha is the newer
one, once the gateway is updated. A hot-staging computer or gateway is never in it.

While setting up, never read, print or send the user's email or chats, never press Approve on
their behalf, and don't change the sandboxing in `deploy/quadlet/` to make something work: fix the cause.
`sha logs <service>` and `sha doctor` are the place to start when something fails.

# Connecting email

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

# Changing this repo

`deploy/sha-key`, `deploy/sha-key.service` and `deploy/setup-key.sh` (on a Mac `deploy/macos/sha-key`,
`deploy/macos/sha-key.swift` and `deploy/macos/setup-key.sh`) are the root side: any edit to them, even
a comment, blocks the next release until `SETUP_VERSION` and `ROOT_SETUP` go up, and then every computer waits
for a person to run `sudo deploy/setup-key.sh`. Leave them alone unless the root side really changes.
