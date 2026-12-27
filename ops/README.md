# Scout ops dashboard (local only — never deploy)

Run from the repo root on the Mac: `portless scout-ops uv run ops/serve.py` (or `PORT=8794 uv run ops/serve.py`), then open the URL it prints. Read-only: SSH port-forward to the droplet's admin MCP + read-only `systemctl`/`df`/`free`/`du`/`journalctl`, plus `doctl` and `cf` (needs your SSH key, `doctl auth`, and `RW_ADMIN_TOKEN` in `.env`); it binds 127.0.0.1 only and refuses non-local Host headers.
