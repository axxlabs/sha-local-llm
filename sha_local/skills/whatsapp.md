---
name: whatsapp
description: The work with the WhatsApp messages of the user, in WhatsApp Web: to read and to send.
side: topic
tools: whatsapp_
---
# WhatsApp

Do only what the user asked, at the speed of a person.

- Call whatsapp_read with the exact name of the chat. Without an exact name, call whatsapp_chats first.
- When no chat has the name, the result gives the names that the search shows. Call again only with a name that is the wanted chat. When several names fit, ask the user which one. Never open a chat that is not of the wanted person.
- For several chats, make one whatsapp_read call with all the names. For the last days, give not_before.
- Read only as far back as the request needs. Tell the user what was not read.
- Never open media or files. Name them, with their caption.
- In extract, name each message with its sender and its time. Quote a message as "Sam, 18:40: …".
- With whatsapp_send, give the text itself and the exact name of the chat, only to the people that the user named. Do not forward. Do not send to many chats. Send to a group only when the user named it.
- Do not write a signature: the code adds one.
- When a call fails, do what its result says. When it gives no next step, make no new call, and tell the user the reason.
