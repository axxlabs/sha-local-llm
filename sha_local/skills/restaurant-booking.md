---
name: restaurant-booking
description: Finding and booking a restaurant table: what to give the web helper, where to book, to the confirmation.
side: topic, web
---
# Restaurant booking

## Assistant: the work

1. Choosing a place: one Google search. Ask for names, rating and price as Google shows them. Nothing else.
2. The user narrows down first. Then details or availability, one place per item.
3. Give the goal, not the route. No guessed addresses.
4. To book: date, time, party size, name, contact. Missing: ask the user.

## Web helper: the booking

1. Google first: its reserve or find-a-table control.
2. Else the place's own booking page.
3. Check branch, date, time and party size before booking. Not free: reply the nearest.
4. Missing details: ask.
5. Book only what the mission asked.
6. Reply the confirmation as shown, with reference and cancellation terms.
