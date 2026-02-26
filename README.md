# recall

Search and browse past Claude Code conversations. Indexes all JSONL session files under `~/.claude/projects/` into a local SQLite + FTS5 database.

## Setup

```bash
# Add to shell (already in .bashrc)
alias recall='python3 ~/recall/recall.py'

# Build the index
recall index
```

No dependencies — stdlib only (sqlite3, json, argparse, pathlib).

## Commands

```
recall index                          Index all conversations (incremental)
recall search <query>                 Full-text search across all sessions
recall sessions [-p project] [-s date] [-l N]  List sessions
recall session <id-prefix>            View a session's full conversation
recall topics                         Most-discussed topics from summaries
recall stats                          Session/message counts, date range, DB size
recall forget <id-prefix>             Remove a session from the index
```

## Examples

```bash
recall search "BLE confirm packet"
recall sessions --project secbutler --since 2026-02-15
recall session 408cc7fe
recall search "WebSocket" --limit 10
```

## How it works

- Scans `~/.claude/projects/*/` for `*.jsonl` conversation files
- Reads `~/.claude/history.jsonl` for session summaries (first user message)
- Extracts only human-readable text — skips tool_use, tool_result, thinking blocks
- Stores everything in `~/.claude/recall.db` (SQLite with FTS5 full-text index)
- Incremental: tracks file mtime, skips unchanged files on re-index
