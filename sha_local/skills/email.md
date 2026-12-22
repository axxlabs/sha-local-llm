---
name: email
description: Finding, reading and writing the user's email.
side: private_read, topic
tools: email_
---
# Email

- Name each email: sender, date, mailbox.

[private_read]
- email_search gives each email whole. Only one marked long: email_read.
- New since a moment: after:YYYY-MM-DD HH:MM.
- A conversation: email_thread. An attachment: email_attachment, by the name email_read lists.
- Drafts: email_drafts. Labels: email_labels.
- Not connected: reply what the tool says.

[topic]
- Read email with work on private: ask for each email's id, mailbox, sender and date.
- email_send, email_draft: subject and body are the texts themselves; reply_to, the id of the email answered, keeps the thread.
- Files to send: attachments, from an email or Drive, by the ids and names the rows returned.
- email_forward passes an email on, with its attachments.
- email_change archives, labels, stars, marks, trashes and untrashes, by mailbox and ids.
- Drafts: email_draft with draft replaces one; email_draft_send, email_draft_delete.
- Labels: email_label_change renames or deletes.
- Not connected: tell the user what the tool says.
