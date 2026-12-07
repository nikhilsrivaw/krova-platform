"""
Does Bedrock's cheaper "flex" tier work for our chat models in Mumbai, and how slow is it?

AWS lists a Flex service tier (lower priority at busy times, priced below Standard) for gpt-oss-120b and gpt-oss-20b,
requested with "service_tier": "flex". Not yet known for us: whether the Mumbai bedrock-mantle endpoint (the one
shared/ai/providers.py uses) accepts it, what the answer says it was served on, and the extra wait. This sends the same
~2,000-token question alternately on the default tier and on flex, and prints for each: status, the tier the answer
reports, seconds, tokens (and any cached tokens). Then one call to gpt-oss-20b to see if it is served here at all.

No customer data is sent (a made-up price list). Costs well under Rs 1. Run on the server:

    docker compose -f docker-compose.prod.yml exec -T app python - < scripts/flex_probe.py
"""

import asyncio
import time

import httpx

from shared.ai import providers
from shared.config.settings import settings

ROUNDS = 5
MODEL = "openai.gpt-oss-120b"
SMALL = "openai.gpt-oss-20b"

ITEMS = "\n".join(f"{i}: Course {i} - fee Rs {10_000 + i * 750} a year, {2 + i % 3} years, seats {40 + i}" for i in range(1, 120))
PROMPT = f"A college lists these courses:\n{ITEMS}\n\nA student asks: 'Course 47 ki fees kitni hai?' Answer in one Hinglish line."


async def _ask(http: httpx.AsyncClient, model: str, tier: str | None) -> str:
    bedrock = providers.PROVIDERS["bedrock"]
    body = {"model": model, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": 1500,
            "reasoning_effort": "low"}
    if tier:
        body["service_tier"] = tier
    headers = {h: v.format(key=settings.bedrock_api_key) for h, v in bedrock.headers}
    began = time.monotonic()
    try:
        response = await http.post(f"{bedrock.base_url}/chat/completions", json=body, headers=headers)
    except Exception as exc:  # noqa: BLE001 - a failure is a result here
        return f"{model:<22} {tier or 'default':<8} ERROR {type(exc).__name__}: {str(exc)[:120]}"
    took = time.monotonic() - began
    if response.status_code != 200:
        return f"{model:<22} {tier or 'default':<8} HTTP {response.status_code} {took:4.1f}s  {response.text[:200]}"
    data = response.json()
    usage = data.get("usage") or {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    said = " ".join(str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").split())
    return (f"{model:<22} {tier or 'default':<8} ok  served={data.get('service_tier')!s:<8} {took:4.1f}s  "
            f"in={usage.get('prompt_tokens')} out={usage.get('completion_tokens')} cached={cached}  {said[:80]}")


async def main() -> None:
    if not settings.bedrock_api_key:
        print("BEDROCK_API_KEY is not set in the app")
        return
    async with httpx.AsyncClient(timeout=60) as http:
        print("default vs flex, alternating:")
        for _ in range(ROUNDS):
            for tier in (None, "flex"):
                print(" ", await _ask(http, MODEL, tier))
        print("\nsame prompt twice in a row (does the answer report cached tokens?):")
        print(" ", await _ask(http, MODEL, None))
        print(" ", await _ask(http, MODEL, None))
        print("\ngpt-oss-20b served here?")
        print(" ", await _ask(http, SMALL, None))
        print(" ", await _ask(http, SMALL, "flex"))
    print("\nRead: 'HTTP 400' on flex = not offered here. 'served=' is what the answer says it ran on (may be blank).")
    print("The real price check is the AWS bill / Cost Explorer: flex usage shows as its own line once used.")


if __name__ == "__main__":
    asyncio.run(main())
