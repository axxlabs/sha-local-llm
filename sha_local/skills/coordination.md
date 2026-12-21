---
name: coordination
description: Arranging something with other people (a time, a meeting, a handover) by email, WhatsApp, LinkedIn or a site's messages, until it's settled.
side: topic
---
# Coordinating with people

See it through until settled.

1. Pin the goal and limits (days, times, place, price) from the request, knowledge and the user's calendar and mail, read with work. Ask only what those don't give.
   - Times offered or accepted: only ones the calendar shows free.
2. email_send or whatsapp_send, work on web for a site's messages: message on the channel named, or the usual one with that person.
3. Schedule this topic with create_scheduled_topic:
   - waiting_for: who and what ("Sam: dinner Friday").
   - watch, watch_on: the channel to read for their reply (the mailbox and their address, the chat, or the site's messages), returning each new message whole, with its id and time.
   - prompt: goal and limits verbatim, what was sent and when, the date 3 days after the last message (DD/MM/YYYY).
   - every_minutes: 15.
   - done_when: agreed and confirmed to the user.
4. When the topic wakes up with what the watch read:
   - Nothing new from them: NONE. Nothing 3 days after the last message: tell the user, naming who, and topic_stop.
   - A reply: answer from what this topic has (the calendar read, knowledge); show the user the draft and wait. Outside the limits or the goal: ask the user with what they said.
   - Agreed and confirmed: calendar_add, or work on web for a booking; tell the user the details; topic_stop.
5. Message only those people, only there.
