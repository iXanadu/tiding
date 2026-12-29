"""Test embedding quality and similarity thresholds."""

import time

import numpy as np
import pytest

from server.embeddings import embed


def cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


@pytest.mark.asyncio
async def test_embedding_dimension(services):
    vec = await embed("test text")
    assert vec.shape == (768,)


@pytest.mark.asyncio
async def test_similar_concepts_high_similarity(services):
    """Semantically related texts should have high cosine similarity."""
    vec1 = await embed("my location Portland OR home address")
    vec2 = await embed("where do I live")
    sim = cosine_sim(vec1, vec2)
    assert sim > 0.35, f"Expected > 0.35, got {sim}"


@pytest.mark.asyncio
async def test_wife_name_similarity(services):
    vec1 = await embed("wife name Sarah spouse family")
    vec2 = await embed("what is my wife's name")
    sim = cosine_sim(vec1, vec2)
    assert sim > 0.35, f"Expected > 0.35, got {sim}"


@pytest.mark.asyncio
async def test_unrelated_concepts_low_similarity(services):
    """Unrelated texts should have lower similarity."""
    vec1 = await embed("my favorite pizza topping is pepperoni")
    vec2 = await embed("quantum mechanics wave function collapse")
    sim = cosine_sim(vec1, vec2)
    assert sim < 0.5, f"Expected < 0.5 for unrelated, got {sim}"


@pytest.mark.asyncio
async def test_encode_releases_mps_cache(services, monkeypatch):
    """Each encode hands the MPS allocator's cache back (prod grew to 29 GB
    of cached GPU blocks without it). Skipped where the model is not on MPS."""
    import torch
    from server import embeddings
    if embeddings._model.device.type != "mps":
        pytest.skip("model not on MPS")
    calls = []
    real = torch.mps.empty_cache
    monkeypatch.setattr(torch.mps, "empty_cache", lambda: (calls.append(1), real())[1])
    await embed("one")
    await embeddings.embed_batch(["two", "three"])
    assert len(calls) == 2


def test_embedder_defaults_to_cpu():
    """MPS compiles and keeps a graph per input length, so the heap grows
    without bound in a long-lived server; CPU is the default (2026-09-24)."""
    from server.config import Settings
    assert Settings.model_fields["embed_device"].default == "cpu"


def test_embed_max_seq_length_defaults_to_2048():
    from server.config import Settings
    assert Settings.model_fields["embed_max_seq_length"].default == 2048


def _padding(n: int, topic: str) -> str:
    unit = topic + " The shift continued without a change to standing procedure. "
    return (unit * ((n // len(unit)) + 2))[:n]


def _place(total: int, fact: str, at: int, topic: str) -> str:
    insert = f" {fact} "
    body = max(0, total - len(insert))
    pad = _padding(body, topic)
    at = min(max(0, at), body)
    return pad[:at] + insert + pad[at:]


def _rank_first(query: np.ndarray, target: np.ndarray, others: list[np.ndarray]) -> bool:
    def sim(a, b):
        return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    score = sim(query, target)
    return all(score > sim(query, other) for other in others)


@pytest.mark.asyncio
async def test_50k_embed_completes_within_one_second(services):
    text = _padding(50_000, "A coastal lighthouse keeper logs tides and lamp oil.")
    t0 = time.perf_counter()
    vec = await embed(text)
    elapsed = time.perf_counter() - t0
    assert vec.shape == (768,)
    assert elapsed <= 1.0, f"50k embed took {elapsed:.3f}s, bound is 1.0s"


@pytest.mark.asyncio
async def test_long_memory_recall_inside_2048_window(services):
    """Semantic search covers about the first 11k characters (2048 tokens).

    Last-third content is out of the vector by design; trigram still scores
    the whole value. Case 2 sits at 6-8k characters: 512 tokens would drop
    it (~2.8k chars) and 2048 keeps it.
    """
    from server import embeddings
    from server.config import settings

    assert embeddings._model.max_seq_length == settings.embed_max_seq_length == 2048

    prefix_fact = (
        "Standing order for the vault: the combination is cobalt-orchid-417. "
        "Staff must speak the combination only at the inner vault door."
    )
    mid_fact = (
        "The wetland plot id is golden-marsh-6. Stakes there are numbered "
        "clockwise from the sluice, and samples go in the green vials only."
    )
    distractors = [
        "A city bakery times proofing dough and rotates trays of rye loaves.",
        "An alpine botanist catalogues lichen on granite above the treeline.",
        "A subway dispatcher tracks delays, switch failures, and crowd loads.",
    ]
    # Same filler so rank-1 is the fact, not a unique topic essay. 7k chars
    # is past a 512-token window (~2.8k chars) and inside 2048 (~11k chars).
    filler = "Routine warehouse notes follow. Pallets were counted and restacked."
    prefix_doc = _place(50_000, prefix_fact, 200, filler)
    mid_doc = _place(50_000, mid_fact, 7_000, filler)
    other_docs = [_place(50_000, fact, 7_000, filler) for fact in distractors]
    prefix_vec, mid_vec, *other_vecs = await embeddings.embed_batch(
        [prefix_doc, mid_doc, *other_docs]
    )
    q_prefix = await embed("What is the vault combination?")
    q_mid = await embed("What is the wetland plot id?")
    assert _rank_first(q_prefix, prefix_vec, [mid_vec, *other_vecs])
    assert _rank_first(q_mid, mid_vec, [prefix_vec, *other_vecs])


@pytest.mark.asyncio
async def test_normal_and_standby_loaders_set_the_same_window(monkeypatch):
    from server import embeddings
    from server.config import settings

    class Loaded:
        max_seq_length = 8192

    monkeypatch.setattr(settings, "embed_max_seq_length", 2048)
    monkeypatch.setattr(embeddings, "SentenceTransformer", lambda *a, **k: Loaded())
    monkeypatch.setattr(embeddings.torch, "set_num_threads", lambda n: None)

    normal = embeddings._load_transformer(device="cpu", local_files_only=False)
    standby = embeddings._load_standby_model()
    assert normal.max_seq_length == standby.max_seq_length == 2048
