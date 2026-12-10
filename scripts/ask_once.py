"""
Why did KROVA answer (or hand over) one WhatsApp question the way it did? Runs the question through the live reply path
for one business, on today's live routes and settings, and prints every step: what the knowledge pick model said, what
it picked, the missing fact if any, then the reply's action, message and gap.

Read-only: nothing is saved and nothing is sent. Costs well under Rs 1 a question. Run on the server:

    docker compose -f docker-compose.prod.yml exec -T app python - agency "bca ke baare me batao" "BCA" < scripts/ask_once.py

Each question after the business name is asked on its own, as a new chat. Several turns of one chat: join them with " | "
("BCA hai kya? | Haan, BCA available hai. | iski fees kitni hai" - customer, business, customer...).
"""

import asyncio
import sys

from sqlalchemy import select

from shared.ai import agent, providers
from shared.ai import context as ctx
from shared.ai import knowledge_pick as kp
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal


def _turns(question: str) -> list[dict]:
    lines = [t.strip() for t in question.split(" | ")]
    return [{"channel": "whatsapp", "direction": "inbound" if i % 2 == 0 else "outbound", "text": t}
            for i, t in enumerate(lines)]


def _items(picked: dict | None) -> list[str]:
    if picked is None:
        return ["(pick did not run or failed - word matching used)"]
    if picked.get("everything"):
        return ["ALL (the whole list, by name)"]
    found = [f"row: {r.get('name')}" for r in picked["rows"]] + [f"product: {p.get('name')}" for p in picked["products"]]
    found += [f"answer: {a.get('question')}" for a in picked["answers"]]
    return found or ["NONE (nothing picked)"]


async def main(name: str, questions: list[str]) -> None:
    real_call = providers.call
    heard: list[str] = []

    async def listening_call(ref, request, **kw):
        answer = await real_call(ref, request, **kw)
        heard.append(f"{ref}: {' / '.join((answer.text or str(answer.tool_input)).split(chr(10)))[:400]}")
        return answer

    providers.call = listening_call
    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        for question in questions:
            print(f"Q: {question}")
            c = await ctx.build_anonymous(business.id, _turns(question), db)
            heard.clear()
            await kp.pick(c, timeout=kp.CHAT_TIMEOUT_S)
            for line in heard:
                print(f"   pick model said: {line}")
            for line in _items(c.picked):
                print(f"   picked: {line}")
            missing = kp.missing_fact(c)
            if missing:
                print(f"   -> MISSING '{missing}': goes to the team, no reply written\n")
                continue
            heard.clear()
            draft = await agent._draft_reply(c)
            print(f"   reply: action={draft.action} confidence={draft.confidence:.2f}")
            if draft.message:
                print(f"   message: {' '.join(draft.message.split())[:400]}")
            if draft.gap:
                print(f"   gap (what it said is missing): {draft.gap}")
            if draft.reasoning:
                print(f"   reasoning: {' '.join(draft.reasoning.split())[:300]}")
            print()
    providers.call = real_call


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency", sys.argv[2:] or ["bca ke baare me batao", "BCA"]))
