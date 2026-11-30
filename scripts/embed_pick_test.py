"""
Does cutting the list by meaning (shared/ai/embeddings.py) keep the knowledge pick right, and what does it save?

For one business's real list and the questions in scripts/pick_model_test.py, prints for each embedding model:
  - whether every item the whole-list pick chose is still in the ~30-item shortlist (if not, the shortlist lost it),
  - what the pick chooses from the shortlist, next to what it chose from the whole list,
  - the cost of each.

Read-only: vectors are worked out in memory and thrown away; nothing is saved, no reply is sent. Costs about Rs 15
(mostly the whole-list picks it compares against).

Run on the server, from ~/krova-platform:

    docker compose -f docker-compose.prod.yml exec -T app python - agency < scripts/embed_pick_test.py

The argument is the business name as it appears in the businesses table.
"""

import asyncio
import sys
import time

from sqlalchemy import select

from shared.ai import context as ctx
from shared.ai import embeddings
from shared.ai import knowledge_pick as kp
from shared.ai import providers
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal
from shared.verticals import knowledge_lookup

PICK_MODEL = "bedrock:mistral.mistral-large-3-675b-instruct"
EMBED_MODELS = ["cohere.embed-multilingual-v3", "amazon.titan-embed-text-v2:0"]


# The same questions as scripts/pick_model_test.py, so results line up.
QUESTIONS = [
    "BCA ki fees kitni hai?",
    "MBA admission fee?",
    "M.A. Hindi kitne saal ka hai",
    "बी.ए. में प्रवेश के लिए योग्यता क्या है?",
    "bsc me admission ke liye kya chahiye",
    "MCA hai kya aapke yahan",
    "What courses do you offer after 12th?",
    "admission ki last date kya hai",
    "admission form ka link bhejo",
    "kaun kaun se documents lagenge admission me",
    "fees refund hoti hai kya agar admission cancel karu",
    "scholarship milti hai kya SC ST ko",
    "exam kab hote hai",
    "study centre kaha hai gorakhpur me",
    "B.Ed ki fees",
    "diploma courses kaun se hai",
    "kya online classes hoti hai",
    "hostel ki suvidha hai?",
    "parking hai campus me?",
    "placement kitna hota hai",
    ("BCA hai kya?", "Haan, BCA (Bachelor of Computer Application) hai.", "iski fees kitni hai"),
    ("MBA ke baare me batao", "MBA do saal ka programme hai.", "eligibility kya hai"),
    "hello",
    "meri fees jama hui ya nahi",
    "mujhe kisi se baat karni hai",
]


def _turns(question) -> list[dict]:
    lines = question if isinstance(question, tuple) else (question,)
    return [{"channel": "web", "direction": "inbound" if i % 2 == 0 else "outbound", "text": t} for i, t in enumerate(lines)]


def _names(picked: dict | None) -> list[str]:
    if picked is None:
        return ["UNREADABLE"]
    if picked["missing"]:
        return [f"MISSING: {picked['missing']}"]
    if picked["everything"]:
        return ["ALL"]
    found = [r.get("name", "") for r in picked["rows"] + picked["products"]] + [a.get("question", "") for a in picked["answers"]]
    return found or ["NONE"]


def _rupees(usage) -> float:
    name, ref = providers.parse_ref(PICK_MODEL)
    fresh, _, out = dict(providers.PROVIDERS[name].models)[ref].pricing
    return (usage.input_tokens * fresh + usage.output_tokens * out) / 1_000_000


async def _pick(menu: dict, recent: list[dict], known: str, asked: str) -> tuple[list[str], float]:
    answer = await providers.call(PICK_MODEL, {
        "system": kp.SYSTEM,
        "messages": [{"role": "user", "content": kp._prompt(menu, recent, known)}],
        "max_tokens": kp.PICK_TOKENS,
    }, timeout=30)
    return _names(kp._read(answer.text, menu, asked)), _rupees(answer.usage)


async def main(name: str) -> None:
    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        base = await ctx.build_anonymous(business.id, [], db)

    rows, bank, products = ctx.lookup_items(base)
    menu = kp._menu(rows, bank, products)
    items = list(menu.values())
    texts = [kp._item_text(g, i) for g, i in items]
    known = base.known_facts()
    questions = QUESTIONS
    print(f"{business.name}: {len(menu)} items; shortlist of {embeddings.SHORTLIST_SIZE}\n")

    vectors = {}
    for model in EMBED_MODELS:
        spec = embeddings.MODELS[model]
        started = time.monotonic()
        try:
            vectors[model] = await embeddings._request(model, spec, texts, False, 60)
        except Exception as exc:  # noqa: BLE001 - a model that fails is a result
            print(f"{model}: could not embed the list ({type(exc).__name__}: {exc})")
            continue
        print(f"{model}: list embedded in {time.monotonic() - started:.1f}s")
    print()

    totals = {m: {"kept": 0, "same": 0, "rs": 0.0, "ms": []} for m in vectors}
    full_rs = 0.0
    for question in questions:
        recent = _turns(question)
        last = recent[-1]["text"]
        whole, rs = await _pick(menu, recent, known, last)
        full_rs += rs
        print("Q:", last)
        print(f"    whole list  Rs{rs:.3f}  {' | '.join(n[:40] for n in whole)}")
        tail = " ".join(str(t["text"]) for t in recent[-kp.RECENT_TURNS:])[-kp.SEARCH_TURN_CHARS:]
        inbound = " ".join(t["text"] for t in recent if t["direction"] == "inbound")
        for model, listed in vectors.items():
            started = time.monotonic()
            asked = await embeddings._request(model, embeddings.MODELS[model], [last, tail], True, 10)
            ms = (time.monotonic() - started) * 1000
            scores = sorted(range(len(items)), key=lambda i: max(embeddings._closeness(listed[i], q) for q in asked), reverse=True)
            named = kp._words(last) & kp._short_names(menu)
            matched = {id(x) for x in knowledge_lookup.match_catalogue(rows, inbound) + knowledge_lookup.match_bank(bank, inbound)}
            keep = {n for n, it in enumerate(items) if id(it[1]) in matched or (named and named & kp._words(kp._label(it)))}
            keep.update(scores[: embeddings.SHORTLIST_SIZE])
            short = {str(i): items[n] for i, n in enumerate(sorted(keep), start=1)}
            short_labels = {kp._label(it) for it in short.values()}
            lost = [n for n in whole if ":" not in n and n not in ("ALL", "NONE", "UNREADABLE") and n not in short_labels]
            picked, rs = await _pick(short, recent, known, last)
            t = totals[model]
            t["kept"] += not lost
            t["same"] += picked == whole
            t["rs"] += rs
            t["ms"].append(ms)
            mark = "=" if picked == whole else "*"
            print(f"  {mark} {model[:22]:<22} {len(short):>3} items  search {ms:4.0f}ms  Rs{rs:.3f}  {' | '.join(n[:40] for n in picked)}")
            if lost:
                print(f"      shortlist LOST: {' | '.join(n[:40] for n in lost)}")
        print()

    n = len(questions)
    print("Summary ('kept' = every whole-list pick was still in the shortlist)")
    print(f"  whole list: Rs{full_rs / n:.3f} a pick")
    for model, t in totals.items():
        print(f"  {model:<30} kept {t['kept']}/{n}  same pick {t['same']}/{n}  Rs{t['rs'] / n:.3f} a pick  "
              f"search avg {sum(t['ms']) / n:.0f}ms, slowest {max(t['ms']):.0f}ms")
    print("\n* lines differ from the whole-list pick: read them to judge which is right. A question's embedding costs")
    print("  under Rs 0.001; the list is embedded once and stored when this is live.")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency"))
