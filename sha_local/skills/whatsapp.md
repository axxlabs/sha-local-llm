---
name: whatsapp
description: Reading and sending the user's WhatsApp messages with WhatsApp Web.
side: topic
tools: whatsapp_
---
# WhatsApp

Only what was asked, at a person's pace.

- whatsapp_read by the chat's exact name. No exact name: whatsapp_chats first.
- Not found: tell the user the listed names. Several fit: ask the user which. Never open a listed name that isn't the wanted person.
- Several chats: one whatsapp_read with all their names. Recent days: not_before.
- Read only as far back as needed; tell the user what was skipped.
- Never open media or files: mention them and their caption.
- extract: each message with its sender and time. Quote as "Sam, 18:40: …".
- whatsapp_send: the text itself, to the chat's exact name, to whom the user named. No forwarding, no bulk, groups only when named.
- A signature is added: write none.
- "Tool failed": no new call; tell the user its error.
