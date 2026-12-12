# Security policy

## Reporting a vulnerability

Please open a private GitHub security advisory on this repository, or contact the maintainer via GitHub. Do not file a public issue that includes tokens, webhooks, or machine paths.

## What this project stores

| Path | Contents | In git? |
|------|----------|---------|
| `config/tokens.env` | MCP bearer tokens, Discord webhook | **No** (gitignored) |
| `config/terminals.yaml` | Local install paths and MCP URLs | **No** (gitignored) |
| `data/state.json` | Leases, FIFO, activity | **No** (gitignored) |
| `config/*.example*` | Empty templates | Yes |

## Hardening checklist

1. Keep MetaTrader MCP and orchestrator HTTP on **loopback** (`127.0.0.1`) unless you add auth you control.
2. Rotate any token that may have been pasted into chat logs or screenshots.
3. Do not commit real `tokens.env` or machine-specific `terminals.yaml`.
4. Treat Discord webhooks as secrets (`ORCH_DISCORD_WEBHOOK_URL`).
5. After cloning, verify `.gitignore` still excludes `config/tokens.env`, `config/terminals.yaml`, and `data/state.json`.

## Scope

This orchestrator proxies tools to local MetaTrader MCP bridges. It does not implement broker authentication. Protect your MT5 accounts and MCP tokens separately.
