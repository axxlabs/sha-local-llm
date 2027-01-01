# sha-local-llm

**sha, a self-hosted assistant.** It runs on your own computer, and you talk to it from the
[sha app](https://github.com/axxlabs/sha-app) on your phone or laptop. Every message is **end-to-end
encrypted** between your device and your computer (hybrid post-quantum pairing, then a Double Ratchet). The
model, your mail tokens and your conversation history stay on your computer. Before anything leaves with your
words or data in it (typing into a website, an email), it shows you a card with the exact content: Approve or
Decline.

What it does: searches and reads the web (citing pages), uses websites in its own browser (bookings, forms,
screenshots sent to your chat), signs in to sites when you want (you type your password on a card; the model
never sees it) and stays signed in: each person's browser remembers cookies and site data like their own does,
encrypted on this computer, until they forget a site or clear it in Security. When a site still asks "are you
human?", you tap the check on a card. It reads and writes your Gmail, reads photos you send
(receipts, tickets), reminds you, runs tasks on a schedule and watches for changes (quiet until there's news).
Each person in the household has their own account, browser and mail.

<p>
<img src="docs/browser.png" alt="sha's browser, watched from the app" width="240">
<img src="docs/computer.png" alt="The computer's load, memory and model, in the app" width="240">
</p>

This repo is the part that runs on your computer. Messages reach it through an
[sha gateway](https://github.com/axxlabs/sha-gateway): the one Axxlabs hosts, or your own. Messages are
end-to-end encrypted between your phone and your computer, so the gateway can't read your messages and keeps
none of them. A problem report is the one thing its operator can read: you see it first, and it goes only if you
send it. Website: https://axxlabs.ai/sha/

## Install with a coding agent (easiest)

Open Claude Code (or another coding agent that can run commands) on the computer that will run sha and say:

> Install sha for me by following https://axxlabs.ai/sha/install.md. Release key SHA256:F41dLsvHV1NKZN2+kLP28s3zus0xfH7JUA3ZpLfOnVg

The release key's fingerprint is `SHA256:F41dLsvHV1NKZN2+kLP28s3zus0xfH7JUA3ZpLfOnVg` (backup `SHA256:H9N+gXkJoi0OlqDYRm+7/A2ERZx4lvxnWjQRLJ51X3Q`).
The agent shows the key that signed the release; compare it with this one.

It gets the newest release and checks its signature, checks your machine, asks you a few questions (which
gateway, your household's name and timezone, automatic updates), downloads the model and sets everything up.
sha runs as its own `sha` user, so nothing else running under your login can read its data, and it updates
itself to new releases when nobody's using it (`sha update` does it now). It offers the gateway Axxlabs hosts (it
can't read your messages: they're end-to-end encrypted) or one you host yourself.

## What you need

- Linux with systemd 255 or later (Fedora, Debian 13, Ubuntu 24.04 and later, DGX OS). Tested on Fedora 44.
- An NVIDIA GPU with 8 GB of VRAM, the NVIDIA driver and the NVIDIA Container Toolkit (CDI)
- 16 GB of RAM or more; 2 GB of disk for the model
- A [Privatemode](https://www.privatemode.ai) API key: the assistant and the web agents run on Privatemode, the reader on a small local model
- A TPM 2.0 is used when there is one, to seal the keys to this computer (without one they're sealed to the host
  key only)

The packages:

| | Fedora | Debian / Ubuntu |
|---|---|---|
| Containers | `sudo dnf install podman` | `sudo apt install podman` |
| TPM sealing (systemd-creds) | `sudo dnf install tpm2-tss` | `sudo apt install libtss2-esys-3.0.2-0t64 libtss2-rc0t64 libtss2-mu-4.0.1-0t64` |
| Download and build tools | `sudo dnf install git curl` | `sudo apt install git curl` |
| uv (runs sha) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | the same |
| NVIDIA Container Toolkit | [NVIDIA's guide](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html), then `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml` | the same |

`sha doctor` checks what's missing and says how to fix it.

## Install

```sh
uv tool install .                     # or: uv run sha …  from this folder
sha init --gateway wss://<gateway>/v1/tunnel   # pins the gateway's key; check the fingerprint
sha models download                   # the reader's model
sha install                           # builds the agent image, installs the systemd units
sha start
sha pair Ana                          # shows a QR code: scan it with Ana's phone to pair it
```

`sha status`, `sha logs`, `sha accounts`, `sha devices <name>`, `sha revoke <name> <device>`,
`sha doctor` and `sha --help` for the rest.
To keep it running while you're logged out: `loginctl enable-linger $USER`.

## How it runs

| Container | What | Network |
|---|---|---|
| `sha-llm` | llama.cpp: the reader's model, sha reader 2B ([MODEL-NOTICE.md](MODEL-NOTICE.md)) | internal only: no internet, no LAN |
| `sha-browser-<person>` | one for each person, started at that person's first use: Playwright MCP, Chromium in a virtual display (Xvfb) with your household's language and timezone, so sites see an ordinary browser; the person's own profile (cookies, site data, everything a site stores) in an encrypted folder of its own (gocryptfs, with a key of its own, from sha's data key). It holds nothing of anyone else, so a page that breaks out of Chromium finds one person's browser; the agent reaches it by a socket that is in no browser container | the browser's own, no way out but `sha-browser-proxy`; it listens on no address of it |
| `sha-browser-proxy` | the browser's only way out: resolves each name and connects only to public internet addresses; a home-network address a person added (Settings → Security → Home network: an IP address, with a port to allow only that port; `.local` names don't resolve here) opens only as a tab's own page, in a browser context of its own that reaches that device and nothing else, and only from that person's browser container, so no other page and no other person's browser can send it a request; its sign-in (cookies and the page's local storage) is kept encrypted with the person's account and put back only into that device's context, never with incognito; never the rest of the LAN, this computer, another container or your household's own address on the internet | the browser's and internet |
| `sha-agent` | this repo: agent loop, tools, policy, approvals, end-to-end encryption, tunnel | all |
| `sha-privatemode` | [Privatemode](https://www.privatemode.ai) proxy, only while a Privatemode key is set (Settings → Main Models): verifies Privatemode's enclaves by remote attestation and encrypts each remote model request to them | internet, shared with the agent only |
| `sha-stt` | [whisper.cpp](https://github.com/ggml-org/whisper.cpp): speech to text, only while the Audio Model is on (Settings → Extra Models); it takes memory of the graphics card, so fewer requests run at once ([MODEL-NOTICE.md](MODEL-NOTICE.md)) | internal only: no internet, no LAN |
| `sha-tts` | [Piper](https://github.com/OHF-Voice/piper1-gpl): text to speech, only while the Audio Model is on; a program of its own (GPL-3.0-or-later) that the install builds from its pinned release, no graphics card | internal only: no internet, no LAN |

All are rootless Podman containers managed by systemd Quadlet units (`deploy/quadlet/`), with capabilities
dropped and read-only file systems where the image allows. Your data lives in `~/.local/share/sha/`;
the configuration in `~/.config/sha/config.toml`.

## Email (Gmail)

Each person can connect their own Gmail. sha then searches and reads it (whole conversations and attachments
too), and writes, replies, forwards (with Bcc and attachments from email or Drive) and manages drafts;
every email is shown to them in full and goes only when they approve. After a task has read mail,
every web search and page address in that task is shown first too, so a message can't steer sha into sending
their data somewhere. sha can also archive, label, mark and untrash emails, rename or delete labels, and find, read and organise files in Google Drive,
each change shown first. sha can also show who has access to a file, a folder or a shared drive, and give, change or remove one person's access: always on a card, whatever the trust. Nothing deletes mail (other than a draft) or files for good, shares a file by link or with a domain, or changes mailbox settings. The
token is kept encrypted in that person's folder.

Setting it up takes about 15 minutes, once per household, on the computer:

1. **Make the household's Google app** at https://console.cloud.google.com (free, any Google account):
   - create a project and enable the **Gmail API**, the **Google Calendar API**, the **Google Drive API**, the
     **Google Docs API** and the **Google Sheets API** (APIs & Services → Library);
   - under Google Auth Platform: **Branding** (app name "sha", your email), **Audience** "External", then
     **Publish app** so it reads "In production" (in "Testing", Google ends every sign-in after 7 days; it stays
     "unverified", which is fine for a household of up to 100 people);
   - **Data access** (optional: Google uses it only to review apps; sha asks for these when someone connects): the scopes `https://www.googleapis.com/auth/gmail.readonly`,
     `https://www.googleapis.com/auth/gmail.compose`, `https://www.googleapis.com/auth/gmail.modify`,
     `https://www.googleapis.com/auth/calendar.events`,
     `https://www.googleapis.com/auth/calendar.calendarlist.readonly` and `https://www.googleapis.com/auth/drive`;
   - **Clients**: create a client of type **Desktop app** and download its JSON file.
2. `sha mail setup --client ~/Downloads/client_secret_….json` (it's stored encrypted; delete the download).
3. Each person connects in the app: Settings → Accounts → Add, with only what they want sha to use
   ticked (default: all three); on a phone, the last page won't load: copy its address into the app. Or on the
   computer: `sha mail connect <person> --services gmail,calendar,drive` (on a phone, paste the last page's
   address into the terminal). They sign in with Google; past "Google hasn't
   verified this app" (Advanced → Go to sha), they tick the boxes for what they chose, and may untick any:
   sha keeps what Google granted and says so when asked for something it wasn't. Connecting again with other
   services replaces that address's permissions. Connect again with another Google account to add a second one for the same person: sha searches
   all of them, and the email card shows which address it sends from. It can also send from a Gmail "Send mail as"
   address the account has verified. `sha mail status` shows who's connected;
   `sha mail disconnect <person> [--email <address>]` revokes one (or all).

If sha later says email isn't connected for someone who had connected (after a password change, removing
the app in their Google account, or six months unused), they connect again.

## Encryption at rest

The data folder is encrypted at rest (ChaCha20-Poly1305, a key per file) under one data key that
`systemd-creds`, run by root, seals to this computer's TPM and host key (`/etc/sha/<account>/data-key.cred`). At boot,
`sha-key.service` unseals it into memory (`/run/sha/<account>/data-key`), readable only by the account that runs sha, and
the agent's container mounts it read-only. `deploy/setup-key.sh` installs that service and the root-owned helper
it runs (`setup-sha-user.sh` does this for a release install). A copied folder, a backup or a stolen disk
can't be read without this computer, or without the recovery code `sha init` shows once. It doesn't hide data
from whoever controls the running computer: the agent needs plaintext to work. Full-disk encryption (LUKS) is
still recommended; `sha doctor` warns without it. `sha recovery-key --show` shows the code again;
`sha restore` (code on stdin) seals it to a new computer.

Each person's browser profile is a real browser profile (so every site keeps what it stores, WhatsApp Web's keys
included), in a gocryptfs folder of its own inside the data folder (`browser-profiles/<person's id>`) that the
person's browser container mounts itself: the decrypted files never exist on the host, nor in another person's
container. Each folder's password is derived from the profiles' key, which is derived from the data key and sealed
the same way (`profiles-key.cred`), so the recovery code covers them too; a browser container gets only its own
person's password. An install that kept every profile in one folder (`browser-profiles.enc`) has them copied into
their own folders by the first `sha install` of this version, and the old folder deleted once every copy is in
place.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
```

For an end-to-end run on one machine: start a development gateway from sha-gateway (`scripts/dev.sh`) and the
app's dev server from sha-app (`npm run dev`), then
`sudo deploy/setup-key.sh` (once: the key helper, for your own login),
`sha init --gateway unix:$XDG_RUNTIME_DIR/sha-gateway/gateway.sock --app http://127.0.0.1:5173`, install, and
`sha pair <name>`: open the printed link in a browser on this machine.

The end-to-end encryption (`sha_local/e2e/`) implements the same protocol as sha-app's `src/crypto.ts`.

## Licence

Copyright (C) 2026 Axxlabs Limited. PolyForm Noncommercial License 1.0.0: see `LICENSE`. Free for personal use.
Commercial use needs a licence: hello@axxlabs.ai.
The reader's model file has the same licence, and its original is Apache-2.0: see `MODEL-NOTICE.md`.
