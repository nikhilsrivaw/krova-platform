"""
Where do a reply's ~6,600 input tokens go? Prints the size of every part of the reply prompt for one business, biggest
first, for the WhatsApp reply (agent.SYSTEM + reply tool) and the website/call reply (agent.SYSTEM_STREAM), plus the
knowledge entries that make up the business block.

Read-only, no model calls, costs nothing. Tokens are estimated (about 4 characters a token for English; Hindi text
costs more tokens per character, so its share is under-counted). Run on the server:

    docker compose -f docker-compose.prod.yml exec -T app python - agency < scripts/prompt_size.py
"""

import asyncio
import json
import sys

from sqlalchemy import select

from shared.ai import agent
from shared.config.settings import settings
from shared.ai import context as ctx
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal

SAMPLE = "BCA ki fees kitni hai?"


def _tokens(text: str) -> int:
    return len(text or "") // 4


def _show(title: str, parts: list[tuple[str, str]]) -> None:
    total = sum(_tokens(t) for _, t in parts)
    print(f"\n{title}: about {total:,} tokens")
    for name, text in sorted(parts, key=lambda p: -_tokens(p[1])):
        n = _tokens(text)
        print(f"  {n:>6,}  {100 * n // max(total, 1):>3}%  {name}")


async def main(name: str) -> None:
    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        c = await ctx.build_anonymous(business.id, [{"channel": "whatsapp", "direction": "inbound", "text": SAMPLE}], db)

    settings.reply_prompt_trim = settings.reply_web_prompt = True  # show the trimmed sizes even while the switches are off
    business_block = c.render_business()
    live = c.render_live()
    conversation = c.render_conversation()
    tool = json.dumps(agent.reply_tool(c))
    print(f"{business.name}: reply prompt for '{SAMPLE}'")

    _show("WhatsApp reply (reply_text)", [
        ("rules (agent.text_rules - SYSTEM trimmed to this business)", agent.text_rules(c)),
        ("reply tool (fields this business can use)", tool),
        ("business block (details + knowledge, same for every customer)", business_block),
        ("customer half (render_live)", live),
        ("conversation + what was looked up", conversation),
    ])
    _show("Website reply (reply_web)", [
        ("rules (agent.web_rules)", agent.web_rules(c)),
        ("business block", business_block),
        ("customer half", live),
        ("conversation + what was looked up", conversation),
    ])
    _show("Call reply (reply_voice, unchanged)", [
        ("rules (agent.SYSTEM_STREAM)", agent.SYSTEM_STREAM),
        ("business block", business_block),
        ("customer half", live),
        ("conversation + what was looked up", conversation),
    ])

    # What the business block is made of: its own lines, then each knowledge entry.
    lines = c._business_lines()
    knowledge = ctx.render_knowledge(c.knowledge)
    head = [l for l in lines if l not in knowledge]
    parts = [("business details, tone, rules, gaps (not knowledge)", "\n".join(head))]
    for k in c.knowledge:
        shown = ctx.render_knowledge([k])
        if shown:
            parts.append((f"knowledge: {k.get('title') or k.get('topic') or '?'} [{k.get('card') or k.get('topic') or ''}]"[:90], "\n".join(shown)))
    _show("Inside the business block", parts)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency"))
