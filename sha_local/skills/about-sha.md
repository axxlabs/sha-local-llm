---
name: about-sha
description: Facts about sha itself, which are how sha works, privacy, remote models, every setting, the computer popup, the best set-up for the hardware of this computer, and links into the app. For what sha can do, read help.
side: topic
---
# About sha

Write each step in the app as a Markdown link to the place of the step. The target of the link is `#sha/` followed by the name of the place from the Places list at the end of this text. A link only opens a place and points at the place. Only the user changes a setting. Never say that a setting was changed.

## How sha works

- sha runs on the computer of the household. The model, the tools, the Google sign-ins and the history stay on that computer.
- The app reaches the computer through a gateway, with end-to-end encryption. The gateway cannot read messages and keeps no message. The gateway sees when a device connects and the size of each message.
- Each device keeps an encrypted copy of the last 5 days. When history is kept 1 day, the copy holds 1 day. Older messages load from the computer.
- Each user is an account with its own topics, memory and Google accounts. A device joins only by the QR code of `sha pair <name>` on the computer.
- A topic is one subject. A topic has a number, its own chat and many requests. The user types in the open topic. When all topics are collapsed, a message starts a new topic. The mark on the line of a topic belongs to the user and is on all devices of that user.
- The message "stop" or "cancel" stops the run of the topic. The message "help" lists what sha does and links the source.
- sha has three agents. The assistant answers in the topic. The assistant plans, asks the user and writes. The assistant reads, sends and changes in email, WhatsApp, Drive and calendar. The web agent does the web work that the assistant gives, which is searches, pages, forms and bookings. The web agent has only web tools and never sees the accounts or the topic. The reader reads each search, page, email, chat, file and event that the other two agents call for, and writes what was asked. The reader has no tools and sees nothing of the topic.
- sha goes online for searches and web pages. sha reaches Gmail, Calendar and Drive through the API of Google. For each user, sha reaches only the own account of that user.
- The memory holds what sha learned about the user. The [Memory pane](#sha/memory) shows the memory. The user clears the memory in the Memory pane.
- The [Personality](#sha/prompt/personality) text and the [Writing style](#sha/prompt/writing-style) text go with every request, every scheduled run and every scheduled check. The [Topics only](#sha/prompt/topics-only) text goes with requests and scheduled runs. The [Wakeups only](#sha/prompt/wakeups-only) text goes with scheduled checks. Each Prompt text has a maximum of 2,000 characters. The web agent and the reader get no Prompt text.

## Remote models and privacy

- By default, all three agents are on Local. On Local, nothing that the model reads leaves the computer.
- [Remote models](#sha/settings/model/remote) puts an agent on a remote model instead of Local. The only provider is Privatemode. A remote model needs a Privatemode key.
- An agent on a remote model sends to Privatemode all that the agent reads.
- A remote assistant sends the messages of the user, the topic, the Prompt texts, the memory that the assistant searches, every report of the web agent, and every result of the reader on email, WhatsApp, Drive and calendar.
- A remote web agent sends the web work that the assistant gives, and every result of the reader on searches and pages.
- A remote reader sends what the other two agents ask of the reader, and each search result, page, screenshot, email, WhatsApp message, Drive file and event whole.
- The Privatemode key goes only to the Privatemode proxy on the computer. The Google sign-ins, the sign-ins of the browser and the history stay on the computer. An agent on Local sends nothing itself.
- Privatemode is safer than a plain cloud model for these reasons. Requests leave the computer only through the Privatemode proxy, which is a container on the computer. The proxy checks by remote attestation that the proxy talks to the verified confidential-computing deployment of Privatemode. The proxy encrypts each request to that deployment. If the check fails, the run ends with "the provider cannot be verified". Requests have no other way out and no fallback to another model.
- The trust that remains is in the deployment of Privatemode and its attestation, the hardware that the deployment runs on, the proxy image (pinned by its digest), and whoever holds the key. Privatemode claims that the deployment keeps nothing and reads nothing.
- The popup shows "Remote: Privatemode" while any agent is remote. When an agent moves to Privatemode, Settings shows "Everything the <agent> reads goes to Privatemode."
- A remote request that fails never retries. The failure reasons are key refused, no credit, rate limited, cannot be verified, down, and unreachable. The fix is the key, or that agent back on Local.

## Settings

Changes to the model, Read images in RAM, Prompt cache and Requests at once wait until sha is idle ("Changes when sha is idle."). These changes reload the model. The first answer after the reload is slower. The household shares these settings.

- [Appearance](#sha/settings/appearance) has Theme (Auto, Light, Dark), Text size (chat only) and Colour.
- [This device](#sha/settings/device) has [Notifications](#sha/settings/device/notifications), [Send with Enter](#sha/settings/device/enter) and [Links](#sha/settings/device/links). A notification shows only "New message from sha". With Send with Enter, Shift+Enter makes a new line. Links is in the installed phone app only, and sets whether links open in the app or in the browser of the phone.
- [History](#sha/settings/history) has Keep history (Forever, 1 year, 3 months, 1 month, 1 week, 1 day). A shorter Keep history deletes the older history immediately. Clear chat history deletes every topic and stops the scheduled checks. The sign-ins stay.
- [Accounts](#sha/settings/accounts) lists the connected Google accounts, each with Disconnect. [Google account → Add](#sha/settings/accounts/google) connects Gmail, Calendar and Drive, each optional. Add needs the Google app of the household, which is set up once on the computer with `sha mail setup`.
- [Model](#sha/settings/model) lists the local models, with Use, Download and Cancel.
- Qwen4 35B is the most capable model and is slow. Qwen4 35B needs 16 GB VRAM, 16 GB RAM and 26 GB disk. The 11.5 GB n-gram table of Qwen4 35B stays in RAM, and the popup shows the table as N-grams.
- Bonsai 2.5 27B is the recommended model. Bonsai 2.5 27B needs 12 GB VRAM and is faster with 16 GB. Bonsai 2.5 27B needs 16 GB RAM and 8 GB disk.
- Bonsai 2 9B is the small model. Bonsai 2 9B needs 8 GB VRAM, 8 GB RAM and 3 GB disk.
- "May be slow on this computer" and "Probably won't fit this computer" are the own guess of the computer. The user is free to try any model. A model that fails to load falls back.
- [Read images in RAM](#sha/settings/model/vision) moves the image reader out of VRAM (0.6 GB for the 9B, 0.9 GB for the other models). With Read images in RAM, images read slower.
- [Prompt cache](#sha/settings/model/cache) is RAM that keeps the prompt of each user. The range is 0 GB to the RAM less 5 GB, and that top is a minimum of 2 GB and a maximum of 16 GB. A larger Prompt cache gives fewer long waits before an answer. With a Prompt cache that is too large, the system runs out of RAM and stops the model. When the model stops or crashes, the fix is a lower Prompt cache.
- [Requests at once](#sha/settings/model/requests) is 1 to 10, default 1. Requests at once is how many requests the local model serves together, and how many web agents work side by side for each user. Each request holds its own 128k context in VRAM. The context takes about 1.2 GB for the 9B, 2.45 GB for the 27B and about 3.3 GB for Qwen4 (one 16 GB card). Context VRAM in the popup is the truth for this computer. With too many requests at once, layers move to RAM and answers slow down.
- [Remote models](#sha/settings/model/remote) is On while any agent uses a remote model.
- [Privatemode key](#sha/settings/model/remote/key) has Save, Replace and Remove. The computer keeps the key encrypted. The app never shows the key.
- [Assistant](#sha/settings/model/remote/assistant), Web agent and [Reader](#sha/settings/model/remote/reader) each take Local or a remote model. GLM-5.3 and gpt-oss-120b take no images, so a reader on one of these two models reads no screenshots. GLM-5.3-Flash takes images.
- [Context size](#sha/settings/model/remote/context) is for remote agents only. The range is 32k to the window of the model, default 128k. A larger Context size gives longer topics and makes each step cost more. Local is always 128k.
- [Devices](#sha/settings/devices) lists the devices of this user, each with last seen. The user removes one device there, or unpairs this device. A new device joins with `sha pair <name>` on the computer.
- [Computer](#sha/settings/computer) shows the name and the fingerprint of the computer. The fingerprint matches `sha status` on the computer.

## The computer popup

The [Computer popup](#sha/computer) opens when the user taps or hovers the "sha" wordmark at the top left.
- The first lines show the name and the state of the computer (online, working, offline, connecting), "End-to-end encrypted", and "Remote: Privatemode" while an agent is remote.
- [Load](#sha/computer/load) shows CPU use and GPU use, with temperature.
- [Temperature](#sha/computer/temperature) shows CPU and GPU for the last 10 days. Each hour is one bar from the lowest to the highest temperature of the hour, with a dot at the average. The scale is 20 °C to 100 °C, with a dotted line at each midnight. The label gives lowest, now and highest.
- [Memory](#sha/computer/memory) shows VRAM and RAM in use of the total.
- [Model](#sha/computer/model) shows the preset of the local model, then the lines from Layers in RAM to Other VRAM.
- [Layers in RAM](#sha/computer/layers) shows "N of M". At 0, the whole model is on the graphics card. Above 0, the line has the warning colour, part of the model runs from RAM, and answers get much slower. The layer counts are 33 for the 9B, 65 for the 27B and 42 for Qwen4.
- Slots in use is the requests that run, of Requests at once.
- Layers VRAM is the weights of the model on the card.
- Context VRAM is the contexts of all requests at once.
- Compute VRAM is the working memory of the model.
- Other VRAM is the VRAM in use beyond the three lines above, which is other programs, the screen, and parts that the lines above do not name.
- Each remote model section shows provider and model, window, agents, and tokens in, cached and out.
- When no agent is on Local, the local model is unloaded and the popup has no GPU, VRAM or Model lines.

## Best set-up for this computer

computer_state gives the numbers of the popup and the model settings. Ask the user whether privacy or speed matters more. Then give one of these set-ups, with each step as a link.

### Fully local (most private)
- The aim is the most capable model that the card holds whole with the wanted Requests at once, which is Layers in RAM 0.
- Pick the model by VRAM. With 16 GB, pick Qwen4 35B or Bonsai 2.5 27B. With 12 GB, pick Bonsai 2.5 27B. With 8 GB, pick Bonsai 2 9B.
- After each change, when sha is idle, read Layers in RAM. When Layers in RAM is above 0, the steps in order are [Requests at once](#sha/settings/model/requests) down by one, [Read images in RAM](#sha/settings/model/vision) On, and the next smaller [model](#sha/settings/model).
- Measured on one 16 GB card with Bonsai 2 9B, 8 requests at once fit whole, and 9 requests at once put 4 of 33 layers in RAM.

### Fastest (the developer's recommendation; less private)
- One or more agents are on a Privatemode model, and the other agents are on Bonsai 2 9B with many Requests at once.
- A remote request takes no local slot and waits for no local slot, so remote requests run in parallel. The context of the 9B is small (about 1.2 GB for each request), so many requests fit.
- The steps are [Privatemode key](#sha/settings/model/remote/key), then the chosen agents to a remote model, then [Bonsai 2 9B](#sha/settings/model) Use, then [Requests at once](#sha/settings/model/requests) up while Layers in RAM stays 0.
- The cost is that the reading of each remote agent goes to Privatemode (see Remote models and privacy). A remote assistant sends the whole topic, and also the reports of the web agent and the results of the reader. A remote web agent sends the web work and the results of the reader on pages. A reader on Local keeps pages, email, WhatsApp, Drive and calendar whole on the computer, but a remote assistant or a remote web agent still gets the results of that reader.

### Diagnose
- When answers are slow and Layers in RAM is above 0, the model plus Requests at once is too big for the VRAM. The fix is fewer requests at once, Read images in RAM On, or a smaller model.
- When answers are slow, Layers in RAM is 0 and Slots in use is full, requests wait for a slot. The fix is more Requests at once if the VRAM allows, or remote agents.
- When the model stops or crashes, the fix is a lower [Prompt cache](#sha/settings/model/cache) and a check of RAM in [Memory](#sha/computer/memory).
- When [Temperature](#sha/computer/temperature) shows high highs, the cause is the cooling of the computer.
- When a topic shows a remote failure reason, the fix is the key, the Privatemode account, or the agent back on Local.

## Places

- browser: the Browser panel, which is the browser of sha, where the user signs in to sites and sees what sha does.
- computer: the computer popup, pinned.
- computer/layers: the Layers in RAM line of the computer popup.
- computer/load: the Load section of the computer popup.
- computer/memory: the Memory section of the computer popup.
- computer/model: the Model section of the computer popup.
- computer/temperature: the Temperature charts of the computer popup.
- feedback: Feedback, a problem report that the user reads before sending. Hidden: opens the menu.
- memory: the Memory pane.
- prompt: the Prompt pane.
- prompt/personality: the Personality text.
- prompt/topics-only: the Topics only text.
- prompt/wakeups-only: the Wakeups only text.
- prompt/writing-style: the Writing style text.
- security: the Security pane.
- security/actions: the Actions section of the Security pane.
- security/browser: Browser, with the sites that the browser of sha remembers, Forget and Clear.
- security/people: the People section of the Security pane.
- security/websites: the Websites section of the Security pane.
- settings: Settings.
- settings/accounts: Accounts.
- settings/accounts/google: Google account, Add.
- settings/appearance: Appearance.
- settings/computer: Computer, with the name and the fingerprint.
- settings/device: This device.
- settings/device/enter: Send with Enter.
- settings/device/links: Links (installed phone app only; else This device).
- settings/device/notifications: Notifications.
- settings/devices: Devices.
- settings/history: History.
- settings/model: Model, opened, with the local models.
- settings/model/cache: Prompt cache.
- settings/model/remote: Remote models, opened.
- settings/model/remote/assistant: the model of the assistant.
- settings/model/remote/context: Context size.
- settings/model/remote/key: Privatemode key.
- settings/model/remote/reader: the model of the reader.
- settings/model/requests: Requests at once.
- settings/model/vision: Read images in RAM.
