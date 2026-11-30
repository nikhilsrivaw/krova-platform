"""
Prints what one business has on file for the knowledge pick: every catalogue/fee row, saved answer and product by
name, numbered as the pick sees them, plus the size of the always-read facts. Used to write the expected answers for
scripts/pick_score.py.

Read-only, no model calls, costs nothing. Run on the server, from ~/krova-platform:

    docker compose -f docker-compose.prod.yml exec -T app python - agency < scripts/knowledge_list.py
"""

import asyncio
import sys

from sqlalchemy import select

from shared.ai import context as ctx
from shared.ai import knowledge_pick as kp
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal


async def main(name: str) -> None:
    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        base = await ctx.build_anonymous(business.id, [], db)

    menu = kp._menu(*ctx.lookup_items(base))
    known = base.known_facts()
    print(f"{business.name}: {len(menu)} items\n")
    for item_id, (group, item) in menu.items():
        print(f"{item_id:>4} [{group[:3]}] {kp._label((group, item))[:110]}")
    print(f"\nAlways-read facts ('Already known' in the pick): {len(known)} characters, about {len(known) // 4} tokens.")
    print("First lines of it:")
    for line in known.splitlines()[:40]:
        print("   ", line[:140])


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency"))
