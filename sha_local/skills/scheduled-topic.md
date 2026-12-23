---
name: scheduled-topic
description: Reminders, things at a time, and waiting for something to happen (a reply, a parcel, a price).
side: topic
---
# Checking later

create_scheduled_topic is the only way to act later: this topic wakes up in itself. Use it without asking for reminders, repeats and waiting on anything.

- Waiting on something (a reply, a parcel, a page): give watch, 1 to 5 read calls, each with tool, args and report. The computer runs them itself at each wakeup; the topic goes on here, with this conversation and their reports, only when a result changed.
- watch takes the private read tools and, only there, fetch_url, web_search and browser_navigate. Each call complete on its own: the address or the mailbox, names, codes, ids.
- prompt: what the wait is for, and what to do on a change. More on the web then: work.
- At set times (reminders, repeats): no watch. Each wakeup starts fresh with prompt alone: write in it all it needs.
- every_minutes for watching; repeat and at for set times.
- topic_next_check moves the next check when a better time is known.
- done_when: what ends it, or never. Done, or it cannot be done: topic_stop.
- Later messages in the topic change what it does.
- Wakeups wait until sha is idle: times may run late.
- Coordinating with people: read coordination.
