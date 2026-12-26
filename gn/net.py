"""Bounded HTTP without redirects."""

import sqlite3
from typing import NamedTuple

import aiohttp

LIMIT = 4 * 1024 * 1024
ERRORS = (
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OSError,
    aiohttp.ClientError,
    sqlite3.Error,
)


class Reply(NamedTuple):
    status: int
    text: str
    retry_after: str = ""


async def request(method, url, timeout=20, **options):
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http,
        http.request(method, url, allow_redirects=False, **options) as res,
    ):
        retry_after = res.headers.get("Retry-After", "")
        if res.status != 200:
            return Reply(res.status, "", retry_after)
        body = bytearray()
        async for part in res.content.iter_chunked(65536):
            body += part
            if len(body) > LIMIT:
                raise ValueError("response too large")
        return Reply(200, body.decode("utf-8", errors="replace"), retry_after)
