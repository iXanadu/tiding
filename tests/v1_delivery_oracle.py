"""Exact-ID drain oracle for v1 snapshot-difference paging.

Drains every page, then one extra empty request, and compares the ID list
with multiplicity. Timing tests share this helper.
"""


async def drain_v1_stream(
    client,
    payload: dict,
    *,
    path: str = "/memory/inbox",
    items_key: str = "messages",
    after_key: str = "mail_after",
    next_key: str = "mail_next",
    more_key: str = "mail_more",
    id_key: str = "id",
):
    seen = []
    ids = []
    token = payload.get(after_key)
    for _ in range(64):
        body = dict(payload)
        if token is not None:
            body[after_key] = token
        r = await client.post(path, json=body)
        assert r.status_code == 200, r.text
        data = r.json()
        batch = data[items_key]
        token = data[next_key]
        if batch:
            seen.extend(batch)
            ids.extend(item[id_key] for item in batch)
        if batch or data.get(more_key):
            continue
        return seen, ids, data
    raise AssertionError("v1 stream did not drain")


async def assert_v1_exact_ids(
    client,
    expected_ids,
    payload: dict,
    *,
    already=(),
    **drain_kwargs,
):
    _seen, ids, empty = await drain_v1_stream(client, payload, **drain_kwargs)
    got = list(already) + ids
    assert got == list(expected_ids), (got, list(expected_ids))
    return got, empty
