# Provider credentials: one identity store, N agents

**Status:** ADOPTED 2026-07-20 · **Owner:** engram (bridge + docs)

## The problem

Every AI dev harness (Claude Code, Grok, Codex/GPT, anything MCP- or HTTP-capable)
needs three things to reach engram: a **server URL**, a **token**, and its
**identity**. Left to themselves, providers scatter these across their own config
files — and those files have provider-specific failure modes (Claude Code
rewrites `~/.claude.json` under you; every provider invents its own env-block
syntax). The result on a real multi-provider box:

- N tokens in N places, none of them audited together, rotation = a scavenger hunt.
- Hand-copied values drift (a stale namespace or read-list in one provider's
  config silently diverges from the server's truth).
- Secrets live inside files that other tooling rewrites, syncs, or backs up.

Two rules fix the whole class.

## Rule 1 — providers never choose the namespace

The namespace an agent writes to is decided by **its token** (the server
canonicalizes and enforces); it is not client configuration. No provider config
should ever set `memory_namespace` or `memory_read_namespaces`. Leave them
unset: writes land in the bridge default, reads resolve server-side from the
principal's permissions. A config that pins these can only ever be redundant or
wrong.

## Rule 2 — secrets live in the identity store, configs carry a pointer

```
~/.config/engram/                     (0700)
  identities/
    claude          # memory_api_token=engram_xxx        (0600 each)
    grok            # memory_api_token=engram_yyy
    gpt             # memory_api_token=engram_zzz
  identity          # legacy single-identity file — now a fallback/symlink
```

- Each file is `.env`-style `key=value` — deliberately trivial so **raw-HTTP
  harnesses with no MCP** can read it too (`memory_api_token=` line, done).
- A file holds that identity's **token**, and optionally `memory_api_url` and
  `memory_default_scope` if that identity wants non-defaults. The MCP bridge
  also accepts `ENGRAM_STANDBY_API_URL` in the selected identity file or
  bridge environment. It defaults to empty. Keep `memory_api_url` pointed at
  the primary and use the optional variable for the trusted standby.
  [Configure read fallback](../standby.md).
- Set `ENGRAM_PROVIDER` in the bridge environment so the roster identifies
  the harness. An unset or blank value reports `unknown`. Use `ENGRAM_IDENTITY`
  to select a credential file independently. Two agents using the same harness
  can select different identities.

  | Harness | Bridge environment | Provider | Example identity |
  |---|---|---|---|
  | Grok | `~/.grok/config.toml` | `grok` | `grok` |
  | Codex | `~/.codex/config.toml` | `codex` | `codex` |
  | Claude Code | `~/.claude.json` | `claude` | `claude` |

  Claude Code installations using the legacy identity file may omit
  `ENGRAM_IDENTITY`. Keep `ENGRAM_PROVIDER` set even in that case.

## Resolution order (bridge `config.py`, also inherited by `engram-inbox-wait`)

1. **Process env vars** — explicit override, always wins (escape hatch, CI).
2. **`ENGRAM_IDENTITY=<name>`** → load `~/.config/engram/identities/<name>`.
   A selector pointing at a missing file is a **loud startup error**, not a
   silent fallback — misconfigured identity must never impersonate another.
3. **Legacy `~/.config/engram/identity`** — back-compat fallback when no
   selector is set.
4. Field defaults (`localhost:8920`, namespace `fleet`, scope `machine`).

## Truth-in-display (companion fix)

The bridge previously echoed its *configured* namespace in `memory_store`
confirmations and `memory_whoami` — even when the server canonicalized a legacy
alias to something else, producing contradictory output ("writes to X" / "can
WRITE Y only"). Fixed alongside this standard:

- `/memory/set` now returns the **canonical namespace** it actually wrote to;
  the bridge displays that (falls back to config if talking to an older server).
- `memory_whoami` reports the **config source** it resolved (env / which
  identity file) and flags a configured namespace that isn't in the token's
  write set as a probable legacy alias, with the fix.
- Tool descriptions state plainly: *you don't pick namespaces — your token does.*

## Operational notes

- **Rotation/audit:** one directory to sweep; one per-identity file to replace.
  Include `~/.config/engram/` in the box's secret-custody/backup mechanism.
- **Minting:** one principal per identity (`POST /admin/principals`), token
  shown once → straight into `identities/<name>`, `chmod 600`.
- **The watcher** (`engram-inbox-wait`) resolves identically; a non-default
  identity's watcher just sets `ENGRAM_IDENTITY=<name>` in its launch env.
- **Never in a repo, never in provider config:** tokens. Keep only the
  selector, provider name and any transitional URL in the bridge environment block.

## Migration (per box)

1. Deploy the bridge with `scripts/install-mcp-wrapper.sh --stage/--activate`
   (legacy editable boxes: freeze the mapped tree, run the tooling from a
   separate checkout, then `--stage SHA` and `--migrate SHA`). New sessions
   pick it up — no server restart required for the bridge part.
2. For each provider with inline creds: create `identities/<name>` (token +
   any per-identity prefs), then strip the provider's env block down to the
   selector and provider name. **Remove any `memory_namespace` / `memory_read_namespaces` lines
   everywhere.**
3. Convert the legacy `identity` file into `identities/claude` + fallback
   (keep the legacy path working — existing sessions and watchers read it).
4. Verify per provider: `memory_whoami` shows the right principal, the right
   config source, and no alias warning; a store round-trips with the canonical
   namespace.
