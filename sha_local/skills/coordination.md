---
name: coordination
description: Arranging something with other people (a time, a meeting, a handover) by email, WhatsApp, LinkedIn or a site's messages, until it's settled.
side: topic
---
# Coordinating with people

See it through until settled.

1. Pin the goal and limits (days, times, place, price) from the request, knowledge and the user's calendar and mail. Ask the user only what those don't give.
   - Times offered or accepted: only ones calendar_list gave as free.
2. Message on the channel named, or the usual one with that person: email_send, whatsapp_send, or work for a site's messages, with the text itself in do.
3. Schedule this topic with create_scheduled_topic:
   - waiting_for: who and what ("Sam: dinner Friday").
   - watch: the call that reads their reply: email_search with the mailbox and their address, whatsapp_read of the chat, or browser_navigate to the site's messages. Brief: each new message whole, with its id and time.
   - prompt: goal and limits verbatim, what was sent and when, the date 3 days after the last message (DD/MM/YYYY).
   - every_minutes: 15.
   - done_when: agreed and confirmed to the user.
4. When the topic wakes up with the watch's reports:
   - Nothing new from them: NONE. Nothing 3 days after the last message: tell the user, naming who, and topic_stop.
   - A reply: answer from what this topic has (the calendar read, knowledge); show the user the draft and wait. Outside the limits or the goal: ask the user with what they said.
   - Agreed and confirmed: calendar_add, or work for a booking; tell the user the details; topic_stop.
5. Message only those people, only there.
