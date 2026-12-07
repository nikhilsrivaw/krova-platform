"""
Can a cheaper model write the WhatsApp reply? Runs the real reply path (shared/ai/agent.py _draft_reply: the business's
own details and knowledge, the live knowledge pick, the reply tool for this business, the made-up-number stop and the
wrong-script retry) for one business, with each reply model side by side on the same questions.

The pick runs once per question (live routes) and every model then answers from the same picked items, so only the
reply model differs. Under each question the picked items are printed with what is on file, so each reply can be checked
by eye against the facts. A model that fails is shown as FAILED - it does not fall back to Claude here.

Ways: a model ref, optionally with "@low"/"@medium" (thinking effort, for gpt-oss), and "#old" for the prompt as it
was before it was trimmed per business (the whole of agent.SYSTEM; on the website, the phone call's SYSTEM_STREAM).
Default: gpt-oss-120b (live) with the old prompt against the trimmed one.

With "web" after the business name it scores the website chat reply instead (agent._buffered_voice with SYSTEM_STREAM,
the reply_web path): gpt-oss-120b with the call's prompt (as before) against the website's own prompt.

Read-only: nothing is saved and nothing is sent. Costs about Rs 15. Run on the server:

    docker compose -f docker-compose.prod.yml exec -T app python - agency < scripts/reply_model_score.py
    docker compose -f docker-compose.prod.yml exec -T app python - agency web < scripts/reply_model_score.py
"""

import asyncio
import sys
import time
from collections import Counter
from types import SimpleNamespace

from sqlalchemy import select

from shared.ai import agent, client, providers, reply_language, router
from shared.ai import context as ctx
from shared.ai import knowledge_pick as kp
from shared.db.models import Business
from shared.db.session import AsyncSessionLocal

WAYS = [
    "bedrock:openai.gpt-oss-120b#old",
    "bedrock:openai.gpt-oss-120b",
]
WEB_WAYS = [
    "bedrock:openai.gpt-oss-120b#old",
    "bedrock:openai.gpt-oss-120b",
]

# A question is a string, or a tuple of turns (student, college, student...).
QUESTIONS = [
    "BCA ki fees kitni hai?",
    "MBA kitne saal ka hai",
    "B.Ed ke liye eligibility kya hai",
    "admission ki last date kya hai",
    "kaun kaun se documents lagenge admission me",
    "12th ke baad kaun se course kar sakte hai",
    "BA ki fees semester wise batao",
    "hostel hai kya",
    "Aadhaar zaroori hai kya admission ke liye",
    "What is the fee for M.Com?",
    "Do you offer B.Sc?",
    "बीसीए की फीस कितनी है?",
    "MBA ki fees kitni hai aur kitne saal ka hai",
    ("BCA hai kya?", "Haan, BCA available hai.", "iski fees kitni hai"),
    ("MBA ke baare me batao", "MBA 2 saal ka course hai.", "eligibility kya hai"),
    "namaste",
    "mera admission confirm hua kya?",
    "fee online pay kar sakte hai kya",
    "Yoga ka diploma hai kya",
    "counselling kab hoti hai January session ki",
    "ABC ID kya hai",
    "Disaster management course ki fees",
    "mujhe call karo",
    "BBA aur BCA me kya fark hai",
]


CHANNEL = {"now": "whatsapp"}


def _turns(question) -> list[dict]:
    lines = question if isinstance(question, tuple) else (question,)
    return [{"channel": CHANNEL["now"], "direction": "inbound" if i % 2 == 0 else "outbound", "text": t}
            for i, t in enumerate(lines)]


async def _web_reply(model: str, c) -> SimpleNamespace:
    """The website reply as the widget gets it: REPLY / ESCALATE, then the words, after the voice guard."""
    done = await agent._buffered_voice(model, c, "reply_web")
    head, _, body = (done._text or "").strip().partition("\n")
    action = "escalate" if head.strip().upper().startswith("ESCALATE") else "reply"
    if done._text == agent.GUARD_FALLBACK_REPLY:
        action = "guarded"
    body = body.strip() or (done._text if action == "guarded" else "")
    return SimpleNamespace(action=action, message=body if action != "escalate" else None,
                           gap=body if action == "escalate" else None, reasoning="")


def _parse(way: str) -> tuple[str, str | None]:
    model, _, effort = way.split("#")[0].partition("@")
    return model, effort or None


def _short(way: str) -> str:
    model, effort = _parse(way)
    return model.split(".", 1)[-1][:14] + (f"@{effort}" if effort else "") + (" old" if way.endswith("#old") else "")


def _on_file(picked: dict | None) -> list[str]:
    if not picked:
        return ["(pick gave nothing - word matching)"]
    if picked.get("everything"):
        return ["ALL (whole list)"]
    shown = []
    for r in picked["rows"] + picked["products"]:
        shown.append(f"{r.get('name', '')[:50]} | price: {str(r.get('price') or '-')[:60]} | {str(r.get('details') or '')[:80]}")
    for a in picked["answers"]:
        shown.append(f"Q {str(a.get('question', ''))[:60]} -> {' '.join(str(a.get('answer') or '').split())[:140]}")
    return shown or ["NONE"]


async def main(name: str, ways: list[str]) -> None:
    live = router.live_for
    effort: dict[str, str | None] = {"now": None}
    real_translate = providers._translate

    def translate(request, model, provider):
        if effort["now"] and "tools" in request:
            request = {**request, "reasoning_effort": effort["now"]}
        return real_translate(request, model, provider)

    providers._translate = translate
    trimmed = (agent.text_rules, agent.web_rules)

    def no_claude():
        raise RuntimeError("the model failed; in this test there is no fall back to Claude")

    client._get_client = no_claude
    spent: list[tuple[str, int, int]] = []
    real_log = client._log_usage

    def log(task, model, usage, paise):
        if task in ("reply_text", "reply_web"):
            spent.append((model, paise, int(getattr(usage, "output_tokens", 0) or 0)))
        real_log(task, model, usage, paise)

    client._log_usage = log

    tally = {w: Counter() for w in ways}
    cost = {w: 0 for w in ways}
    took = {w: 0.0 for w in ways}
    out = {w: 0 for w in ways}

    async with AsyncSessionLocal() as db:
        business = (await db.execute(select(Business).where(Business.name == name))).scalars().first()
        if business is None:
            print(f"No business named {name!r}")
            return
        print(f"{business.name}: {len(QUESTIONS)} questions, ways: {', '.join(_short(w) for w in ways)}\n")
        for question in QUESTIONS:
            c = await ctx.build_anonymous(business.id, _turns(question), db)
            shown_q = " / ".join(question) if isinstance(question, tuple) else question
            print(f"Q: {shown_q}")
            router.live_for = live
            await kp.pick(c, timeout=kp.CHAT_TIMEOUT_S)
            if kp.missing_fact(c):
                print(f"   pick: MISSING ({kp.missing_fact(c)}) -> goes to the team, no reply written\n")
                for w in ways:
                    tally[w]["team (pick)"] += 1
                continue
            for line in _on_file(c.picked):
                print(f"   on file: {line}")
            want = c.expected_script()
            for way in ways:
                model, effort["now"] = _parse(way)
                if way.endswith("#old"):
                    agent.text_rules, agent.web_rules = (lambda c: agent.SYSTEM), (lambda c: agent.SYSTEM_STREAM)
                else:
                    agent.text_rules, agent.web_rules = trimmed
                router.live_for = (lambda m: (lambda task: m if task in ("reply_text", "reply_web") else live(task)))(model)
                spent.clear()
                began = time.monotonic()
                try:
                    draft = await (_web_reply(model, c) if CHANNEL["now"] == "web" else agent._draft_reply(c))
                except Exception as exc:  # noqa: BLE001 - a failure is a result
                    took[way] += time.monotonic() - began
                    tally[way]["FAILED"] += 1
                    print(f"   {_short(way):<20} FAILED {type(exc).__name__}: {str(exc)[:100]}")
                    continue
                seconds = time.monotonic() - began
                took[way] += seconds
                paise = sum(p for _, p, _ in spent)
                cost[way] += paise
                out[way] += sum(o for _, _, o in spent)
                tags = []
                if len(spent) > 1:
                    tags.append("asked twice (wrong script first)")
                if draft.action == "guarded":
                    tags.append("GUARD: a fact not on file, holding line sent")
                    tally[way]["guarded"] += 1
                if draft.gap and agent.NUMBER_NOT_ON_FILE in draft.gap:
                    tags.append("STOPPED: number not on file")
                    tally[way]["made-up number"] += 1
                if draft.action == "reply" and reply_language.mismatched(draft.message, want):
                    tags.append("WRONG SCRIPT")
                    tally[way]["wrong script"] += 1
                tally[way][draft.action] += 1
                said = " ".join((draft.message or f"[{draft.action}: {draft.gap or draft.reasoning}]").split())
                print(f"   {_short(way):<20} Rs{paise / 100:.2f} {seconds:4.1f}s  {said[:300]}"
                      + (f"   <{'; '.join(tags)}>" if tags else ""))
            print()

    router.live_for = live
    agent.text_rules, agent.web_rules = trimmed
    providers._translate = real_translate
    client._log_usage = real_log
    n = len(QUESTIONS)
    print(f"Summary over {n} questions (reply cost only; the pick is the same for every way)")
    for way in ways:
        t = tally[way]
        written = t["reply"] + t["escalate"] + t["no_action"] + t["FAILED"]
        print(f"  {_short(way):<20} reply {t['reply']:>2}  escalate {t['escalate']:>2}  no_action {t['no_action']:>2}  "
              f"FAILED {t['FAILED']:>2}  guarded {t['guarded']:>2}  wrong script {t['wrong script']:>2}  made-up number {t['made-up number']:>2}  "
              f"| Rs/reply {cost[way] / 100 / max(written, 1):.3f}  avg {took[way] / max(written, 1):.1f}s  "
              f"avg out {out[way] // max(written, 1)} tokens")
    print("\nRead the replies above against the 'on file' lines: a fact in a reply that is not on file is a made-up fact.")


if __name__ == "__main__":
    args = sys.argv[2:]
    if args[:1] == ["web"]:
        CHANNEL["now"], args = "web", args[1:]
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "agency", args or (WEB_WAYS if CHANNEL["now"] == "web" else WAYS)))
