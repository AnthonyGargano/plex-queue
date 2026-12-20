# Agent context handoffs

Short markdown notes so new chats can continue work without re-deriving everything.

## Location

Everything stays under `.cursor/context/` in this repo.

**Not** on plex-queue library/import HDD roots (`D:\Movies`, `E:\Shows`, kids/anime/doc shelves, trash dirs). Those drives are for media lookups and imports.

## Layout

| Path | Role |
|---|---|
| `LATEST.md` | Current curated handoff (read this first) |
| `INDEX.md` | Chronological list of handoffs / auto snapshots |
| `handoffs/` | Dated curated notes |
| `auto/` | Compaction safety-net snapshots from the hook |

## Hooks

`.cursor/hooks/context_bot.py` (via `.cursor/hooks.json`):

- `sessionStart` / first `beforeSubmitPrompt`: inject a pointer + `LATEST.md`
- `preCompact`: write a redacted transcript excerpt under `auto/`
