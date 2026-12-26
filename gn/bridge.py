"""GN as a child process: one JSON request per line in, one JSON reply per line out.

Holds no Discord token and opens no port. Ends when the parent closes stdin.
"""

import asyncio
import json
import os
import sys
import threading

import service

PROTOCOL = 1
LINE_LIMIT = 65536
REPLY_LIMIT = 1024 * 1024
GRACE = 5
IN_FLIGHT = 16


async def serve(core, stdin, stdout):
    loop = asyncio.get_running_loop()
    updates = asyncio.create_task(core.run())
    requests = set()
    # The parent is gone after EOF, so a blocked event loop must not keep us alive.
    deadline = threading.Timer(2 * GRACE, os._exit, (1,))
    deadline.daemon = True

    def send(message):
        stdout.write(json.dumps(message).encode() + b"\n")
        stdout.flush()

    def read():
        line = stdin.readline(LINE_LIMIT + 1)
        if not line:
            deadline.start()
        if len(line) <= LINE_LIMIT:
            return line
        while line and not line.endswith(b"\n"):
            line = stdin.readline(LINE_LIMIT)
        return b"null"  # oversized, answered as an invalid request

    async def answer(line):
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            req = None
        reply = await core.handle(req)
        if len(json.dumps(reply)) >= REPLY_LIMIT:
            reply = {
                "request_id": reply["request_id"],
                "code": "internal",
                "messages": ["GN reply is too large"],
                "sources": [],
            }
        send(reply)

    send({"ready": True, "protocol": PROTOCOL})
    while line := await loop.run_in_executor(None, read):
        while len(requests) >= IN_FLIGHT:
            await asyncio.wait(requests, return_when=asyncio.FIRST_COMPLETED)
        task = asyncio.create_task(answer(line))
        requests.add(task)
        task.add_done_callback(requests.discard)
    if requests:
        await asyncio.wait(requests, timeout=GRACE)
    for task in (updates, *requests):
        task.cancel()
    await asyncio.gather(updates, *requests, return_exceptions=True)
    deadline.cancel()


if __name__ == "__main__":
    pipe, sys.stdout = sys.stdout.buffer, sys.stderr  # stray prints must not mix in
    asyncio.run(serve(service.start(), sys.stdin.buffer, pipe))
