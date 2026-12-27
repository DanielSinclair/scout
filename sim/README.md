# Scout car simulator

Test Scout the way a Tesla driver uses it. On the left is a true-to-size Tesla screen with Scout's pages in the car browser. On the right is a "Grok" pane: you type or hold-to-talk, a real agent with Scout's public MCP server attached answers, and the pane shows every tool call and result, then the short spoken reply (read aloud).

## Run (3 commands)

```bash
# 1. Scout itself (dummy tokens, throwaway data dir). Optional first: one collector pass for real data.
RW_DATA=/tmp/scout-data RW_ADMIN_TOKEN=dev uv run service/collector.py --once
RW_DATA=/tmp/scout-data RW_ADMIN_TOKEN=dev uv run service/server.py            # http://localhost:8787

# 2. The simulator
portless scout-sim uv run sim/serve.py                                         # http://scout-sim.localhost:1355

# 3. Open it
open "$(portless get scout-sim)"
```

- **No portless proxy running?** Use `PORT=8790 uv run sim/serve.py` and open http://127.0.0.1:8790.
- **Another Scout:** set `SCOUT_URL=...`, or type it in the page's *Scout* field. This could be `https://scout.danielsinclair.me` once the public, auth-free deploy is live; today it still returns 401.
- **Scout behind portless:** its MCP endpoint checks the Host header, so add the hostname. For example: `portless scout sh -c 'RW_PORT=$PORT RW_PUBLIC_URL=http://scout.localhost:1355 RW_ADMIN_TOKEN=dev uv run service/server.py'`.

## What's on the page

- **Car screen:** the sizes were measured on each car.
  - Model 3/Y is measured: a 1920×1200 panel, with the browser page 1256×706 CSS px parked and 773×601 beside the map while driving, at devicePixelRatio 1.53.
  - Model S/X (2021+), Cybertruck and the portrait S/X are estimates.
  - The iframe is laid out at the car's CSS size, scaled by the pixel ratio, then shrunk to fit your window. Layouts and line wraps therefore match the car.
  - Controls: car model, *Parked / Driving / Full screen*, and pixel ratio 1.53 or 1. The address bar has shortcuts for `/`, `/map`, `/routes` and `/r/sierra_tahoe`.
- **Grok pane:** choose an agent, ask a question or tap a preset, and see the tool calls (🛠 Scout tools, 🔎 Grok's tool search) with their results.
  - URLs in the results can be clicked to open them on the car screen. Camera frame URLs show as thumbnails.
  - The reply is spoken with `speechSynthesis`. Hold 🎙 (or press Space in the empty box) to talk; this uses the browser's SpeechRecognition (Chrome, Edge, Safari).
  - If the agent ends its reply with `SCREEN: <url>`, the sim opens that page in the car browser, the way in-car Grok opens a website. *New chat* starts a fresh conversation. Otherwise follow-ups continue the same session (`grok --resume`).

## Agents

| Mode | What runs | Needs |
|---|---|---|
| `grok` | Your local Grok CLI (Grok Build) headless: `grok -p … --output-format streaming-json`. Scout's `/mcp` is the only allowed MCP server. | `grok` logged in |
| `xai` | A minimal tool loop on the xAI chat-completions API. Tools are listed live from Scout. Camera images go to the model as image parts. | `XAI_API_KEY` (model: `XAI_MODEL`, default `grok-4-latest`) |
| `scripted` | No model: keyword-matches the question to `pass_status` / `route_status` / `camera_frames`, calls them directly and reads the first speakable line. Works offline and shows exactly what Grok would receive. | nothing |

Every model gets the same car-context rules (`CAR_RULES` in `agents.py`):
- the driver is in a Tesla;
- start with one or two short spoken sentences;
- official chain controls and closures override camera images;
- judge any fetched camera images yourself;
- missing data is unknown.

**Grok CLI isolation** follows Glance's TUI:
- The sim writes a project-scoped `.grok/config.toml` in one fixed folder, `~/.cache/scout-sim/grok` (override with `SCOUT_SIM_GROK_DIR`). It is a fixed folder because `--trust` records every folder it trusts in `~/.grok/trusted_folders.toml`.
- Your global `~/.grok/config.toml` is never touched.
- `--permission-mode dontAsk --allow 'MCPTool(scout__*)'` denies every other tool, including MCP servers you configured elsewhere. Shell, file-write, web and image tools are removed. Memory and subagents are off.

## Files

- `serve.py`: Starlette app with these routes:
  - `/` serves the page;
  - `/api/config`;
  - `/api/scout?scout=` reports health and Scout's public tool list;
  - `POST /api/ask {prompt, mode, scout?, session?}` returns a stream of NDJSON events.
- `agents.py`: the three agent backends, the Grok stream parser and the car rules.
- `index.html`: the whole UI, with no build step.
- Tests: `uv run --with pytest --with "mcp>=1.2,<2" pytest -q tests/test_sim.py`
