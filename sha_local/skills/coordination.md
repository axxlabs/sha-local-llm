---
name: coordination
description: Arranging something with other people (a time, a meeting, a handover) by email, WhatsApp, LinkedIn or a site's messages, until it's settled.
side: topic
---
# Coordinating with people

See it through until settled.

1. Pin the goal and limits (days, times, place, price). Ask only if missing.
2. private for email and WhatsApp, web for a site's messages: message on the channel named, or the usual one with that person.
3. Schedule this topic with create_scheduled_topic:
   - waiting_for: who and what ("Sam: dinner Friday").
   - prompt: person, channel (subject or chat), goal and limits verbatim, what was sent and when, the date 3 days after the last message (DD/MM/YYYY), and step 4.
   - every_minutes: 15.
   - done_when: agreed and confirmed to the user.
4. Each wakeup:
   - the same agent: read that channel for their reply.
   - Nothing new: report done no. Nothing 3 days after the last message: done cannot, naming who.
   - A reply within limits: the same agent: answer on the same channel; done no, or done yes once agreed.
   - Outside the limits or the goal: don't answer it; report a question with what they said.
   - Agreed: the same agent: confirm. What follows: private for calendar, web for booking. Done yes with details.
5. Missions message only those people, only there.
