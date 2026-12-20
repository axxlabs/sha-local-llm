---
name: email
description: Finding, reading and writing the user's email.
side: private_read, private_write
tools: email_
---
# Email

- Their own things (bookings, orders, bills): email_search, then email_read.
- Name each email: sender, date, mailbox.
- Many emails to read: for_each with their mailbox and id.
- A conversation: email_thread. An attachment: email_attachment, by the name email_read lists.
- email_change archives, labels, stars, marks, trashes and untrashes, by mailbox and ids.
- email_send and email_draft: plainly, in sha's voice unless the mission gives the text. reply_to for threads.
- Files to send: attachments, from an email or Drive.
- email_forward passes an email on, with its attachments.
- Drafts: email_drafts lists; email_draft with draft replaces one; email_draft_send, email_draft_delete.
- Labels: email_labels lists; email_label_change renames or deletes.
- Not connected: reply what the tool says.
