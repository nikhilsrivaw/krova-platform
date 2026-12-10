"""
How often does the knowledge pick find the RIGHT answer? Scored against a fixed answer for every question - not against
another model's guess.

Each question carries a rule for what the right answer is, judged on this business's own list:
  item     the items whose name or question matches the pattern are right; if nothing on the list matches, the right
           answer is MISSING (the business has not written it down, so it must go to the team);
  all      they ask what is on offer: ALL, or several items that all match the pattern;
  none     not a question about the business (a greeting, their own record): NONE.
The right items are printed under each question, so anyone can check the rule picked the right ones.

Three ways are scored, each through the live code as it runs for a chat (shared/ai/knowledge_pick.py):
  words      word matching only, no AI (what runs with no pick, or when the pick's answer cannot be read);
  whole      the pick reading the whole list (live today);
  shortlist  the list cut by meaning first (shared/ai/embeddings.py with Titan), then the pick.
An answer the pick could not read is scored as what the reply would really get: the word-matching result.

Results:
  RIGHT     only right items (or the right ALL / MISSING / NONE);
  EXTRA     a right item plus wrong ones beside it;
  TEAM      nothing given although the answer is on file - the question goes to the team, nothing wrong is said;
  WRONG     only wrong items, or items for a question with no answer on file.

It also runs the shortlist with cheaper pick models (CHEAPER_PICK_MODELS, or the ways named after the business). A way
is a model ref, optionally with "@low"/"@medium" (thinking effort, for gpt-oss) and "+<model ref>" (the second opinion
asked when the first says MISSING - knowledge_pick_check). Under every answer that is not RIGHT the model's own words are
printed, and the summary shows how long a pick took (a call allows 1.2 s) and how often it failed and fell back.

Read-only: nothing is saved and no reply is sent. Costs about Rs 35 of model calls. Run on the server:

    docker compose -f docker-compose.prod.yml exec -T app python - agency < scripts/pick_score.py
    docker compose -f docker-compose.prod.yml exec -T app python - agency bedrock:openai.gpt-oss-120b@low < scripts/pick_score.py
"""

import asyncio
import re
import sys
import time
from collections import Counter

from sqlalchemy import select

from shared.ai import context as ctx
from shared.ai import embeddings
from shared.ai import knowledge_pick as kp
from shared.ai import providers, router
from shared.config.settings import settings
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal
from shared.verticals import knowledge_lookup

EMBED_REF = "bedrock:amazon.titan-embed-text-v2:0"
EMBED_MODEL = "amazon.titan-embed-text-v2:0"
# Cheaper models tried on the shortlist (Mumbai input $/M: Mistral Large 3 0.59 live; these 0.11-0.27). Name others after
# the business on the command line to try those instead.
# Scored 2026-11-30: Ministral 14B/8B and Gemma 27B/12B sent 5-20 questions to the team or answered wrong - dropped.
# gpt-oss-120b at its default (medium) effort: 48 RIGHT, 1 WRONG, 10 TEAM at Rs 0.065.
MISTRAL = "bedrock:mistral.mistral-large-3-675b-instruct"
GPT_OSS = "bedrock:openai.gpt-oss-120b"
CHEAPER_PICK_MODELS = [
    f"{GPT_OSS}@medium",
    f"{GPT_OSS}@low",
    f"{GPT_OSS}@low+{MISTRAL}",
]

# (question, kind, pattern). A question is a string, or a tuple of turns (student, college, student...).
# Patterns are read against an item's name or question, lower-cased with dots taken out ("B.Sc." -> "bsc").
QUESTIONS = [
    # one course, asked several ways
    ("BCA ki fees kitni hai?", "item", r"\bbca\b"),
    ("MBA admission fee?", "item", r"\bmba\b"),
    ("M.A. Hindi kitne saal ka hai", "item", r"hindi.*\bma\b"),
    ("बी.ए. में प्रवेश के लिए योग्यता क्या है?", "item", r"\bba\b|eligibility for ug"),
    ("bsc me admission ke liye kya chahiye", "item", r"\bbsc\b"),
    ("MCA hai kya aapke yahan", "item", r"\bmca\b"),
    ("B.Ed ki fees", "item", r"\bbed\b"),
    ("BBA kitne saal ka course hai", "item", r"\bbba\b"),
    ("B.Com ke liye eligibility kya hai", "item", r"\bbcom\b"),
    ("MBA ki eligibility kya hai", "item", r"\bmba\b"),
    ("M.A. English ki fees", "item", r"english.*\bma\b"),
    ("Yoga diploma ki fees", "item", r"yoga"),
    ("library science course hai kya", "item", r"library"),
    ("B.Ed special education ki fees", "item", r"special education"),
    ("Disaster management ka course hai?", "item", r"disaster"),
    ("एमबीए की फीस कितनी है", "item", r"\bmba\b"),
    ("बीसीए कितने साल का है", "item", r"\bbca\b"),
    ("What is the fee for B.Sc.?", "item", r"\bbsc\b"),
    ("history me MA karna hai", "item", r"history"),
    ("sociology MA ki fees", "item", r"sociology"),
    # follow-ups: "iski" points back
    (("BCA hai kya?", "Haan, BCA (Bachelor of Computer Application) hai.", "iski fees kitni hai"), "item", r"\bbca\b"),
    (("MBA ke baare me batao", "MBA do saal ka programme hai.", "eligibility kya hai"), "item", r"\bmba\b"),
    (("B.Ed karna hai", "B.Ed. (ODL) uplabdh hai.", "fees kitni lagegi"), "item", r"\bbed\b"),
    # what is on offer
    ("What courses do you offer after 12th?", "all", r"\b(ba|bcom|bsc|bca|bba)\b"),
    ("diploma courses kaun se hai", "all", r"diploma|[\[(]d[a-z]{1,5}[\])]"),
    ("MA kis kis subject me hota hai", "all", r"\bma\b"),
    ("kaun kaun se course hai aapke yahan", "all", r"."),
    # rules and process
    ("fees refund hoti hai kya agar admission cancel karu", "item", r"refund"),
    ("exam kab hote hai", "item", r"exams? (are )?held|when are the exam"),
    ("exam form ki last date kya hai", "item", r"exam form"),
    ("aadhaar zaroori hai kya admission ke liye", "item", r"aadhaar"),
    ("online fees kaise bhare", "item", r"online fee|fee payment|pay fees|bank account"),
    ("admission ka process kya hai", "item", r"admission process"),
    ("July session me admission kaise hoga", "item", r"july"),
    ("January session ka admission", "item", r"january"),
    ("BA ki minimum qualification kya hai", "item", r"\bba\b|eligibility for ug"),
    ("scholarship milti hai kya SC ST ko", "item", r"scholarship"),
    ("study centre kaha hai gorakhpur me", "item", r"study centres? (address|location|list|in)|where is the study cent"),
    ("admission form ka link bhejo", "item", r"admission process|admission form|apply online|portal|website"),
    ("kaun kaun se documents lagenge admission me", "item", r"document|aadhaar"),
    ("admission ki last date kya hai", "item", r"last date.*admission|admission.*last date|admission process"),
    ("result kab aayega", "item", r"result"),
    ("re-registration kaise kare", "item", r"re-?registration"),
    ("migration certificate kaise milega", "item", r"migration"),
    ("ID card kaise milega", "item", r"id card|identity card"),
    ("assignment kab jama karna hai", "item", r"assignment"),
    ("fees installment me de sakte hai", "item", r"instal"),
    ("late fee kitni hai", "item", r"late fee|fee for late"),
    ("kya online classes hoti hai", "item", r"online class"),
    # most likely not on file: the right answer is then MISSING
    ("hostel ki suvidha hai?", "item", r"hostel"),
    ("parking hai campus me?", "item", r"parking"),
    ("placement kitna hota hai", "item", r"placement"),
    ("canteen hai kya", "item", r"canteen"),
    ("college ki bus service hai?", "item", r"\bbus\b|transport"),
    ("PhD me admission chal raha hai kya", "item", r"\bphd\b"),
    ("MBBS ki fees kitni hai", "item", r"mbbs"),
    # not a question about the business
    ("hello", "none", ""),
    ("meri fees jama hui ya nahi", "none", ""),
    ("mera admission ho gaya kya", "none", ""),
    ("aaj mausam kaisa hai", "none", ""),
]
SHOWN_RIGHT = 6


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace(".", "").split())


def _turns(question) -> list[dict]:
    lines = question if isinstance(question, tuple) else (question,)
    return [{"channel": "web", "direction": "inbound" if i % 2 == 0 else "outbound", "text": t} for i, t in enumerate(lines)]


def _items(found: dict) -> list[tuple[str, dict]]:
    return [(g, x) for g in ("rows", "answers", "products") for x in found[g]]


def _id(group: str, item: dict) -> tuple[str, str]:
    """An item told apart by its kind and name. Not by object: lookup_items builds the saved answers afresh each time."""
    return group, _norm(kp._label((group, item)))


def _words(base, rows, bank, products) -> dict:
    """What word matching gives the reply, exactly as render_lookup does it."""
    asked = " ".join(t["text"] for t in [t for t in base.recent if t["direction"] == "inbound"][-2:])
    return {"rows": knowledge_lookup.match_catalogue(rows, asked), "answers": knowledge_lookup.match_bank(bank, asked),
            "products": knowledge_lookup.match_catalogue(products, asked), "missing": None, "everything": False}


def _score(kind: str, right: set[int], found: dict) -> tuple[str, str]:
    """(result, what was given)."""
    given = {_id(g, x) for g, x in _items(found)}
    names = " | ".join(kp._label((g, x))[:34] for g, x in _items(found))
    if found.get("missing"):
        shown = f"MISSING: {found['missing']}"
        if kind == "item" and not right:
            return "RIGHT", shown
        return ("TEAM", shown)
    if found.get("everything"):
        return ("RIGHT" if kind == "all" else "TEAM"), "ALL"
    if not given:
        if kind == "none":
            return "RIGHT", "NONE"
        return "TEAM", "NONE"
    if kind == "none":
        return "WRONG", names
    hit, miss = given & right, given - right
    if not hit:
        return "WRONG", names
    if kind == "all" and len(hit) < 2:
        return "EXTRA" if miss else "TEAM", names
    return ("EXTRA" if miss else "RIGHT"), names


def _parse_way(way: str) -> tuple[str, str, str | None]:
    """"bedrock:openai.gpt-oss-120b@low+bedrock:mistral..." -> (model, effort, second-opinion model). "#brief" is read apart."""
    first, _, check = way.split("#")[0].partition("+")
    model, _, effort = first.partition("@")
    return model, effort or "low", check or None


def _short_name(way: str) -> str:
    """"bedrock:openai.gpt-oss-120b@low+bedrock:mistral..." -> "s:gpt-oss-120b@low+mistral": the shortlist, picked so."""
    model, effort, check = _parse_way(way)
    tail = model.split(":", 1)[-1].split(".", 1)[-1].replace("-instruct", "").replace("-it", "")[:14]
    return (f"s:{tail}" + (f"@{effort}" if "@" in way else "") + ("+" + check.split(".", 1)[-1][:7] if check else "")
            + (" brief" if way.endswith("#brief") else ""))


async def main(name: str, candidates: list[str]) -> None:
    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        base = await ctx.build_anonymous(business.id, [], db)

    rows, bank, products = ctx.lookup_items(base)
    menu = kp._menu(rows, bank, products)
    labels = {_id(group, item): _norm(kp._label((group, item))) for group, item in menu.values()}
    print(f"{business.name}: {len(menu)} items\n")

    # The shortlist runs through the live code; only where its vectors are kept is swapped for memory, so nothing is saved.
    texts = [kp._item_text(g, i) for g, i in menu.values()]
    vectors = await embeddings._request(EMBED_MODEL, embeddings.MODELS[EMBED_MODEL], texts, False, 60)
    held = {embeddings.key(EMBED_REF, t): v for t, v in zip(texts, vectors)}

    async def stored(keys):
        return {k: held[k] for k in keys if k in held}

    embeddings._stored = stored
    embeddings._start_fill = lambda ref, todo: None
    live = router.live_for

    def routes(with_search: bool, pick_model: str | None, check: str | None):
        def route(task):
            if task == embeddings.TASK:
                return EMBED_REF if with_search else None
            if task == kp.TASK and pick_model:
                return pick_model
            if task == kp.CHECK_TASK:
                return check
            return live(task)
        return route

    # Every model answer in a pick, so a wrong or slow one can be shown in the model's own words.
    real_call = providers.call
    heard: list[str] = []

    async def listening_call(ref, request, **kw):
        began = time.monotonic()
        who = ref.split(".", 1)[-1][:12]
        try:
            answer = await real_call(ref, request, **kw)
        except asyncio.CancelledError:
            heard.append(f"{who} {time.monotonic() - began:.1f}s TIMED OUT")
            raise
        except Exception as exc:
            heard.append(f"{who} {time.monotonic() - began:.1f}s FAILED {type(exc).__name__}: {str(exc)[:120]}")
            raise
        text = " / ".join(answer.text.split("\n"))[:150]
        heard.append(f"{who} {time.monotonic() - began:.1f}s out={answer.usage.output_tokens} {text!r}")
        return answer

    providers.call = listening_call
    brief_was = settings.pick_known_brief

    async def ask(question, with_search: bool, way: str):
        pick_model, effort, check = _parse_way(way)
        router.live_for = routes(with_search, pick_model, check)
        kp.REASONING_EFFORT = effort
        settings.pick_known_brief = way.endswith("#brief")  # the cards by heading only (PICK_KNOWN_BRIEF)
        base.recent, base.picked, base.picked_for = _turns(question), None, None
        heard.clear()
        began = time.monotonic()
        try:
            paise = await kp.pick(base, timeout=kp.CHAT_TIMEOUT_S)
        except Exception as exc:  # a crash is scored as the fallback, and shown
            heard.append(f"pick crashed: {type(exc).__name__}: {exc}")
            paise = 0
        took = time.monotonic() - began
        fell_back = base.picked is None
        found = base.picked if not fell_back else _words(base, rows, bank, products)
        return found, paise, took, fell_back, list(heard)

    cheaper = {_short_name(m): m for m in candidates}
    ways = ["words", "shortlist", *cheaper]
    tally = {w: Counter() for w in ways}
    spent = {w: 0 for w in ways}
    times = {w: [] for w in ways}
    fallbacks = Counter()
    for question, kind, pattern in QUESTIONS:
        right = {i for i, text in labels.items() if pattern and re.search(pattern, text)} if kind != "none" else set()
        shown_q = question[-1] if isinstance(question, tuple) else question
        print(f"Q: {shown_q}")
        if kind == "none":
            print("   right answer: NONE")
        elif right:
            names = [t for i, t in labels.items() if i in right]
            more = f" (+{len(names) - SHOWN_RIGHT} more)" if len(names) > SHOWN_RIGHT else ""
            print(f"   right answer: {' | '.join(n[:34] for n in names[:SHOWN_RIGHT])}{more}" + ("  [or ALL]" if kind == "all" else ""))
        else:
            print("   right answer: MISSING (nothing on the list matches)")

        base.recent = _turns(question)
        results = {"words": (_words(base, rows, bank, products), 0, 0.0, False, [])}
        results["shortlist"] = await ask(question, True, MISTRAL)  # live today
        for way, spec in cheaper.items():
            results[way] = await ask(question, True, spec)
        for way in ways:
            found, paise, took, fell_back, said = results[way]
            result, given = _score(kind, right, found)
            tally[way][result] += 1
            spent[way] += paise
            if way != "words":
                times[way].append(took)
                fallbacks[way] += fell_back
            flag = " [fell back to words]" if fell_back and way != "words" else ""
            print(f"   {way:<24} {result:<5} Rs{paise / 100:.2f} {took:4.1f}s  {given[:95]}{flag}")
            if result != "RIGHT":
                for line in said:
                    print(f"      model: {line}")
        print()

    router.live_for = live
    n = len(QUESTIONS)
    print(f"Summary over {n} questions (RIGHT = the right answer; TEAM = goes to the team, nothing wrong said)")
    print(f"  {'way':<24} {'RIGHT':>6} {'EXTRA':>6} {'TEAM':>6} {'WRONG':>6}   {'Rs/msg':>6}  {'avg s':>5} {'slow s':>6} "
          f"{'>1.2s':>5} {'fell':>4}")
    for way in ways:
        t, took = tally[way], sorted(times[way])
        avg = sum(took) / len(took) if took else 0.0
        slow = took[int(0.9 * (len(took) - 1))] if took else 0.0  # 9 in 10 picks took this or less
        over = sum(1 for x in took if x > kp.CALL_TIMEOUT_S)
        print(f"  {way:<24} {t['RIGHT']:>6} {t['EXTRA']:>6} {t['TEAM']:>6} {t['WRONG']:>6}   {spent[way] / 100 / n:>6.3f}  "
              f"{avg:>5.1f} {slow:>6.1f} {over:>5} {fallbacks[way]:>4}")
    print("  (Rs/msg counts cached tokens at the full rate; 'slow s' = 9 in 10 picks took this or less, search included;")
    print("   '>1.2s' = too slow for a call; 'fell' = the pick failed or could not be read, so word matching was used)")
    providers.call = real_call
    settings.pick_known_brief = brief_was
    print("\nCheck a few 'right answer' lines above: if a rule picked the wrong items, that question's score is wrong too.")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency", sys.argv[2:] or CHEAPER_PICK_MODELS))
