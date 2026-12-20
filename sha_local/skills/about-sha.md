---
name: about-sha
description: sha itself: how it works, privacy, remote models, every setting, the computer popup, the best set-up for this computer's hardware, links into the app. For what it can do, read help.
side: topic
---
# About sha

Each step in the app: a Markdown link to its place, target `#sha/` and the place's name from Places at the end. A link only opens and points. Settings change only by the user's hand: never say a setting was changed.

## How sha works

- sha runs on the household's computer. The model, the tools, the Google sign-ins and the history stay there.
- The app reaches the computer end-to-end encrypted, through a gateway. The gateway can't read messages and keeps none; it sees when a device connects and the size of each message.
- Each device keeps an encrypted copy of the last 5 days (1 day if history is kept 1 day). Older messages load from the computer.
- Each person is an account: own topics, memory and Google accounts. A device joins only by the QR code of `sha pair <name>` on the computer.
- Topic: one subject, numbered, with its own chat and many requests. Type in the open one; with all collapsed, a message starts a new one. The mark on a topic's line is the user's own, on all their devices.
- "stop" (or "cancel") stops the topic's run. "help" lists what sha does and links the source.
- The Assistant answers in the topic and sends missions to three agents: Web agent (searches, pages, forms, bookings), Private reader (reads email, WhatsApp, Drive, calendar), Private writer (sends and changes them). Agents don't see the topic or each other; they return results to the Assistant.
- Online: searches and web pages. Gmail, Calendar and Drive: through Google's API, each person's own account only.
- Memory: what sha learned about the user, in the [Memory pane](#sha/memory). Clear there.
- Prompt: [Personality](#sha/prompt/personality) and [Writing style](#sha/prompt/writing-style) go with every request, scheduled run and scheduled check; [Topics only](#sha/prompt/topics-only) with requests and scheduled runs; [Wakeups only](#sha/prompt/wakeups-only) with scheduled checks. 2,000 characters each; agents get none.

## Remote models and privacy

- Default: all four agents on Local; nothing the model reads leaves the computer.
- Any agent can use a remote model instead ([Remote models](#sha/settings/model/remote)). The only provider is Privatemode; needs a Privatemode key.
- An agent on a remote model sends Privatemode all it reads: its prompt, its tools' results, its images.
  - Assistant: the user's messages, the topic, the Prompt texts, memory it searches, and every agent's results, also the Private reader's.
  - Web agent: its missions, search results, pages, screenshots.
  - Private reader: its missions and the emails, WhatsApp messages, Drive files and events it reads.
  - Private writer: its missions and what it sends or changes.
- Never sent: the Privatemode key goes only to the Privatemode proxy on the computer; Google sign-ins, the browser's sign-ins and the history stay; an agent on Local sends nothing itself.
- Why Privatemode is safer than a plain cloud model: requests leave only through the Privatemode proxy, a container on the computer. The proxy checks by remote attestation that it talks to Privatemode's verified confidential-computing deployment, and encrypts each request to it. If the check fails, the run ends: "the provider cannot be verified". No other way out, no fallback to another model.
- Trust that remains: Privatemode's deployment and its attestation, the hardware it runs on, the proxy image (pinned by its digest), and whoever holds the key. That the deployment keeps and reads nothing is Privatemode's claim.
- The popup shows "Remote: Privatemode" while any agent is remote. Settings shows "Everything the <agent> reads goes to Privatemode." when an agent moves to it.
- A remote request fails, never retries: key refused, no credit, rate limited, cannot be verified, down, or unreachable. Fix: the key, or that agent back to Local.

## Settings

Changes to the model, Read images in RAM, Prompt cache and Requests at once wait until sha is idle ("Changes when sha is idle."), reload the model; the first reply after is slower. They are shared by the household.

- [Appearance](#sha/settings/appearance): Theme (Auto, Light, Dark), Text size (chat only), Colour.
- [This device](#sha/settings/device): [Notifications](#sha/settings/device/notifications) (shows only "New message from sha"), [Send with Enter](#sha/settings/device/enter) (Shift+Enter: new line), [Links](#sha/settings/device/links) (installed phone app only: open links in the app or the phone's browser).
- [History](#sha/settings/history): Keep history (Forever, 1 year, 3 months, 1 month, 1 week, 1 day; shorter deletes older now). Clear chat history deletes every topic; scheduled checks stop; sign-ins stay.
- [Accounts](#sha/settings/accounts): connected Google accounts, Disconnect. [Google account → Add](#sha/settings/accounts/google): Gmail, Calendar, Drive, each optional. Needs the household's Google app set up once on the computer (`sha mail setup`).
- [Model](#sha/settings/model): the local models. Use, Download, Cancel.
  - Qwen4 35B: most capable, slow. 16 GB VRAM, 16 GB RAM, 26 GB disk. Its 11.5 GB n-gram table stays in RAM (popup: N-grams).
  - Bonsai 2.5 27B: recommended. 12 GB VRAM, faster with 16 GB; 16 GB RAM, 8 GB disk.
  - Bonsai 2 9B: small. 8 GB VRAM, 8 GB RAM, 3 GB disk.
  - "May be slow on this computer" / "Probably won't fit this computer": the computer's own guess; any model can be tried, one that fails to load falls back.
- [Read images in RAM](#sha/settings/model/vision): the image reader leaves VRAM (0.6 GB for the 9B, 0.9 GB for the others). Images read slower.
- [Prompt cache](#sha/settings/model/cache): RAM that keeps each person's prompt, from 0 GB up to the RAM less 5 GB (that top is 2 GB at least, 16 GB at most). Larger: fewer long waits before a reply. Too large: the system runs out of RAM and stops the model. Model stops or crashes: lower it.
- [Requests at once](#sha/settings/model/requests): 1–10, default 1. How many requests the local model serves together, and browser tabs per person. Each holds its own 128k context in VRAM: about 1.2 GB for the 9B, 2.45 GB for the 27B, about 3.3 GB for Qwen4 (one 16 GB card; the popup's Context VRAM is this computer's truth). Too many: layers move to RAM, replies slow.
- [Subagents step limit](#sha/settings/model/steps): 5–20, default 5. Steps of each subagent (web agent, private reader, private writer, delegate, list item), local or remote; not the Assistant's own. More: longer tasks, longer waits.
- [Remote models](#sha/settings/model/remote): On while any agent uses one.
  - [Privatemode key](#sha/settings/model/remote/key): Save, Replace, Remove. Kept encrypted on the computer; the app never shows it.
  - [Assistant](#sha/settings/model/remote/assistant), [Web agent](#sha/settings/model/remote/web), [Private reader](#sha/settings/model/remote/reader), [Private writer](#sha/settings/model/remote/writer): Local or a remote model. GLM-5.3 and gpt-oss-120b take no images (a web agent on one gets no screenshots); GLM-5.3-Flash does.
  - [Context size](#sha/settings/model/remote/context): remote agents only, 32k to the model's window, default 128k. Larger: longer topics, each step costs more. Local is always 128k.
- [Devices](#sha/settings/devices): this person's devices, last seen. Remove one; Unpair this one. New device: `sha pair <name>` on the computer.
- [Computer](#sha/settings/computer): its name and fingerprint; the fingerprint matches `sha status` on the computer.

## The computer popup

[Computer popup](#sha/computer): tap or hover the "sha" wordmark, top left.
- First lines: computer name and state (online, working, offline, connecting), "End-to-end encrypted", "Remote: Privatemode" while an agent is remote.
- [Load](#sha/computer/load): CPU and GPU use, with temperature.
- [Temperature](#sha/computer/temperature): CPU and GPU, last 10 days, one bar per hour from its lowest to highest, a dot at its average, 20–100 °C, a dotted line at each midnight. Label: lowest, now, highest.
- [Memory](#sha/computer/memory): VRAM and RAM in use of total.
- [Model](#sha/computer/model): the local model's preset, then:
  - [Layers in RAM](#sha/computer/layers) "N of M": 0 = the whole model on the graphics card. Above 0 (warning colour): part runs from RAM, replies get much slower. Layers: 9B 33, 27B 65, Qwen4 42.
  - Slots in use: requests running of Requests at once.
  - Layers VRAM: the model's weights on the card.
  - Context VRAM: the contexts of all requests at once.
  - Compute VRAM: working memory of the model.
  - Other VRAM: VRAM in use beyond the three above: other programs, the screen, parts the rows don't name.
- Remote model sections: provider and model, window, agents, tokens in, cached, out.
- No agent on Local: the local model is unloaded; no GPU, VRAM or Model rows.

## Best set-up for this computer

computer_state gives the popup's numbers and the model settings. Ask if privacy or speed matters more. Then one of these, each step a link.

### Fully local (most private)
- Aim: the most capable model the card holds whole, with the wanted Requests at once: Layers in RAM 0.
- Pick by VRAM: 16 GB: Qwen4 35B or Bonsai 2.5 27B; 12 GB: Bonsai 2.5 27B; 8 GB: Bonsai 2 9B.
- After each change, when sha is idle: read Layers in RAM. Above 0, in order: [Requests at once](#sha/settings/model/requests) down by one; [Read images in RAM](#sha/settings/model/vision) On; the next smaller [model](#sha/settings/model).
- Measured on one 16 GB card: Bonsai 2 9B 8 requests at once fit whole, 9 put 4 of 33 layers in RAM.

### Fastest (the developer's recommendation; less private)
- Heavy agents on a Privatemode model, the rest on Bonsai 2 9B with many Requests at once.
- Why fast: a remote request takes no local slot and waits for none; they run in parallel. The 9B's context is small (about 1.2 GB per request), so many fit.
- Steps: [Privatemode key](#sha/settings/model/remote/key); chosen agents to a remote model; [Bonsai 2 9B](#sha/settings/model) Use; [Requests at once](#sha/settings/model/requests) up while Layers in RAM stays 0.
- Cost: each remote agent's reading goes to Privatemode (see Remote models and privacy). Remote Assistant: the whole topic, Private reader results too. Private reader and Private writer on Local keep email, WhatsApp, Drive and calendar on the computer unless the Assistant is remote.

### Diagnose
- Slow replies, Layers in RAM above 0: model plus Requests at once too big for the VRAM. Fewer requests at once, Read images in RAM On, or a smaller model.
- Slow replies, Layers in RAM 0, Slots in use full: requests wait for a slot. More Requests at once if VRAM allows, or remote agents.
- Model stops or crashes: lower [Prompt cache](#sha/settings/model/cache), check RAM in [Memory](#sha/computer/memory).
- High highs in [Temperature](#sha/computer/temperature): the computer's cooling.
- Remote failure reason in a topic: the key, the Privatemode account, or back to Local.

## Places

- browser: Browser panel, sha's browser; sign in to sites, see what sha does.
- computer: the computer popup, pinned.
- computer/layers: its Layers in RAM row.
- computer/load: its Load section.
- computer/memory: its Memory section.
- computer/model: its Model section.
- computer/temperature: its Temperature charts.
- feedback: Feedback, a problem report the user reads before sending. Hidden: opens the menu.
- memory: Memory pane.
- prompt: Prompt pane.
- prompt/personality: Personality text.
- prompt/topics-only: Topics only text.
- prompt/wakeups-only: Wakeups only text.
- prompt/writing-style: Writing style text.
- security: Security pane.
- security/actions: its Actions section.
- security/browser: Browser: sites sha's browser remembers, Forget, Clear.
- security/people: its People section.
- security/websites: its Websites section.
- settings: Settings.
- settings/accounts: Accounts.
- settings/accounts/google: Google account, Add.
- settings/appearance: Appearance.
- settings/computer: Computer: name, fingerprint.
- settings/device: This device.
- settings/device/enter: Send with Enter.
- settings/device/links: Links (installed phone app only; else This device).
- settings/device/notifications: Notifications.
- settings/devices: Devices.
- settings/history: History.
- settings/model: Model, opened: the local models.
- settings/model/cache: Prompt cache.
- settings/model/remote: Remote models, opened.
- settings/model/remote/assistant: Assistant's model.
- settings/model/remote/context: Context size.
- settings/model/remote/key: Privatemode key.
- settings/model/remote/reader: Private reader's model.
- settings/model/remote/web: Web agent's model.
- settings/model/remote/writer: Private writer's model.
- settings/model/requests: Requests at once.
- settings/model/steps: Subagents step limit.
- settings/model/vision: Read images in RAM.
