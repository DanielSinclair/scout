# Connect an AI assistant to Scout

Scout is a remote MCP server (Streamable HTTP). Any Scout instance works the same way; this page uses the public
instance. For your own server, swap in your `RW_PUBLIC_URL`.

```
https://scout.danielsinclair.me/mcp
```

- **No account and no key.** Anonymous callers get the read-only tools, answered mostly from data the collector
  already gathered (chain controls, closures, NWS alerts, forecasts, road sensors, camera frames).
- **Feedback tools** (the only public tools that write): `report_issue` when something is broken or the data looks
  wrong or missing (say what you saw vs what Scout said), `request_route` to ask for a new drive, and `request_data`
  to ask for missing data, e.g. "cameras on US-395". Each returns a short spoken confirmation with a reference
  number. Don't include personal info. Limits: a few per minute and 10 per hour per client.
- **Admin tools** (watches, route and provider edits, requests, raw SQL) need the owner's token:
  `Authorization: Bearer <RW_ADMIN_TOKEN>`. Without it they are not offered or refuse.
- Camera images can appear inline or as immutable `/f/...` links. Use the returned URL as supplied, including any signature.
  Images are always the camera's native resolution (`?w=` is ignored); thumbnails are the same image scaled by CSS. A `/cam/<id>/latest.jpg` link follows the newest usable frame.

## Share a view

Open [Sierra and Tahoe](https://scout.danielsinclair.me/r/sierra-tahoe) or send the driver
[a map centered on Donner Pass](https://scout.danielsinclair.me/map?at=39.32,-120.33&z=11).
Region and route links use hyphens, for example `/map?region=pacific-northwest`. Older links redirect.
Scout remembers the view for the tab. **Use my location** is optional and centers the map in your browser.
The map requests tiles for the area you view. Scout does not receive your browser location.

## Grok Bot
1. Open Grok Bot → **Connect apps** → **Add a custom connector**.
2. Type: **Remote MCP (HTTPS)**. URL: `https://scout.danielsinclair.me/mcp`. Authentication: **None**.
3. Save, then ask: *"Using Scout, is I-70 open from Denver to Vail and are chains required?"*

Owners of a Tesla on software 2026.44.25 or later can talk to their Grok Bot from the car. Scout answers start with one short,
speakable sentence, so the reply works by voice.

Admin (owner only): add the header `Authorization: Bearer <RW_ADMIN_TOKEN>` in the connector's custom headers.

## ChatGPT
1. **Settings → Apps & Connectors → Advanced settings → Developer mode** on.
2. **Create** a connector: name `Scout`, URL `https://scout.danielsinclair.me/mcp`, Authentication **No authentication**.
3. In a chat, pick Scout from the tools menu (**+ → More → Scout**) and ask your question.

## Claude (claude.ai, desktop, mobile)
1. **Settings → Connectors → Add custom connector**.
2. Name `Scout`, URL `https://scout.danielsinclair.me/mcp`. Leave OAuth fields empty.
3. Enable it for a chat from the tools menu.

## Claude Code
```bash
claude mcp add --transport http scout https://scout.danielsinclair.me/mcp
# owner/admin:
claude mcp add --transport http scout-admin https://scout.danielsinclair.me/mcp \
  --header "Authorization: Bearer $RW_ADMIN_TOKEN"
```

## Any other MCP client
Point it at `/mcp` with Streamable HTTP and no auth. Quick check from a terminal:
```bash
curl -s https://scout.danielsinclair.me/health
```

## Good first questions
Scout has no default route: every question names a road, pass, region or trip. If it doesn't, Scout asks which one.
- "Is it safe to drive Sacramento to Reno over Donner tomorrow morning?"
- "Do I need chains on Snoqualmie Pass right now?"
- "How is I-70 at the Eisenhower Tunnel and Vail Pass for a Denver to Vail drive?"
- "Show me the Stevens Pass cameras and describe the lanes."
- "Use Scout and build me a live traffic camera HTML page for Donner, then open it in the browser." (`camera_page`:
  open its `page_url`, or build a page from each camera's `latest_image_url`)
- "Open the cameras for my drive from Reno to Sacramento, eastbound order." (`camera_page` with `from_place` / `to_place`)
- "Best time to leave Reno for Incline Village over Mt Rose today?"
- "Which Western passes have winter storm warnings tonight?"
- "Scout says Mt Rose is clear but I'm seeing chain signs. Report that." (`report_issue`)
- "Ask Scout to cover Bend to Boise." (`request_route`)

## When new tools don't show up
Clients cache the tool list when the connector is added. The server runs stateless HTTP sessions, so it cannot push
`notifications/tools/list_changed` to a connected client. After a server update:

- **ChatGPT:** Settings → Apps & Connectors → Scout → **Refresh** (or remove and re-add it).
- **Grok Bot:** remove and re-add the custom connector.
- **Claude / Claude Code:** reconnect the connector, or run `/mcp` and reconnect.

Until then, the long-standing `road_hazards` tool reaches newer layers with `only=road_weather`, `only=pavement`,
`only=refresh` or `only=changelog`.

## Safety
Scout summarizes official sources and camera images. It can be wrong or stale. Official chain controls and closures
always win; check the DOT (Caltrans QuickMap, 511) and obey road signs and officers.
