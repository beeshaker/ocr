import sqlite3
import time
from pathlib import Path


class StatsStore:
    """
    Stores OCR metrics for reporting.
    Money is stored as INTEGER cents (x100) to avoid floating errors.

    Supports BOTH item formats:
      A) Stats-ready items:
         {desc, hscode, qty, amount_kes_cents, amount_usd_cents, amount_usd_kes_cents}

      B) OCR raw items (from your Reader upgrade):
         {desc, hscode, qty_100, line_total_cents_kes_equiv} (+ payload currency/rate)
    """

    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=30)
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        return con

    def _init_db(self):
        with self._connect() as con:
            con.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                key TEXT PRIMARY KEY,
                time_text TEXT,
                filename TEXT,
                doc_id TEXT,
                doc_type TEXT,
                pin TEXT,

                currency TEXT,          -- 'USD' or 'KES'
                rate REAL,              -- user input for USD invoices else NULL

                total_kes_cents INTEGER DEFAULT 0,
                total_usd_cents INTEGER DEFAULT 0,     -- only for USD invoices, in USD cents
                total_usd_kes_cents INTEGER DEFAULT 0, -- USD invoices converted to KES cents (usd * rate)

                status TEXT,            -- Extracted / Pending Approval / Sent / Done / Failed / Rejected
                created_at INTEGER,
                sent_at INTEGER,
                done_at INTEGER
            );
            """)

            con.execute("""
            CREATE TABLE IF NOT EXISTS job_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_key TEXT NOT NULL,
                desc TEXT,
                desc_key TEXT,          -- normalized for grouping
                hscode TEXT,
                qty REAL,

                amount_kes_cents INTEGER DEFAULT 0,
                amount_usd_cents INTEGER DEFAULT 0,
                amount_usd_kes_cents INTEGER DEFAULT 0,

                FOREIGN KEY(job_key) REFERENCES jobs(key)
            );
            """)

            con.execute("CREATE INDEX IF NOT EXISTS idx_job_items_key ON job_items(job_key);")
            con.execute("CREATE INDEX IF NOT EXISTS idx_job_items_hs ON job_items(hscode);")
            con.execute("CREATE INDEX IF NOT EXISTS idx_job_items_desc_key ON job_items(desc_key);")
            con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);")
            con.commit()

    # ---------------- Normalization helpers ----------------

    @staticmethod
    def _norm_desc(s: str) -> str:
        s = (s or "").strip().lower()
        for ch in ["  ", "\t", "\n", "\r"]:
            s = s.replace(ch, " ")
        s = " ".join(s.split())
        return s

    @staticmethod
    def _safe_float(x, default=0.0) -> float:
        try:
            if x is None:
                return default
            return float(x)
        except Exception:
            return default

    @staticmethod
    def _safe_int(x, default=0) -> int:
        try:
            if x is None:
                return default
            return int(x)
        except Exception:
            try:
                return int(float(x))
            except Exception:
                return default

    def _normalize_items(self, payload: dict) -> list[dict]:
        """
        Accepts either Stats-ready items OR OCR raw items, returns Stats-ready list.
        """
        currency = (payload.get("currency") or "KES").upper()
        rate = payload.get("rate") if currency == "USD" else None
        rate_f = self._safe_float(rate, 0.0) if currency == "USD" else 0.0

        items = payload.get("items") or []
        norm: list[dict] = []

        for i in items:
            desc = (i.get("desc") or "").strip()
            hscode = (i.get("hscode") or "").strip()

            # A) already Stats-ready
            if any(k in i for k in ("amount_kes_cents", "amount_usd_cents", "amount_usd_kes_cents")):
                qty = self._safe_float(i.get("qty"), 0.0)
                norm.append({
                    "desc": desc,
                    "hscode": hscode,
                    "qty": qty,
                    "amount_kes_cents": self._safe_int(i.get("amount_kes_cents"), 0),
                    "amount_usd_cents": self._safe_int(i.get("amount_usd_cents"), 0),
                    "amount_usd_kes_cents": self._safe_int(i.get("amount_usd_kes_cents"), 0),
                })
                continue

            # B) OCR raw item
            qty_100 = self._safe_int(i.get("qty_100"), 0)
            qty = float(qty_100) / 100.0

            # In your OCR upgrade this is the KES-equivalent cents of the line
            line_kes_cents = self._safe_int(
                i.get("line_total_cents_kes_equiv", i.get("line_total_cents", 0)),
                0
            )

            amount_kes_cents = line_kes_cents if currency == "KES" else 0
            amount_usd_kes_cents = line_kes_cents if currency == "USD" else 0

            # Approximate USD cents from converted KES using rate
            amount_usd_cents = 0
            if currency == "USD" and rate_f > 0:
                amount_usd_cents = int(round(amount_usd_kes_cents / rate_f, 0))

            norm.append({
                "desc": desc,
                "hscode": hscode,
                "qty": qty,
                "amount_kes_cents": amount_kes_cents,
                "amount_usd_cents": amount_usd_cents,
                "amount_usd_kes_cents": amount_usd_kes_cents,
            })

        return norm

    # ---------------- Write APIs ----------------

    def upsert_job_from_prepared(self, key: str, payload: dict, status: str = "Extracted"):
        """
        payload is your job payload (from _job_payload_from_prepare)
        expects:
          - payload['currency'] ('USD' or 'KES')
          - payload['rate'] for USD
          - payload['items'] either Stats-ready OR OCR raw
          - payload['total'] OR payload['total_kes_cents'] etc.
        """
        now = int(time.time())

        currency = (payload.get("currency") or "KES").upper()
        rate = payload.get("rate") if currency == "USD" else None

        # Normalize items so totals and inserts are consistent
        items = self._normalize_items(payload)

        # totals: allow fallback from payload, but prefer computed from items
        total_kes_cents = self._safe_int(payload.get("total_kes_cents", payload.get("total", 0)), 0)
        total_usd_cents = self._safe_int(payload.get("total_usd_cents", 0), 0)
        total_usd_kes_cents = self._safe_int(payload.get("total_usd_kes_cents", 0), 0)

        if items:
            total_kes_cents = int(sum(int(i.get("amount_kes_cents") or 0) for i in items))
            total_usd_cents = int(sum(int(i.get("amount_usd_cents") or 0) for i in items))
            total_usd_kes_cents = int(sum(int(i.get("amount_usd_kes_cents") or 0) for i in items))

        with self._connect() as con:
            con.execute("""
                INSERT INTO jobs (
                    key, time_text, filename, doc_id, doc_type, pin,
                    currency, rate,
                    total_kes_cents, total_usd_cents, total_usd_kes_cents,
                    status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    time_text=excluded.time_text,
                    filename=excluded.filename,
                    doc_id=excluded.doc_id,
                    doc_type=excluded.doc_type,
                    pin=excluded.pin,
                    currency=excluded.currency,
                    rate=excluded.rate,
                    total_kes_cents=excluded.total_kes_cents,
                    total_usd_cents=excluded.total_usd_cents,
                    total_usd_kes_cents=excluded.total_usd_kes_cents,
                    status=excluded.status
            """, (
                key,
                payload.get("time"),
                payload.get("filename"),
                payload.get("inv_id") or payload.get("doc_id"),
                payload.get("doc_type") or payload.get("type"),
                payload.get("pin"),
                currency, rate,
                total_kes_cents, total_usd_cents, total_usd_kes_cents,
                status, now
            ))

            # Replace items for this job (simple and safe)
            con.execute("DELETE FROM job_items WHERE job_key=?", (key,))
            for i in items:
                desc = i.get("desc") or ""
                con.execute("""
                    INSERT INTO job_items (
                        job_key, desc, desc_key, hscode, qty,
                        amount_kes_cents, amount_usd_cents, amount_usd_kes_cents
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    key,
                    desc,
                    self._norm_desc(desc),
                    (i.get("hscode") or "").strip(),
                    float(i.get("qty") or 0.0),
                    int(i.get("amount_kes_cents") or 0),
                    int(i.get("amount_usd_cents") or 0),
                    int(i.get("amount_usd_kes_cents") or 0),
                ))

            con.commit()

    def update_status(self, key: str, status: str):
        now = int(time.time())
        s = (status or "").strip().lower()

        is_sent = s.startswith("sent")
        is_done = s.startswith("done")

        with self._connect() as con:
            if is_sent:
                con.execute("UPDATE jobs SET status=?, sent_at=? WHERE key=?", (status, now, key))
            elif is_done:
                con.execute("UPDATE jobs SET status=?, done_at=? WHERE key=?", (status, now, key))
            else:
                con.execute("UPDATE jobs SET status=? WHERE key=?", (status, key))
            con.commit()

    # ---------------- Reporting Queries ----------------

    def get_overview(self) -> dict:
        """
        Returns:
        - invoice count split (USD invoices vs KES invoices)
        - amount totals (KES, USD, and USD->KES converted)
        - avg rate (simple & weighted)
        """
        with self._connect() as con:
            cur = con.execute("""
                SELECT currency, COUNT(*) FROM jobs
                WHERE status != 'Rejected'
                GROUP BY currency
            """)
            counts = {row[0]: row[1] for row in cur.fetchall()}

            row = con.execute("""
                SELECT
                    SUM(CASE WHEN currency='KES' THEN total_kes_cents ELSE 0 END) AS kes_total,
                    SUM(CASE WHEN currency='USD' THEN total_usd_cents ELSE 0 END) AS usd_total,
                    SUM(CASE WHEN currency='USD' THEN total_usd_kes_cents ELSE 0 END) AS usd_as_kes_total
                FROM jobs
                WHERE status != 'Rejected'
            """).fetchone()

            kes_total, usd_total, usd_as_kes_total = row if row else (0, 0, 0)

            avg_rate = con.execute("""
                SELECT AVG(rate) FROM jobs
                WHERE currency='USD' AND rate IS NOT NULL AND status != 'Rejected'
            """).fetchone()[0] or 0.0

            weighted_rate = 0.0
            if usd_total:
                weighted_rate = float(usd_as_kes_total) / float(usd_total)

            return {
                "counts": {
                    "USD_invoices": counts.get("USD", 0),
                    "KES_invoices": counts.get("KES", 0),
                },
                "amounts": {
                    "KES_total_kes_cents": int(kes_total or 0),
                    "USD_total_usd_cents": int(usd_total or 0),
                    "USD_total_as_kes_cents": int(usd_as_kes_total or 0),
                },
                "rates": {
                    "avg_rate_simple": float(avg_rate),
                    "avg_rate_weighted": float(weighted_rate),
                }
            }

    def get_hscode_totals_sent(self, limit: int = 12) -> list[tuple[str, int]]:
        """
        Total amount SENT (Sent/Done) grouped by HS Code in KES cents.
        For USD invoices, uses amount_usd_kes_cents (converted).
        """
        with self._connect() as con:
            rows = con.execute("""
                SELECT
                    COALESCE(NULLIF(TRIM(hscode), ''), 'NO_HS') AS hs,
                    SUM(
                        CASE
                            WHEN j.currency='USD' THEN i.amount_usd_kes_cents
                            ELSE i.amount_kes_cents
                        END
                    ) AS total_kes
                FROM job_items i
                JOIN jobs j ON j.key = i.job_key
                WHERE j.status IN ('Sent', 'Done', 'Sent (waiting DB / overlay)', 'Done (Auto)')
                GROUP BY hs
                ORDER BY total_kes DESC
                LIMIT ?
            """, (limit,)).fetchall()

            return [(r[0], int(r[1] or 0)) for r in rows]

    def get_top_items(self, limit: int = 15) -> list[tuple[str, int]]:
        """
        Total amount grouped by item desc_key (KES cents).
        """
        with self._connect() as con:
            rows = con.execute("""
                SELECT
                    MIN(desc) as label,
                    SUM(
                        CASE
                            WHEN j.currency='USD' THEN i.amount_usd_kes_cents
                            ELSE i.amount_kes_cents
                        END
                    ) AS total_kes
                FROM job_items i
                JOIN jobs j ON j.key = i.job_key
                WHERE j.status != 'Rejected'
                GROUP BY desc_key
                ORDER BY total_kes DESC
                LIMIT ?
            """, (limit,)).fetchall()

            return [(r[0] or "", int(r[1] or 0)) for r in rows]
