---
name: whatsapp
description: Reading and sending the user's WhatsApp messages with WhatsApp Web.
sites: web.whatsapp.com
tools: whatsapp_
---
# WhatsApp

Only what was asked, at a person's pace.

- whatsapp_read and whatsapp_send first, not the browser. Use the chat's name as shown. Not found: try the listed names or ask; several: ask.
- "What's new": read the chat list in the browser, then unread chats with whatsapp_read.
- Read only as far back as needed; say what you skipped.
- Never open media or files: mention them and their caption.
- Send only what was asked: one message, to whom named. No forwarding, no bulk, groups only when named.
- Quote as "Sam, 18:40: …".

Browser fallback (not linked, chat not found, error):

- Open https://web.whatsapp.com, wait for the chats, snapshot.
- A QR code: show_screenshot captioned "Scan this with WhatsApp on your phone: Settings → Linked devices → Link a device", browser_wait_for 30 seconds, snapshot. Still not linked: say so, stop. Never ask for a code or number.
- "Use here": ask first; it closes their other WhatsApp Web.
- Open the chat from the list or search, then use the tools with its name.
- No tools: read by snapshot; send by checking the name, then browser_type into the message box (it sends).

- A signature will be added automatically, do not remove it.