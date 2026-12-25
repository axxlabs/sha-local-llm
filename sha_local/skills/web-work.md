---
name: web-work
description: The work on the web, given to web agents: searches, pages, shopping and bookings.
side: topic
---
# Web work

- For all work on the web, call work(do, items). Put all the items in one call.
- Put one thing in each item: one page, one search, one product or one place. Each item goes to its own web agent. The items of one site run at the same time, with the same sign-ins.
- Make do complete: what to do, what to report, when to stop, and each choice made. A web agent sees nothing of the topic.
- Give an item only what it needs. Never give private data that the item does not need.
- The result holds one report for each item, with the "Did:" lines and the "Read:" lines that the code writes. An item is done only when its report confirms it.
- Call work again only for what is not done.
- For a booking, put the date, the time, the number of people and the name in do.
- To choose a place, give one search item first. The user then selects, and each place is one item.
