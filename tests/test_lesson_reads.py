"""LESSON-TREE-1: reads of shared lessons are logged per key, so one bulk
crawl can no longer erase the read history that last_used_at alone keeps."""
from uuid import uuid4

import pytest

from server.services.request_log import is_lesson_key, prune_request_log

def _shared(key):
    return {"namespace": "test", "scope": "shared", "user_id": "global", "key": key}


async def _reads(db_pool, key):
    async with db_pool.acquire() as conn:
        return [r["how"] for r in await conn.fetch(
            "SELECT how FROM lesson_reads WHERE key = $1 ORDER BY id", key)]


@pytest.mark.asyncio
async def test_get_and_search_of_a_lesson_are_logged(client, db_pool):
    word = f"zq{uuid4().hex[:10]}"
    lesson = f"lesson/reads-{word}"
    other = f"note/reads-{word}"
    try:
        for key in (lesson, other):
            r = await client.post("/memory/set", json={**_shared(key), "value": f"{word} text"})
            assert r.is_success, r.text
        got = await client.post("/memory/get", json=_shared(lesson),
                                headers={"X-Engram-Project": "proj-a"})
        assert got.json()["status"] == "ok"
        await client.post("/memory/get", json=_shared(other))
        hits = (await client.post("/memory/search", json={
            "namespace": "test", "scope": "shared", "query": word, "limit": 5})).json()
        assert lesson in [h["key"] for h in hits["results"]]

        assert await _reads(db_pool, lesson) == ["get", "search"]
        async with db_pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT project FROM lesson_reads WHERE key = $1 AND how = 'get'", lesson) == "proj-a"
        assert await _reads(db_pool, other) == []
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM memories WHERE key = ANY($1)", [lesson, other])
            await conn.execute("DELETE FROM lesson_reads WHERE key = ANY($1)", [lesson, other])


@pytest.mark.asyncio
async def test_a_missing_lesson_is_not_logged(client, db_pool):
    key = f"lesson/absent-{uuid4().hex}"
    assert (await client.post("/memory/get", json=_shared(key))).json()["status"] == "not_found"
    assert await _reads(db_pool, key) == []


@pytest.mark.asyncio
async def test_old_lesson_reads_are_pruned_with_the_request_log(db_pool):
    key = f"lesson/old-{uuid4().hex}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO lesson_reads (principal, key, how, created_at) "
            "VALUES (NULL, $1, 'get', NOW() - INTERVAL '40 days'), (NULL, $1, 'get', NOW())", key)
    await prune_request_log(30)
    assert await _reads(db_pool, key) == ["get"]
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM lesson_reads WHERE key = $1", key)


def test_only_lessons_and_the_tree_count():
    assert is_lesson_key("lesson/x") and is_lesson_key("reference/lesson-tree")
    assert not is_lesson_key("reference/pm-guide") and not is_lesson_key("lessons/x")
