---
name: scheduled-topic
description: Reminders, things at a time, and waiting for something to happen (a reply, a parcel, a price).
side: topic
---
# Checking later

create_scheduled_topic is the only way to act later: this topic wakes up in itself. Use it without asking for reminders, repeats and waiting on anything.

- Waiting on something (a reply, a parcel, a page): give watch and watch_on. A helper reads it at each wakeup; the topic goes on here, with this conversation, only when what it read changed.
- watch: what to read and what to reply, complete on its own: the site or the mailbox, names, codes, ids.
- At set times (reminders, repeats): no watch. Each wakeup starts fresh with prompt alone: write in it all it needs.
- every_minutes for watching; repeat and at for set times.
- topic_next_check moves the next check when you learn a better time.
- done_when: what ends it, or never. Done, or it cannot be done: topic_stop.
- Later messages in the topic change what it does.
- Wakeups wait until sha is idle: times may run late.
- Coordinating with people: read coordination.
