---
name: email
description: The work with the email of the user: to find, to read and to write emails.
side: topic
tools: email_
---
# Email

- Name each email by its sender, its date and its mailbox.
- email_search returns each email whole. Call email_read only for an email that the result marks as long.
- In extract, name the id, the mailbox, the sender and the date of each email, with what is wanted from it.
- A query finds only the emails that hold its words. Give the other words for the same thing in the one query, with OR between them.
- For the emails after a moment, put after:YYYY-MM-DD HH:MM in the query.
- Read a conversation with email_thread. Read an attachment with email_attachment, by the name that email_read gives.
- List the drafts with email_drafts and the labels with email_labels.
- In email_send and email_draft, subject and body are the texts themselves. reply_to is the id of the email that the text answers, and it keeps the conversation.
- To send files, give attachments: files of an email or of Drive, by the ids and the names that the results gave.
- email_forward sends an email to other people, with its attachments.
- email_change archives, labels, stars, marks, trashes and untrashes emails, by mailbox and ids.
- email_draft with draft replaces a draft. email_draft_send sends a draft. email_draft_delete deletes a draft.
- email_label_change renames or deletes a label.
- When a mailbox is not connected, tell the user what the result says.
