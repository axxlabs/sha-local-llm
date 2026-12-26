---
name: coordination
description: The work to arrange something with other people (a time, a meeting, a hand-over) by email, WhatsApp, LinkedIn or the messages of a site, until it is agreed.
side: topic
---
# Coordinating with people

Continue until the people agree.

1. Take the goal and the limits (days, times, place, price) from the request, the knowledge, the calendar and the email of the user. Ask the user only what these do not give.
   - Offer or accept only a time that calendar_list gave as free.
2. Send the message on the channel that the user named, or on the usual channel with that person: email_send, whatsapp_send, or work for the messages of a site, with the text itself in do.
3. Give this topic a schedule with create_scheduled_topic:
   - waiting_for: the person and the thing ("Sam: dinner Friday").
   - watch: the call that reads the reply: email_search with the mailbox and the address of the person, whatsapp_read of the chat, or web_open of the messages of the site. In extract, name each new message whole, with its id and its time.
   - prompt: the goal and the limits word for word, what was sent and when, and the date 3 days after the last message (DD/MM/YYYY).
   - every_minutes: 15.
   - done_when: the people agreed and the user has the confirmation.
4. When the topic wakes up with the results of the watch:
   - When there is nothing new from the people, answer NONE. When there is nothing 3 days after the last message, tell the user, name the person, and call topic_stop.
   - When there is a reply, answer it from what this topic has (the calendar, the knowledge). When the reply asks a question, call knowledge_search for its answer before a question to the user. Show the draft to the user and wait. When the reply is outside the limits or the goal, ask the user, with the words of the reply.
   - When the people agreed and confirmed, call calendar_add, or work for a booking. Tell the user the details, and call topic_stop.
5. Send messages only to those people, only on that channel.
