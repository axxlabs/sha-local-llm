---
name: email
description: Finding, reading and writing the user's email.
side: private_read, topic
tools: email_
---
# Email

- Their own things (bookings, orders, bills): email_search, then email_read.
- Name each email: sender, date, mailbox.
- A conversation: email_thread. An attachment: email_attachment, by the name email_read lists.
- email_change archives, labels, stars, marks, trashes and untrashes, by mailbox and ids.
- Sending and changing are the assistant's: email_send, email_draft, email_forward, email_change. Subject and body are the texts themselves; reply_to, the id of the email answered, keeps the thread.
- Files to send: attachments, from an email or Drive.
- email_forward passes an email on, with its attachments.
- Drafts: email_drafts lists; email_draft with draft replaces one; email_draft_send, email_draft_delete.
- Labels: email_labels lists; email_label_change renames or deletes.
- Not connected: reply what the tool says.
