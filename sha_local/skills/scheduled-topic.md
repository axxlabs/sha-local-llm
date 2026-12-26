---
name: scheduled-topic
description: The work at a later time: reminders, work at a set time, and waiting for something (a reply, a parcel, a price).
side: topic
---
# Work at a later time

create_scheduled_topic is the only way to do work at a later time: this topic then wakes up on its own. Call it, without a question to the user, for a reminder, for a repeat and to wait for something. To make or to change a schedule does none of its work now: do that work now only when the user asks for it now.

- To wait for something (a reply, a parcel, a page), give watch: 1 to 5 read calls, each with tool, args and extract. The code runs these calls at each wakeup. The topic continues, with this conversation and the results of the calls, only when a result changed.
- watch takes the read tools of the assistant and, only in a watch, web_search and web_open. Make each call complete: the address or the mailbox, the names, the codes and the ids.
- In prompt, say what the topic waits for and what to do when a result changes. For more web work at that time, say to call work.
- For work at set times (a reminder, a repeat), give no watch. Each wakeup then starts with only prompt, so write in prompt all that the wakeup needs.
- Give every_minutes for a watch. Give repeat and at for set times.
- topic_next_check moves the next wakeup when a better time is known.
- done_when says what ends the schedule, or never. When the work is done or cannot be done, call topic_stop.
- A later message in the topic changes what the schedule does.
- A wakeup waits until no user uses sha, so it can be late.
- To arrange something with people, read the coordination skill.
