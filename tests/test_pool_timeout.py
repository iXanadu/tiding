import asyncio

import pytest


async def test_exhausted_test_pool_fails_fast(db_pool):
    async with db_pool.acquire(), db_pool.acquire():
        async with asyncio.timeout(1.5):
            with pytest.raises(
                pytest.fail.Exception, match=r"Test pool \(size 2\) exhausted.*db_pool_max_size"
            ):
                async with db_pool.acquire():
                    pytest.fail("Unexpected third pool connection")
