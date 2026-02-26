#!/usr/bin/env python3
"""recall — Search and browse past Claude Code conversations."""

import argparse
import json
import os
import re
import sqlite3
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path.home() / ".claude" / "recall.db"
CLAUDE_DIR = Path.home() / ".claude"
PROJECTS_DIR = CLAUDE_DIR / "projects"
HISTORY_FILE = CLAUDE_DIR / "history.jsonl"


def get_db():
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            project TEXT,
            started_at TEXT,
            ended_at TEXT,
            message_count INTEGER,
            summary TEXT,
            file_path TEXT,
            file_mtime REAL
        );

        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            content TEXT,
            timestamp TEXT,
            FOREIGN KEY (session_id) REFERENCES sessions(id)
        );

        CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
        CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            content,
            content_rowid='rowid'
        );

        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY,
            topic TEXT,
            content TEXT,
            source_session TEXT,
            created_at TEXT
        );
    """)
    db.commit()


def extract_text_content(message):
    """Extract human-readable text from a message, skipping tool calls/results/thinking."""
    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "").strip()
                if text:
                    parts.append(text)
        return "\n".join(parts)
    return ""


def project_name_from_path(project_dir_name):
    """Convert '-home-stathis-secbutler' to 'secbutler', etc."""
    # The directory name is the project path with / replaced by -
    # e.g. '-home-stathis' -> '~', '-home-stathis-secbutler' -> 'secbutler'
    parts = project_dir_name.split("-")
    # Skip leading empty + 'home' + username -> ['', 'home', 'stathis', ...]
    if len(parts) >= 4:
        return "-".join(parts[3:])
    # Just the home directory
    return "~"


def parse_jsonl_file(file_path):
    """Parse a conversation JSONL file, yielding (type, data) tuples."""
    session_id = None
    messages = []
    first_ts = None
    last_ts = None
    project = None

    with open(file_path, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            msg_type = obj.get("type", "")

            # Skip non-message types
            if msg_type not in ("user", "assistant"):
                continue

            if session_id is None:
                session_id = obj.get("sessionId", Path(file_path).stem)

            if project is None:
                cwd = obj.get("cwd", "")
                if cwd:
                    project = cwd

            ts = obj.get("timestamp", "")
            if ts:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts

            msg = obj.get("message", {})
            role = msg.get("role", msg_type)
            text = extract_text_content(msg)
            uuid = obj.get("uuid", "")

            if text:
                messages.append({
                    "id": uuid,
                    "role": role,
                    "content": text,
                    "timestamp": ts,
                })

    return {
        "session_id": session_id or Path(file_path).stem,
        "project": project,
        "started_at": first_ts,
        "ended_at": last_ts,
        "messages": messages,
    }


def load_history_summaries():
    """Load session summaries from history.jsonl."""
    summaries = {}
    if not HISTORY_FILE.exists():
        return summaries
    with open(HISTORY_FILE, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = obj.get("sessionId", "")
            display = obj.get("display", "")
            project = obj.get("project", "")
            if sid and display:
                # Keep first meaningful display text per session
                if sid not in summaries or len(display) > len(summaries[sid].get("display", "")):
                    summaries[sid] = {"display": display, "project": project}
    return summaries


def discover_jsonl_files():
    """Find all conversation JSONL files."""
    files = []
    if PROJECTS_DIR.exists():
        for project_dir in PROJECTS_DIR.iterdir():
            if not project_dir.is_dir():
                continue
            for jsonl_file in project_dir.glob("*.jsonl"):
                files.append((jsonl_file, project_dir.name))
    return files


def cmd_index(args):
    """Index all JSONL conversation files."""
    db = get_db()
    init_db(db)

    # Load history summaries
    summaries = load_history_summaries()

    # Get existing sessions with mtimes for incremental indexing
    existing = {}
    for row in db.execute("SELECT id, file_path, file_mtime FROM sessions"):
        existing[row["file_path"]] = (row["id"], row["file_mtime"])

    files = discover_jsonl_files()
    indexed = 0
    skipped = 0
    errors = 0

    for jsonl_file, project_dir_name in files:
        file_path = str(jsonl_file)
        mtime = jsonl_file.stat().st_mtime

        # Skip if unchanged
        if file_path in existing and existing[file_path][1] == mtime:
            skipped += 1
            continue

        try:
            data = parse_jsonl_file(jsonl_file)
        except Exception as e:
            print(f"  error: {jsonl_file.name}: {e}", file=sys.stderr)
            errors += 1
            continue

        if not data["messages"]:
            skipped += 1
            continue

        session_id = data["session_id"]
        project = project_name_from_path(project_dir_name)

        # Get summary from history or first user message
        summary = None
        if session_id in summaries:
            summary = summaries[session_id]["display"]
        if not summary:
            for msg in data["messages"]:
                if msg["role"] == "user":
                    summary = msg["content"][:200]
                    break

        # Delete old data if re-indexing
        if file_path in existing:
            old_id = existing[file_path][0]
            # Delete FTS entries for old messages
            db.execute("""
                DELETE FROM messages_fts WHERE rowid IN (
                    SELECT rowid FROM messages WHERE session_id = ?
                )
            """, (old_id,))
            db.execute("DELETE FROM messages WHERE session_id = ?", (old_id,))
            db.execute("DELETE FROM sessions WHERE id = ?", (old_id,))

        # Insert session
        db.execute("""
            INSERT OR REPLACE INTO sessions (id, project, started_at, ended_at,
                message_count, summary, file_path, file_mtime)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            session_id, project, data["started_at"], data["ended_at"],
            len(data["messages"]), summary, file_path, mtime,
        ))

        # Insert messages and FTS entries
        for msg in data["messages"]:
            db.execute("""
                INSERT OR REPLACE INTO messages (id, session_id, role, content, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (msg["id"], session_id, msg["role"], msg["content"], msg["timestamp"]))

            # Get the rowid for FTS
            rowid = db.execute("SELECT rowid FROM messages WHERE id = ?", (msg["id"],)).fetchone()
            if rowid:
                db.execute("""
                    INSERT OR REPLACE INTO messages_fts (rowid, content) VALUES (?, ?)
                """, (rowid[0], msg["content"]))

        indexed += 1

    db.commit()
    db.close()

    total_sessions = indexed + skipped
    print(f"Indexed {indexed} sessions ({skipped} unchanged, {errors} errors)")
    print(f"Total: {total_sessions} sessions")


def cmd_search(args):
    """Full-text search across all conversations."""
    query = " ".join(args.query)
    if not query:
        print("Usage: recall search <query>", file=sys.stderr)
        sys.exit(1)

    db = get_db()

    # FTS5 search
    rows = db.execute("""
        SELECT m.session_id, m.role, m.content, m.timestamp,
               s.project, s.started_at, s.summary,
               snippet(messages_fts, 0, '>>>', '<<<', '...', 40) as snippet
        FROM messages_fts
        JOIN messages m ON messages_fts.rowid = m.rowid
        JOIN sessions s ON m.session_id = s.id
        WHERE messages_fts MATCH ?
        ORDER BY rank
        LIMIT ?
    """, (query, args.limit)).fetchall()

    if not rows:
        print(f"No results for: {query}")
        return

    # Group by session
    sessions = {}
    for row in rows:
        sid = row["session_id"]
        if sid not in sessions:
            sessions[sid] = {
                "project": row["project"],
                "started_at": row["started_at"],
                "summary": row["summary"],
                "matches": [],
            }
        sessions[sid]["matches"].append({
            "role": row["role"],
            "snippet": row["snippet"],
            "content": row["content"],
        })

    # Display
    for sid, info in sessions.items():
        date = format_date(info["started_at"])
        project = info["project"] or "?"
        summary = info["summary"] or ""
        short_id = sid[:8]

        print(f"\033[1m[{date}]\033[0m {short_id} \033[36m({project})\033[0m")
        if summary:
            print(f"  \033[2m{truncate(summary, 80)}\033[0m")

        for match in info["matches"][:3]:  # Show up to 3 matches per session
            snippet = match["snippet"].replace(">>>", "\033[33m").replace("<<<", "\033[0m")
            role_prefix = ">" if match["role"] == "user" else " "
            print(f"  {role_prefix} ...{snippet}...")
        print()

    db.close()


def cmd_sessions(args):
    """List sessions with summaries."""
    db = get_db()

    query = "SELECT * FROM sessions"
    params = []
    conditions = []

    if args.project:
        conditions.append("project LIKE ?")
        params.append(f"%{args.project}%")
    if args.since:
        conditions.append("started_at >= ?")
        params.append(args.since)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY started_at DESC"

    if args.limit:
        query += " LIMIT ?"
        params.append(args.limit)

    rows = db.execute(query, params).fetchall()

    if not rows:
        print("No sessions found.")
        return

    for row in rows:
        date = format_date(row["started_at"])
        project = row["project"] or "?"
        summary = row["summary"] or "(no summary)"
        msg_count = row["message_count"] or 0
        short_id = row["id"][:8]

        print(f"\033[1m[{date}]\033[0m {short_id} \033[36m({project})\033[0m  [{msg_count} msgs]")
        print(f"  {truncate(summary, 100)}")
        print()

    print(f"{len(rows)} sessions")
    db.close()


def cmd_session(args):
    """View a specific session's conversation."""
    db = get_db()

    # Match by prefix or full id
    session_id = args.id
    row = db.execute(
        "SELECT * FROM sessions WHERE id = ? OR id LIKE ?",
        (session_id, f"{session_id}%")
    ).fetchone()

    if not row:
        print(f"Session not found: {session_id}", file=sys.stderr)
        sys.exit(1)

    date = format_date(row["started_at"])
    project = row["project"] or "?"
    print(f"\033[1mSession:\033[0m {row['id']}")
    print(f"\033[1mProject:\033[0m {project}")
    print(f"\033[1mDate:\033[0m {date}")
    print(f"\033[1mMessages:\033[0m {row['message_count']}")
    if row["summary"]:
        print(f"\033[1mSummary:\033[0m {row['summary']}")
    print(f"\033[2m{'─' * 60}\033[0m")
    print()

    messages = db.execute(
        "SELECT role, content, timestamp FROM messages WHERE session_id = ? ORDER BY rowid",
        (row["id"],)
    ).fetchall()

    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        if role == "user":
            print(f"\033[1;32m> User:\033[0m")
        else:
            print(f"\033[1;34m  Assistant:\033[0m")

        # Wrap and indent content
        for line in content.split("\n"):
            wrapped = textwrap.fill(line, width=100, initial_indent="    ", subsequent_indent="    ")
            print(wrapped)
        print()

    db.close()


def cmd_stats(args):
    """Show statistics."""
    db = get_db()

    session_count = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    message_count = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    user_msgs = db.execute("SELECT COUNT(*) FROM messages WHERE role='user'").fetchone()[0]
    asst_msgs = db.execute("SELECT COUNT(*) FROM messages WHERE role='assistant'").fetchone()[0]

    date_range = db.execute(
        "SELECT MIN(started_at), MAX(started_at) FROM sessions"
    ).fetchone()

    projects = db.execute(
        "SELECT project, COUNT(*) as cnt FROM sessions GROUP BY project ORDER BY cnt DESC"
    ).fetchall()

    print(f"\033[1mSessions:\033[0m  {session_count}")
    print(f"\033[1mMessages:\033[0m  {message_count} ({user_msgs} user, {asst_msgs} assistant)")

    if date_range[0]:
        print(f"\033[1mFrom:\033[0m      {format_date(date_range[0])}")
        print(f"\033[1mTo:\033[0m        {format_date(date_range[1])}")

    if projects:
        print(f"\n\033[1mProjects:\033[0m")
        for p in projects:
            print(f"  {p['project'] or '(unknown)'}: {p['cnt']} sessions")

    # DB size
    db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    print(f"\n\033[1mDB size:\033[0m   {db_size / 1024 / 1024:.1f} MB")

    db.close()


def cmd_topics(args):
    """Show most-discussed topics extracted from session summaries."""
    db = get_db()

    rows = db.execute("SELECT summary FROM sessions WHERE summary IS NOT NULL").fetchall()

    # Simple word frequency from summaries
    word_count = {}
    stop_words = {
        "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did", "will", "would", "could",
        "should", "may", "might", "can", "shall", "to", "of", "in", "for",
        "on", "with", "at", "by", "from", "as", "into", "through", "during",
        "before", "after", "above", "below", "between", "and", "but", "or",
        "not", "no", "nor", "so", "yet", "both", "either", "neither", "each",
        "every", "all", "any", "few", "more", "most", "other", "some", "such",
        "only", "own", "same", "than", "too", "very", "just", "because",
        "this", "that", "these", "those", "i", "me", "my", "we", "our",
        "you", "your", "it", "its", "they", "them", "their", "what", "which",
        "who", "whom", "when", "where", "why", "how", "if", "then", "else",
        "up", "out", "about", "over", "also", "new", "like", "get", "make",
        "let", "lets", "use", "using", "used", "need", "want", "see", "add",
        "now", "one", "two", "still", "here", "there", "file", "files",
    }

    for row in rows:
        words = re.findall(r'[a-zA-Z_][a-zA-Z0-9_.-]*', row["summary"].lower())
        for word in words:
            if word not in stop_words and len(word) > 2:
                word_count[word] = word_count.get(word, 0) + 1

    # Sort by frequency
    sorted_words = sorted(word_count.items(), key=lambda x: -x[1])

    print("\033[1mMost discussed topics:\033[0m\n")
    for word, count in sorted_words[:30]:
        bar = "█" * min(count, 40)
        print(f"  {word:<20} {count:>3}  {bar}")

    db.close()


def cmd_forget(args):
    """Remove a session from the index."""
    db = get_db()

    session_id = args.session_id
    row = db.execute(
        "SELECT id FROM sessions WHERE id = ? OR id LIKE ?",
        (session_id, f"{session_id}%")
    ).fetchone()

    if not row:
        print(f"Session not found: {session_id}", file=sys.stderr)
        sys.exit(1)

    full_id = row["id"]

    # Delete FTS entries
    db.execute("""
        DELETE FROM messages_fts WHERE rowid IN (
            SELECT rowid FROM messages WHERE session_id = ?
        )
    """, (full_id,))
    db.execute("DELETE FROM messages WHERE session_id = ?", (full_id,))
    db.execute("DELETE FROM sessions WHERE id = ?", (full_id,))
    db.commit()

    print(f"Removed session: {full_id}")
    db.close()


# --- Helpers ---

def format_date(ts):
    """Format a timestamp string to a readable date."""
    if not ts:
        return "????-??-??"
    try:
        # ISO format
        if "T" in ts:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d")
        # Unix ms
        if ts.isdigit():
            dt = datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
    except (ValueError, OSError):
        pass
    return ts[:10]


def truncate(text, max_len):
    """Truncate text to max_len, adding ellipsis if needed."""
    text = text.replace("\n", " ").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len - 3] + "..."


def main():
    parser = argparse.ArgumentParser(
        prog="recall",
        description="Search and browse past Claude Code conversations.",
    )
    sub = parser.add_subparsers(dest="command")

    # index
    sub.add_parser("index", help="Index all conversation files (incremental)")

    # search
    p_search = sub.add_parser("search", help="Full-text search conversations")
    p_search.add_argument("query", nargs="+", help="Search query")
    p_search.add_argument("-l", "--limit", type=int, default=50, help="Max results")

    # sessions
    p_sessions = sub.add_parser("sessions", help="List sessions")
    p_sessions.add_argument("-p", "--project", help="Filter by project name")
    p_sessions.add_argument("-s", "--since", help="Show sessions since date (YYYY-MM-DD)")
    p_sessions.add_argument("-l", "--limit", type=int, default=30, help="Max results")

    # session
    p_session = sub.add_parser("session", help="View a session's conversation")
    p_session.add_argument("id", help="Session ID (or prefix)")

    # topics
    sub.add_parser("topics", help="Show most-discussed topics")

    # stats
    sub.add_parser("stats", help="Show statistics")

    # forget
    p_forget = sub.add_parser("forget", help="Remove a session from the index")
    p_forget.add_argument("session_id", help="Session ID (or prefix)")

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    commands = {
        "index": cmd_index,
        "search": cmd_search,
        "sessions": cmd_sessions,
        "session": cmd_session,
        "topics": cmd_topics,
        "stats": cmd_stats,
        "forget": cmd_forget,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
