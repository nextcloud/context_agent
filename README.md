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

## Optional skill discovery

Set `CONTEXT_AGENT_SKILL_BUDGET=1024` in the Context Agent process to limit the skill section
of the system prompt to about 1,024 tokens (four characters per token). Unset it or use zero
to keep the full catalogue. This requires the Skills module.

When the list exceeds the limit or the remaining space, the agent ranks names and descriptions
locally against the latest user message using words and word pairs. If no words match,
the prompt includes all names when they fit and identifies the list as complete by name.
The agent is prompted to load matching skills directly with `load_skill`. It can still use
`search_skills` for missing information or to browse the catalogue. The model chooses which
tools to call, so follow-up calls can still increase total usage.

## Ethical AI Rating

### Rating: 🟢

Positive:

* The software for this app is open source, no trained AI model is used
