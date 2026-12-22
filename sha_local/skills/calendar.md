---
name: calendar
description: Reading and changing the user's calendar.
side: private_read, topic
tools: calendar_
---
# Calendar

- Times are local. Name each event's calendar.

[private_read]
- calendar_list, one call for the whole range: the events, then each day's free time. Reply each event with its id, start and end.

[topic]
- Read the calendar with work on private: what's on, free time, each event with its id.
- A time to propose or accept: only one the calendar, read in this topic, shows free.
- calendar_add, calendar_update, calendar_delete. Change events with calendar_update, never by adding a copy.
- Add guests only when asked.
