"""The meaning search that cuts a long list before the knowledge pick reads it (shared/ai/embeddings.py)."""

import array
import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import embeddings, knowledge_pick as kp, providers, router  # noqa: E402
from shared.db.models import KnowledgeVector  # noqa: E402
from shared.verticals import knowledge_lookup as kl  # noqa: E402
from tests.knowledge.test_knowledge_pick import _Ctx  # noqa: E402

PICK = "bedrock:mistral.mistral-large-3-675b-instruct"
EMBED = "bedrock:cohere.embed-multilingual-v3"
TOPICS = ["hostel", "fees", "dates", "documents"]


def _vec(topic: str) -> array.array:
    """A stand-in meaning: one direction per topic."""
    return array.array("f", [1.0 if t == topic else 0.0 for t in TOPICS])


def _rows(n: int) -> list[dict]:
    """Courses with no shared words, so word matching finds none of them."""
    return [{"name": f"Course{i:03d}", "price": "Rs 1", "details": "dates"} for i in range(n)]


def _ctx(rows, *said):
    knowledge = [
        {"title": "Courses", "content": "", "topic": kl.CATALOGUE_TOPIC, "card": None, "rows": rows},
        {"title": "Rooms to stay", "content": "Yes, for girls and boys.", "topic": None, "card": kl.BANK, "rows": []},
    ]
    return _Ctx(knowledge, [{"channel": "web", "direction": "inbound", "text": t} for t in said])


@pytest.fixture
def setup(monkeypatch):
    state = SimpleNamespace(prompts=[], stored=None, embed_fail=None, fills=[], queries=[], embed_route=EMBED)

    async def call(route, request, **_):
        state.prompts.append(request["messages"][0]["content"])
        return SimpleNamespace(text="NONE", usage=SimpleNamespace(), cost_paise=3)

    async def stored(keys):
        if state.stored is None:  # everything has a vector: the bank answer is about hostels, courses about dates
            return {k: _vec("dates") for k in keys}
        return {k: v for k, v in state.stored.items() if k in keys}

    async def embed(texts, *, query=False, timeout=30.0):
        if state.embed_fail:
            raise state.embed_fail
        state.queries.append(list(texts))
        return [_vec("hostel") for _ in texts]

    monkeypatch.setattr(providers, "call", call)
    monkeypatch.setattr(router, "live_for", lambda task: {kp.TASK: PICK, embeddings.TASK: state.embed_route}.get(task))
    monkeypatch.setattr(kp.client, "_log_usage", lambda *a, **k: None)
    monkeypatch.setattr(embeddings, "_model_for", lambda ref: (ref, embeddings.MODELS["cohere.embed-multilingual-v3"]))
    monkeypatch.setattr(embeddings, "_stored", stored)
    monkeypatch.setattr(embeddings, "embed", embed)
    monkeypatch.setattr(embeddings, "_start_fill", lambda ref, texts: state.fills.append(texts))
    return state


def _listed(prompt: str) -> list[str]:
    block = prompt.split("The list:\n", 1)[1].split("\n\nThe conversation:", 1)[0]
    return block.splitlines()


def _hostel_vectors(state, c):
    """Stored vectors where only the bank answer is about hostels."""
    rows, bank, products = kp.ctx.lookup_items(c)
    texts = [kp._item_text(g, i) for g, i in kp._menu(rows, bank, products).values()]
    state.stored = {embeddings.key(EMBED, t): _vec("hostel" if t.startswith("Rooms") else "dates") for t in texts}


def test_a_long_list_is_cut_to_the_closest_items(setup):
    c = _ctx(_rows(200), "rehne ki jagah hai?")
    _hostel_vectors(setup, c)
    asyncio.run(kp.pick(c))
    listed = _listed(setup.prompts[0])
    assert len(listed) <= embeddings.SHORTLIST_SIZE
    assert listed[0].startswith("1: ")  # numbered afresh
    assert any("Rooms to stay" in line for line in listed)


def test_without_an_embedding_route_the_whole_list_is_read(setup):
    setup.embed_route = None
    asyncio.run(kp.pick(_ctx(_rows(200), "rehne ki jagah hai?")))
    assert len(_listed(setup.prompts[0])) == 201


def test_a_short_list_is_never_searched(setup):
    asyncio.run(kp.pick(_ctx(_rows(10), "rehne ki jagah hai?")))
    assert setup.queries == []
    assert len(_listed(setup.prompts[0])) == 11


def test_a_failed_search_reads_the_whole_list(setup):
    setup.embed_fail = TimeoutError()
    asyncio.run(kp.pick(_ctx(_rows(200), "rehne ki jagah hai?")))
    assert len(_listed(setup.prompts[0])) == 201


def test_a_list_still_being_worked_out_is_read_whole_and_filled(setup):
    setup.stored = {}
    asyncio.run(kp.pick(_ctx(_rows(200), "rehne ki jagah hai?")))
    assert len(_listed(setup.prompts[0])) == 201
    assert setup.fills and len(setup.fills[0]) == 201


def test_a_list_too_long_to_read_whole_is_picked_once_cut(setup):
    c = _ctx(_rows(kp.MENU_LIMIT + 100), "rehne ki jagah hai?")
    _hostel_vectors(setup, c)
    asyncio.run(kp.pick(c))
    assert len(setup.prompts) == 1 and len(_listed(setup.prompts[0])) <= embeddings.SHORTLIST_SIZE


def test_a_too_long_list_with_no_search_still_skips_the_pick(setup):
    setup.embed_route = None
    asyncio.run(kp.pick(_ctx(_rows(kp.MENU_LIMIT + 100), "rehne ki jagah hai?")))
    assert setup.prompts == []


def test_an_item_named_by_its_short_name_is_always_kept(setup):
    rows = _rows(200) + [{"name": "Master of Business Administration (MBA)", "price": "Rs 9", "details": ""}]
    c = _ctx(rows, "MBA fee?")
    _hostel_vectors(setup, c)
    asyncio.run(kp.pick(c))
    assert any("(MBA)" in line for line in _listed(setup.prompts[0]))


def test_what_word_matching_finds_is_always_kept(setup):
    rows = _rows(200) + [{"name": "Bachelor of Pharmacy", "price": "Rs 9", "details": ""}]
    c = _ctx(rows, "pharmacy ki fees")
    _hostel_vectors(setup, c)
    asyncio.run(kp.pick(c))
    assert any("Bachelor of Pharmacy" in line for line in _listed(setup.prompts[0]))


def test_the_search_is_asked_the_message_and_the_recent_turns(setup):
    c = _ctx(_rows(200), "BCA hai kya?", "iski fees kitni hai")
    _hostel_vectors(setup, c)
    asyncio.run(kp.pick(c))
    last, tail = setup.queries[0]
    assert last == "iski fees kitni hai" and "BCA hai kya?" in tail


# ---- one business can never reach another's knowledge ------------------------------------------------------------------

def test_the_vector_table_holds_no_business_and_no_text():
    assert set(KnowledgeVector.__table__.columns.keys()) == {"key", "vector", "created_at"}


def test_a_vector_is_found_only_by_the_text_itself():
    assert embeddings.key(EMBED, "BCA fees") == embeddings.key(EMBED, "BCA fees")
    assert embeddings.key(EMBED, "BCA fees") != embeddings.key(EMBED, "BCA fee")
    assert embeddings.key(EMBED, "BCA fees") != embeddings.key("bedrock:amazon.titan-embed-text-v2:0", "BCA fees")


def test_the_search_only_returns_positions_in_the_list_it_was_given(setup):
    texts = [f"item {i}" for i in range(100)]
    found = asyncio.run(embeddings.shortlist(texts, ["hostel"]))
    assert found and all(0 <= i < len(texts) for i in found) and len(set(found)) == len(found)
    assert len(found) <= embeddings.SHORTLIST_SIZE


def test_new_items_without_a_vector_are_kept(setup):
    texts = [f"item {i}" for i in range(100)]
    setup.stored = {embeddings.key(EMBED, t): _vec("dates") for t in texts[:97]}
    found = asyncio.run(embeddings.shortlist(texts, ["hostel"]))
    assert {97, 98, 99} <= set(found)
    assert setup.fills and set(setup.fills[0].values()) == {"item 97", "item 98", "item 99"}


def test_vectors_are_scaled_so_closeness_is_a_dot_product():
    v = embeddings._unit([3.0, 4.0])
    assert abs(embeddings._closeness(v, v) - 1.0) < 1e-6
    assert embeddings._from_bytes(embeddings._to_bytes(v)) == v


def test_only_a_configured_bedrock_model_is_used(monkeypatch):
    monkeypatch.setattr(providers, "approved", lambda: {"anthropic", "bedrock"})
    monkeypatch.setattr(embeddings.settings, "bedrock_api_key", "k")
    with pytest.raises(embeddings.EmbedRefused):
        embeddings._model_for("sarvam:some-embedder")
    with pytest.raises(embeddings.EmbedRefused):
        embeddings._model_for("bedrock:unknown-embedder")
    assert embeddings._model_for(EMBED)[0] == "cohere.embed-multilingual-v3"


def test_cohere_and_titan_requests_and_answers():
    assert embeddings._body("cohere.embed-multilingual-v3", ["a", "b"], True)["input_type"] == "search_query"
    assert embeddings._body("cohere.embed-multilingual-v3", ["a"], False)["input_type"] == "search_document"
    assert embeddings._vectors("cohere.embed-multilingual-v3", {"embeddings": {"float": [[1, 2]]}}) == [[1, 2]]
    assert embeddings._body("amazon.titan-embed-text-v2:0", ["a"], True)["inputText"] == "a"
    assert embeddings._vectors("amazon.titan-embed-text-v2:0", {"embedding": [1, 2]}) == [[1, 2]]


def test_titan_texts_are_sent_side_by_side_and_come_back_in_order(monkeypatch):
    import httpx

    state = {"now": 0, "most": 0}

    async def handler(request):
        import json as _json

        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        n = float(_json.loads(request.content)["inputText"].split()[1])
        return httpx.Response(200, json={"embedding": [n, 1.0]}, headers={"x-amzn-bedrock-input-token-count": "3"})

    real = httpx.AsyncClient
    monkeypatch.setattr(embeddings.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(embeddings.settings, "bedrock_api_key", "k")
    monkeypatch.setattr(kp.client, "_log_usage", lambda *a, **k: None)
    model = "amazon.titan-embed-text-v2:0"
    found = asyncio.run(embeddings._request(model, embeddings.MODELS[model], [f"item {i}" for i in range(20)], False, 5))
    expected = [embeddings._unit([float(i), 1.0]) for i in range(20)]
    assert all(abs(a[0] - b[0]) < 1e-6 for a, b in zip(found, expected)) and len(found) == 20
    assert 1 < state["most"] <= embeddings.AT_ONCE
