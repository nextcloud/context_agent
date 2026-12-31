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

## Ethical AI Rating

### Rating: 🟢

Positive:

* The software for this app is open source, no trained AI model is used

## Experimental recall of shortened tool results

Set `CONTEXT_AGENT_RECALL_TOOLS` to a comma-separated list of exact tool names
in the agent process and restart it. Leave it unset for the original policy.
Use only tools whose historical records may be shown again in the same chat.

For eligible results reaching the usual half-budget limit, the agent remembers
the display limit by message ID. It uses this view to size later turns and keeps
the original in the existing checkpoint. Under pressure earlier turns can still be
shortened or summarized. For results larger than the entire conversation budget,
only sampled numbered rows qualify. The existing 2,000-character history limit
is used immediately only for repeated rows with a single consecutive counter
and otherwise identical contents. Variable records keep the regular first limit.
When an oversized result becomes history it may shrink once to the existing
old-result ceiling. That lower limit persists if space later becomes available.
This approach targets record lookup. It can omit evidence needed for summaries
or aggregate questions. It does not guarantee a stable prefix under pressure.

On first read and follow-up, up to four explicit references such as "Order 42"
can supply unique matching excerpts. Without IDs a bounded search can return
one unambiguous row matching a literal word. The agent appends the local tool
exchange only if it fits. The model may also use `recall_tool_result` to find
a literal phrase by source tool and occurrence. Excerpts are at most 400
characters. The lookup never repeats the source action.

Only retained successful text results from enabled tools in the same chat are
searchable. The tool reads historical content without checking current source
permissions or freshness. Its schema and additional messages consume context.
This chat experiment adds no MCP tool, database or external service.
