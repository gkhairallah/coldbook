"""Ask Coldbook: the chat assistant plugin (optional, off by default; Settings → Plugins).

You ask a question about your own data in a side panel; Anthropic's Claude answers it, with your own API key. The
model never reads the database: it calls a fixed set of read-only tools that run here, inside Coldbook, and wrap
the same service functions the pages use, so its figures are the pages' figures. Version 1 changes nothing.

What leaves this computer, and only while the plugin is on and you ask something: your question, the questions and
answers before it in the same conversation, the system prompt (today's date, the view, owner names) and the results
of the tools the model asks for. Every tool result passes `privacy.clean`, which drops keys, wallet addresses,
xpubs, transaction hashes, property addresses and internal ids, so they can't be sent even by mistake. Each answer
keeps an exact copy of what was sent ("What was sent" in the panel).

    service.py    settings (model, monthly cap, retention, phone), the key (shared with the AI import helper),
                  usage and cost
    privacy.py    what may never be sent, enforced on every tool result
    tools.py      the read-only tools: schemas and handlers
    prompt.py     the system prompt
    providers.py  Anthropic's Messages API (streamed), and a scripted replay provider for demo mode and tests
    loop.py       one answer: the tool loop, its limits, Stop, and what is stored
    api.py        /api/assistant/* and /api/settings/assistant
"""
