# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue: use **Report a vulnerability** on the
repository's Security tab (GitHub private vulnerability reporting).

Include what you found, how to reproduce it, and what an attacker could do with it. You should get a reply within a
few days. Please give us a reasonable time to fix the problem before you disclose it.

## Scope

In scope: the code in this repository (the MCP/HTTP server in `service/`, the Cloudflare Worker in `worker/`, the
collectors in `tools/`, and the deploy scripts in `deploy/`), and the public instance it runs.

Out of scope: the third-party data sources Scout reads (state DOT 511 sites, Caltrans, NWS and others). Report
problems with those to their owners. Please don't load-test or scan the public instance; run your own copy instead
(see `docs/SETUP.md`).

## Running your own instance

- Secrets live only in the environment (`/etc/route-watch.env`, mode 640, or a local `.env`). Never commit them:
  `.env`, `.dev.vars` and `*.pem` are gitignored, and `.env.example` lists every setting with empty values.
- Keep the server bound to `127.0.0.1` (`RW_HOST`) behind a tunnel or TLS reverse proxy.
- Admin tools need `Authorization: Bearer $RW_ADMIN_TOKEN`; the Worker-only `/internal/*` API needs
  `X-Scout-Origin-Key: $RW_ORIGIN_KEY`. Generate both with `openssl rand -hex 24`.
