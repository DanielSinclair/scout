# Third-party logos

Checked 2026-12-26. Only official assets from the owner's own site or GitHub org go in this folder. If an owner's terms don't allow our use, the logo is left out and the page shows the product **name as plain text**. Never swap in a third-party, icon-pack or redrawn logo.

Planned use: a small icon next to the product name in a "works with" setup list, plus a "Not affiliated" line in the footer.

| Product | File(s) | Status |
|---|---|---|
| Model Context Protocol | `mcp.svg`, `mcp-wordmark-light.svg`, `mcp-wordmark-dark.svg` | Included, with conditions (below) |
| Claude (Anthropic) | none | Left out: logos need Anthropic's approval first |
| ChatGPT (OpenAI) | none | Left out: OpenAI asks for words, not logos, and separate permission |
| Grok / Grok Bot (xAI) | none | Left out: couldn't read the guidelines or get an official asset |
| Claude Code | none | Dropped from the page by the owner, so not sourced |

## Model Context Protocol: included

- **Source:** github.com/modelcontextprotocol/modelcontextprotocol, `docs/favicon.svg` (mark on a black rounded square, used as `mcp.svg`) and `docs/logo/light.svg` / `docs/logo/dark.svg` (mark plus "Model Context Protocol" wordmark: black for light backgrounds, white for dark ones). The files are byte-for-byte the official ones, run through svgo (preset-default, `floatPrecision: 3`, `viewBox` kept). That only rounds coordinates; the shapes and colours are unchanged.
- **Licence:** the repo's docs are CC-BY-4.0 and its code is Apache-2.0/MIT. Under the LF Projects trademark policy, an open-source licence does **not** grant trademark rights.
- **Trademark policy:** MCP is "Model Context Protocol a Series of LF Projects, LLC". Policy: https://lfprojects.org/policies/trademark-policy/
  - Use only the official logo files, unaltered. **No colour variations**, nothing laid over the logo, no cropping or combining it with other marks.
  - A logo **may be used as a link to the project** (https://modelcontextprotocol.io). Using a logo on websites or marketing to promote your own product needs written permission (trademarks@lfprojects.org).
  - Word use is fine for true factual statements in the forms "compatible with Model Context Protocol" or "for use with MCP". Never put the mark first ("MCP by Scout"), and never imply sponsorship or endorsement.
  - Don't make the mark more prominent than Scout's own name. Don't use it in Scout's name, logo or domain.
- **Is our use allowed?** Yes, if the MCP icon in the list **links to modelcontextprotocol.io**, stays black-and-white exactly as supplied (no `currentColor` or tinting; pick light or dark by theme), sits no larger than Scout's own branding, and the copy reads "Scout is an MCP server" or "works with any MCP client", not "official" or "certified". For a strictly decorative icon that isn't a link, ask LF first or use text.
- No currentColor version was made on purpose: the policy forbids colour variations.

## Claude (Anthropic): left out

- **Official asset:** the Anthropic press kit (https://www.anthropic.com/press-kit, a ZIP on assets.claude.com) has "Claude Spark - Clay.svg", a Claude logo in Slate, Ivory and One-color, a Claude icon and a Claude Code logo. The press kit itself carries no usage licence.
- **Terms:** Anthropic Trademark Guidelines, effective 1 Aug 2024: https://www.anthropic.com/legal/trademark-guidelines. Key rules:
  - You may use the marks only as Anthropic specifically permits, and **only in materials Anthropic approves beforehand**.
  - No changes to colour, font or proportion. Keep reasonable space on every side. Don't place the mark on a busy background. Don't add a ™ symbol.
  - Nothing that implies sponsorship, endorsement or affiliation.
  - Contact: marketing@anthropic.com. That address is meant for companies with an existing business relationship.
- **Is our use allowed?** **Not without prior approval.** The Claude connector docs (claude.com/docs/connectors) don't grant MCP developers any logo licence either. Use the text "Claude" until Anthropic approves.

## ChatGPT (OpenAI): left out

- **Official asset:** https://openai.com/brand/ offers ChatGPT-logos.zip (a lockup of the Blossom plus the ChatGPT wordmark, black and white) and OpenAI-logos.zip (the Blossom on its own, black and white).
- **Terms (same page, "Trademark Usage Terms" and "Plugins" sections):**
  - Use only as OpenAI expressly authorises. No changes to proportion, colour or shape. The clear space built into each file must stay, so don't crop it. Don't place the logo over busy images. Don't use the Blossom and the wordmark together.
  - Never imply partnership or endorsement. Don't say "powered by", "partnered with" or "official". Make clear the product is independent and not affiliated with, endorsed by or sponsored by OpenAI.
  - For things people add to ChatGPT (plugins and apps, the closest match to an MCP connector): **"Use words rather than OpenAI logos or brand assets"** to say they're available in ChatGPT. Using the ChatGPT or OpenAI logos needs separate permission from OpenAI (partnercomms@openai.com).
- **Is our use allowed?** **No, not without permission.** Text such as "Use Scout in ChatGPT" is fine.

## Grok / Grok Bot (xAI): left out

- **Terms:** xAI's brand guidelines are at https://x.ai/legal/brand-guidelines (now titled "SpaceXSI Brand Guidelines"). The site returns HTTP 403 to automated fetches, so the page couldn't be read in full or its logo files downloaded. Second-hand summaries from search results say: the marks ("Grok" and the company name, plus logos) may be used only to accurately refer to the company or its services; follow the guidelines; contact legal@x.ai before press use. The company has also recently rebranded (xAI to SpaceXAI), so its assets may be changing.
- **Is our use allowed?** **Unknown.** No official asset was obtained. Someone should open the brand page in a browser, read its logo rules and download any official files from that page. Until then, use the text "Grok". No separate Grok Bot mark was found either. If xAI publishes only a Grok mark, check whether its guidelines allow that mark for Grok Bot before reusing it.

## Rules the page must follow (all brands)

1. Products without an approved logo appear as **plain-text names**: no placeholder glyphs or look-alike icons.
2. Footer line, for example: "Scout is an independent open-source project. Not affiliated with, endorsed by or sponsored by Anthropic, OpenAI, xAI or the Model Context Protocol project. Claude, ChatGPT, Grok and Model Context Protocol are trademarks of their respective owners."
3. Wording: "works with", "use Scout in <product>", "compatible with MCP". Never "official", "partner", "powered by", "certified" or "endorsed".
4. Other brands' marks must never look larger or more prominent than Scout's own name and logo.
5. Leave clear space around each logo, put it on a plain background, and don't tint, recolour, crop or add effects.

## Assistant logos
- chatgpt.svg (OpenAI), claude.svg (Claude): from Simple Icons (CC0), https://simpleicons.org. Trademarks of their owners; used only to identify which assistant each setup tab is for.
- grok.svg (Grok): from Lobe Icons (MIT), https://github.com/lobehub/lobe-icons. Trademark of xAI; same identification-only use.
