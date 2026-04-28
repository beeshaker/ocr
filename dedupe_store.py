import sqlite3
from pathlib import Path
from datetime import datetime


class DedupeStore:
    """SQLite-backed duplicate prevention using sha256(file bytes) as a unique key."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ---------------- Connection
    def _conn(self):
        """
        check_same_thread=False: watchdog thread + UI thread can both read safely.
        row_factory: convenient dict-like access.
        """
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        con.row_factory = sqlite3.Row
        return con

    # ---------------- Schema
    def _init_db(self):
        with self._conn() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sha256 TEXT NOT NULL UNIQUE,
                    filename TEXT,
                    size_bytes INTEGER,
                    first_seen TEXT,
                    status TEXT,
                    last_error TEXT,
                    original_path TEXT,
                    final_path TEXT,
                    last_updated TEXT
                )
                """
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_files(status)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_processed_first_seen ON processed_files(first_seen)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_processed_last_updated ON processed_files(last_updated)")

            con.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    action TEXT NOT NULL,
                    sha256 TEXT,
                    filename TEXT,
                    status_from TEXT,
                    status_to TEXT,
                    note TEXT
                )
                """
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_audit_sha ON audit_log(sha256)")
            con.commit()

    # ---------------- Utils
    @staticmethod
    def _now() -> str:
        return datetime.now().isoformat(timespec="seconds")

    # ---------------- Core
    def try_register(self, sha256: str, filename: str, size_bytes: int, original_path: str) -> bool:
        """
        Return True if newly inserted (not a duplicate); False if already seen.
        """
        now = self._now()
        try:
            with self._conn() as con:
                con.execute(
                    """
                    INSERT INTO processed_files (
                        sha256, filename, size_bytes, first_seen, status, original_path, last_updated
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sha256, filename, size_bytes, now, "Detected", original_path, now),
                )
                con.commit()

            # audit
            self.add_audit(
                action="detected",
                sha256=sha256,
                filename=filename,
                status_from=None,
                status_to="Detected",
                note=f"Detected new file at {original_path}",
            )
            return True

        except sqlite3.IntegrityError:
            # already exists -> update last_updated so we can see it was seen again
            try:
                self.mark_duplicate_seen(sha256, new_path=original_path)
            except Exception:
                pass
            return False
        
    def try_register_v2(self, sha256: str, filename: str, size_bytes: int, original_path: str) -> dict:
        """
        Returns:
        {
            "is_new": bool,
            "is_duplicate": bool,
            "record": dict | None
        }
        """
        now = self._now()
        try:
            with self._conn() as con:
                con.execute(
                    """
                    INSERT INTO processed_files (
                        sha256, filename, size_bytes, first_seen, status, original_path, last_updated
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sha256, filename, size_bytes, now, "Detected", original_path, now),
                )
                con.commit()

            self.add_audit(
                action="detected",
                sha256=sha256,
                filename=filename,
                status_from=None,
                status_to="Detected",
                note=f"Detected new file at {original_path}",
            )
            return {"is_new": True, "is_duplicate": False, "record": self.get_record(sha256)}

        except sqlite3.IntegrityError:
            # already exists
            try:
                self.mark_duplicate_seen(sha256, new_path=original_path)
            except Exception:
                pass

            rec = self.get_record(sha256)
            self.add_audit(
                action="duplicate_detected",
                sha256=sha256,
                filename=filename,
                status_from=rec.get("status") if rec else None,
                status_to=rec.get("status") if rec else None,
                note=f"Duplicate detected at {original_path}",
            )
            return {"is_new": False, "is_duplicate": True, "record": rec}


    def update(
        self,
        sha256: str,
        *,
        status: str | None = None,
        final_path: str | None = None,
        last_error: str | None = None,
    ):
        now = self._now()
        with self._conn() as con:
            con.execute(
                """
                UPDATE processed_files
                   SET status = COALESCE(?, status),
                       final_path = COALESCE(?, final_path),
                       last_error = COALESCE(?, last_error),
                       last_updated = ?
                 WHERE sha256 = ?
                """,
                (status, final_path, last_error, now, sha256),
            )
            con.commit()

    # ---------------- Duplicate helpers
    def get_record(self, sha256: str) -> dict | None:
        """
        Fetch an existing processed_files record by sha256.
        Returns dict or None if not found.
        """
        with self._conn() as con:
            row = con.execute(
                """
                SELECT sha256, filename, size_bytes, first_seen, status, last_error,
                       original_path, final_path, last_updated
                  FROM processed_files
                 WHERE sha256 = ?
                """,
                (sha256,),
            ).fetchone()

        if not row:
            return None

        return {
            "sha256": row["sha256"],
            "filename": row["filename"],
            "size_bytes": row["size_bytes"],
            "first_seen": row["first_seen"],
            "status": row["status"],
            "last_error": row["last_error"],
            "original_path": row["original_path"],
            "final_path": row["final_path"],
            "last_updated": row["last_updated"],
        }

    def mark_duplicate_seen(self, sha256: str, new_path: str | None = None):
        """
        Update last_updated when the same file is seen again.
        """
        now = self._now()
        with self._conn() as con:
            con.execute(
                """
                UPDATE processed_files
                   SET last_updated = ?,
                       original_path = COALESCE(?, original_path)
                 WHERE sha256 = ?
                """,
                (now, new_path, sha256),
            )
            con.commit()

    def format_duplicate_message(self, sha256: str, filename_fallback: str | None = None) -> str:
        """
        Build the exact text you want to display in UI/log for duplicates.
        """
        rec = self.get_record(sha256)
        if not rec:
            fn = filename_fallback or "Unknown file"
            return f"[DUPLICATE] {fn} skipped — already processed (record not found). SHA256={sha256}"

        fn = rec.get("filename") or filename_fallback or "Unknown file"
        when = rec.get("first_seen") or "unknown"
        last = rec.get("last_updated") or "unknown"
        status = rec.get("status") or "unknown"
        old_path = rec.get("original_path") or "unknown"

        return (
            f"[DUPLICATE] {fn} skipped — already processed on {when}\n"
            f"           Status: {status}\n"
            f"           Last seen: {last}\n"
            f"           Previous path: {old_path}\n"
            f"           SHA256: {sha256}"
        )

    def log_duplicate_event(self, sha256: str, filename: str | None = None, note: str | None = None):
        """
        Optional: write a duplicate occurrence into audit_log.
        """
        msg = note or self.format_duplicate_message(sha256, filename_fallback=filename)
        self.add_audit(
            action="duplicate_seen",
            sha256=sha256,
            filename=filename,
            status_from=None,
            status_to=None,
            note=msg,
        )

    # ---------------- Audit
    def add_audit(
        self,
        action: str,
        sha256: str | None = None,
        filename: str | None = None,
        status_from: str | None = None,
        status_to: str | None = None,
        note: str | None = None,
    ):
        """Append an audit log row."""
        ts = self._now()
        with self._conn() as con:
            con.execute(
                """
                INSERT INTO audit_log (ts, action, sha256, filename, status_from, status_to, note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, action, sha256, filename, status_from, status_to, note),
            )
            con.commit()
