# dfl-groshbot

Fork of darklab8/fl-darkbot (Go Discord bot) with a separate Python module in `gn/`.

## Licence gate

- `LICENSE` and `README.md` forbid processing the original code with neural networks unless its author permits it explicitly. The author, darkwind, gave the fork owner that permission for this fork, AI processing included, as the owner confirmed in December 2026. Read and change upstream code only as far as a task needs.
- Keep the original author's attribution and the link to the licence.

## GN module

- `gn/README.md` is the authority for the bridge contract, configuration, migration and rollback.
- `service.py` holds the four operations and must not import discord. `bridge.py` (child process) and `run.py` (standalone bot) are thin adapters over it.
- `client.go` and `discord.go` are the Go side: they run `bridge.py` and answer `gn-*` interactions. `app/listener` calls `gn.Attach`, `app/settings` reads `GN_DIR` and `GN_PYTHON`. An empty `GN_DIR` must leave Darkbot unchanged.
- `commands.json` defines command names and argument limits for Discord and for request validation. Do not repeat them in code.
- Register commands one by one through `commands.py`. Never use bulk overwrite or `tree.sync`.
- Check roles before reading data, searching or calling a model. Missing configuration denies access.
- Pass player, document and site text through `text.escape`. Never return exception text to users.
- Only a newer successful registry read may clear border entries.
- Tests use synthetic data only: no keys, real player names, forum pages or network.

## Commands

Go, version from `go.mod`, run in the root:

- Test: `go test ./gn`, with `GN_TEST_PYTHON` set to the Python below it also runs the real module
- Vet: `go vet ./gn ./app/listener ./app/settings`

Python 3.12, run inside `gn/`:

- Install: `.venv/Scripts/python.exe -m pip install -r requirements.txt ruff`
- Test: `.venv/Scripts/python.exe -m unittest`
- Lint: `.venv/Scripts/python.exe -m ruff check .`

## Git

- Commit subjects use `type(scope): summary`, for example `add(gn): ...`.
- Never commit `gn/local`, `.env*`, cookies, HTML exports, databases, logs or internal lore.
