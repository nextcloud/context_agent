<!--
  - SPDX-FileCopyrightText: 2024 Nextcloud GmbH and Nextcloud contributors
  - SPDX-License-Identifier: AGPL-3.0-or-later
-->
# context_agent

[![REUSE status](https://api.reuse.software/badge/github.com/nextcloud/context_agent)](https://api.reuse.software/info/github.com/nextcloud/context_agent)

Let Nextcloud Assistant take off tasks from your todo list. Context Agent provides the AI chat in Assistant with the tools to perform actions in your Nextcloud upon sending instructions in a chat message, for example
- sending an email
- writing a message in a Talk room
- creating calendar entries

and much more. 

This app needs Nextcloud Assistant and an AI provider to work.
Read [the documentation](https://docs.nextcloud.com/server/latest/admin_manual/ai/app_context_agent.html).

![1](https://github.com/nextcloud/context_agent/blob/main/img/screenshot.png?raw=true)

## Task add-ins

Context Agent can try optional add-ins for a specific task before its built-in implementation.
The first supported task is `file_text`: it extracts text from supported documents
before falling back to Nextcloud Assistant's `parse-file` endpoint. The standard
image has no enabled add-ins and retains the existing Assistant behavior.

The optional Poppler image is built from the same Dockerfile with
`docker build --target poppler`. It installs `poppler-utils` and sets
`CONTEXT_AGENT_FILE_TEXT_ADDINS=poppler`. A missing executable, unsupported
file type, or ordinary extraction failure falls back to Assistant. PDF
permission failures, timeouts, and output-limit failures stop extraction.
The add-in receives only bytes read through the current user's Nextcloud
session; it does not create a file in Nextcloud.

Additional trusted image-packaged add-ins may register a factory under the
`context_agent.addins.file_text` Python entry-point group. The factory returns
an object with `supports(mimetype: str) -> bool` and
`async extract(document: bytes) -> str | None`. Select entry-point names in
order with `CONTEXT_AGENT_FILE_TEXT_ADDINS=name1,name2`; returning `None`
tries the next add-in, then Assistant. Other tasks can use the same named
add-in loader with their own task-specific interface. Install only reviewed
add-in packages in a versioned image, not from files supplied by users.
For document types that Assistant does not support, failed add-ins report an
extraction error rather than returning raw document bytes.
For example, a Python package can declare:

```toml
[project.entry-points."context_agent.addins.file_text"]
my_parser = "my_package:make_file_text_addin"
```

## Ethical AI Rating

### Rating: 🟢

Positive:

* The software for this app is open source, no trained AI model is used
