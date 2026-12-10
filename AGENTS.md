# AGENTS.md

Notes for AI coding agents (and humans) working on Desk Deck. Start with `README.md`.

- Stack: Python 3.12 via uv, FastAPI + uvicorn. Phone UI is plain HTML/CSS/JS with no build step. The helper is one
  Swift file built with `swiftc` (`desk-deck helper`).
- Test: `uv run --python 3.12 pytest -q`. Tests never touch the real `~/.claude`, Claude app files or config: the
  fixture points every path at a temp folder through `DESK_DECK_*` environment variables. Keep it that way.
- Manual testing: pair a throwaway device named "QA test" and remove it afterwards; never use a real phone's token.
- Security rules (do not loosen without discussion): the phone may only trigger configured buttons (app, http(s) URL,
  Shortcut); no shell commands and no Claude approvals from the phone. `/admin/api*` and `/hook/claude` stay Mac-only
  (127.0.0.1, local Host header, Origin check). Phone tokens are stored hashed.
- Claude app files (`~/Library/Application Support/Claude`, `~/Library/Logs/Claude`) are read only, never written.
