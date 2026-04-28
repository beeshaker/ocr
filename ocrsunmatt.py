#sunmatt

import re
import pdfplumber
import configparser
from decimal import Decimal, ROUND_HALF_UP, getcontext

getcontext().prec = 28


class Reader:
    """
    SUNMATT LIMITED POS Receipt + Credit Note template.

    Supports:
      - POS receipts: "BILL # HS-020303" etc
      - Credit notes: "CR # SalR000598" etc

    Important:
      - Unit rates/amounts in the receipt appear NET and VAT is printed separately.
      - DO NOT multiply prices by VAT. We take RATE as unit price and rely on the tax code (1R).
      - Total is taken from printed "TOTAL : x.xx" for accuracy.

    PIN rule:
      - Ignore supplier PIN P051099650L
      - Use other PIN if present
      - Else blank

    Contract:
      - ocr_output(path, usd_rate=None) returns dict with:
          - inv_no or credit_no
          - pin, line_items, total (INT CENTS)
          - total_amount (STRING 2dp)
          - total_cents (INT CENTS)
          - currency, rate, items, items_raw, needs
    """

    PIN_RE = re.compile(r"\bP\d{9}[A-Z]\b")
    BILL_RE = re.compile(r"\bBILL\s*#\s*([A-Z]{2}-\d{6})\b", re.IGNORECASE)
    CR_RE = re.compile(r"\bCR\s*#\s*([A-Za-z0-9_-]+)\b", re.IGNORECASE)
    TOTAL_RE = re.compile(r"\bTOTAL\s*:\s*([0-9,]+\.\d{2})\b", re.IGNORECASE)

    # Optional stronger credit-note heading check (standalone line only)
    CREDIT_NOTE_HEADING_RE = re.compile(r"^\s*CREDIT\s+NOTE\s*$", re.IGNORECASE | re.MULTILINE)

    # Items header
    ITEMS_HEADER_RE = re.compile(r"^\s*Item\s+Qty\s+Rate\s+Amount\s*$", re.IGNORECASE)

    # SUNMATT item line formats (numbers at end of the SAME line):
    # 1) desc ... 1 695.00 695.00     -> qty rate amount
    ITEM_LINE_QTY_RE = re.compile(
        r"^(?P<desc>.+?)\s+(?P<qty>\d+(?:\.\d+)?)\s+(?P<rate>[0-9,]+\.\d{2})\s+(?P<amt>[0-9,]+\.\d{2})\s*$"
    )

    # 2) desc ... 60.00 120.00        -> rate amount (qty missing)
    ITEM_LINE_RATE_RE = re.compile(
        r"^(?P<desc>.+?)\s+(?P<rate>[0-9,]+\.\d{2})\s+(?P<amt>[0-9,]+\.\d{2})\s*$"
    )

    # Code line after each item
    ITEM_CODE_RE = re.compile(r"^\s*\d{7}\s*$")

    # Stop parsing items (anchored start-of-line)
    STOP_RE = re.compile(
        r"^\s*(\*{4,}|PAYMENT\s+MODE|GROSS\s*:|DISCOUNT\s*:|TOTAL\s*:)\b",
        re.IGNORECASE,
    )

    SUPPLIER_PIN_TO_IGNORE = "P051099650L"

    def ocr_output(self, path: str, usd_rate: float | None = None) -> dict:
        config = configparser.ConfigParser(interpolation=None)
        config.read(r"C:\NewAgeOcr\QR\settings.ini")

        all_text = self._extract_text(path)

        # ---------------------------
        # Detect doc type + number
        # FIX:
        # Do NOT classify as credit just because "PAYMENT MODE: CREDIT NOTE"
        # appears in the receipt. Prefer actual document number patterns.
        # ---------------------------
        inv_no = ""
        credit_no = 0

        m_bill = self.BILL_RE.search(all_text)
        m_cr = self.CR_RE.search(all_text)

        if m_bill:
            inv_no = m_bill.group(1)
        elif m_cr:
            credit_no = m_cr.group(1)
        else:
            # fallback only if no explicit document number found
            doc_is_credit = bool(self.CREDIT_NOTE_HEADING_RE.search(all_text))
            if doc_is_credit:
                m = self.CR_RE.search(all_text)
                if m:
                    credit_no = m.group(1)

        # ---------------------------
        # PIN: ignore supplier pin; use other if present
        # ---------------------------
        pins = self.PIN_RE.findall(all_text) or []
        pins_filtered = [p for p in pins if p != self.SUPPLIER_PIN_TO_IGNORE]
        pin = pins_filtered[0] if pins_filtered else ""

        # ---------------------------
        # Line items
        # ---------------------------
        parsed_items = self._parse_items(all_text)

        line_items_txt = ""
        items = []
        items_raw = []

        for it in parsed_items:
            desc = it["desc"]
            qty = it["qty"]  # Decimal
            qty_100 = int((qty * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

            unit_price = it["rate"]  # Decimal
            unit_price_cents = int((unit_price * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

            line_items_txt += f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"

            items.append(
                {
                    "desc": desc,
                    "hscode": None,
                    "qty_100": qty_100,
                    "unit_price_cents_kes_equiv": unit_price_cents,
                    "discount_bp": 0,
                    "line_total_cents_kes_equiv": int(
                        (it["amount"] * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                    ),
                    "vat_percent": 0.0,
                    "vat_code": "R",
                    "currency": "KES",
                    "rate": None,
                }
            )

            items_raw.append(
                {
                    "desc": desc,
                    "qty": str(qty),
                    "rate": str(unit_price),
                    "amount": str(it["amount"]),
                }
            )

        # ---------------------------
        # Total: use printed TOTAL
        # ---------------------------
        total_amount_dec = self._extract_total(all_text)
        total_amount = f"{total_amount_dec:.2f}"
        total_cents = int((total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        if credit_no != 0:
            base = {
                "credit_no": credit_no,
                "pin": pin,
                "line_items": line_items_txt,
                "total": total_cents,
                "total_cents": total_cents,
                "total_amount": total_amount,
            }
        else:
            base = {
                "inv_no": inv_no,
                "pin": pin,
                "line_items": line_items_txt,
                "total": total_cents,
                "total_cents": total_cents,
                "total_amount": total_amount,
            }

        base.update(
            {
                "currency": "KES",
                "rate": None,
                "items": items,
                "items_raw": items_raw,
                "needs": None,
                "total_kes_cents": int(total_cents),
                "total_usd_cents": 0,
                "total_usd_kes_cents": 0,
            }
        )
        return base

    # =============================================================================
    # Internals
    # =============================================================================
    def _extract_text(self, path: str) -> str:
        chunks = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                t = page.extract_text() or ""
                if t.strip():
                    chunks.append(t)
        return "\n".join(chunks)

    def _extract_total(self, text: str) -> Decimal:
        m = self.TOTAL_RE.search(text)
        if m:
            return self._d(m.group(1))

        # fallback: sum parsed amounts
        items = self._parse_items(text)
        s = Decimal("0.00")
        for it in items:
            s += it["amount"]
        return s.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _parse_items(self, text: str) -> list[dict]:
        """
        Parser notes:
          - Handles single item lines glued to TOTAL/GROSS/DISCOUNT text
          - Handles 7-digit item codes appended to the same line
          - If header is missing, falls back to scanning the whole document
        """
        lines = [ln.rstrip("\n") for ln in text.splitlines()]

        def truncate_at_stop_midline(s: str) -> str:
            """
            If STOP keyword appears mid-line, keep only the part before it.
            """
            if not s:
                return ""
            m = re.search(r"(\*{4,}|PAYMENT\s+MODE|GROSS\s*:|DISCOUNT\s*:|TOTAL\s*:)", s, re.IGNORECASE)
            if m and m.start() > 0:
                return s[:m.start()].rstrip()
            return s

        def strip_trailing_code(s: str) -> str:
            """
            If a 7-digit code got appended to the end of an item line, remove it.
            """
            if not s:
                return ""
            return re.sub(r"\s+\d{7}\s*$", "", s).rstrip()

        # -------- Find items start (header) --------
        start = None
        for idx, ln in enumerate(lines):
            if self.ITEMS_HEADER_RE.search((ln or "").strip()):
                start = idx + 1
                break

        scan_from = start if start is not None else 0

        # -------- Find end --------
        end = len(lines)
        if start is not None:
            for idx in range(start, len(lines)):
                if self.STOP_RE.match((lines[idx] or "").strip()):
                    end = idx
                    break
        else:
            for idx in range(scan_from, len(lines)):
                if self.STOP_RE.match((lines[idx] or "").strip()):
                    end = idx
                    break

        items: list[dict] = []
        i = scan_from

        while i < end:
            raw = (lines[i] or "")
            i += 1

            ln = raw.strip()
            if not ln:
                continue

            if self.STOP_RE.match(ln):
                break

            if self.ITEM_CODE_RE.match(ln):
                continue

            ln_work = truncate_at_stop_midline(ln)
            ln_work = strip_trailing_code(ln_work).strip()
            if not ln_work:
                continue

            m1 = self.ITEM_LINE_QTY_RE.match(ln_work)
            if m1:
                desc = self._clean_desc(m1.group("desc"))
                qty = Decimal(m1.group("qty"))
                rate = self._d(m1.group("rate"))
                amt = self._d(m1.group("amt"))

                if i < end and self.ITEM_CODE_RE.match((lines[i] or "").strip()):
                    i += 1

                items.append({"desc": desc, "qty": qty, "rate": rate, "amount": amt})
                continue

            m2 = self.ITEM_LINE_RATE_RE.match(ln_work)
            if m2:
                desc = self._clean_desc(m2.group("desc"))
                rate = self._d(m2.group("rate"))
                amt = self._d(m2.group("amt"))

                qty = Decimal("1")
                if rate > 0:
                    q = (amt / rate)
                    if q == q.to_integral_value() and q > 0:
                        qty = q

                if i < end and self.ITEM_CODE_RE.match((lines[i] or "").strip()):
                    i += 1

                items.append({"desc": desc, "qty": qty, "rate": rate, "amount": amt})
                continue

            # No match -> ignore

        return items

    def _clean_desc(self, desc: str) -> str:
        desc = re.sub(r"\s+", " ", (desc or "").strip())
        desc = re.sub(r"[^0-9A-Za-z\s\-\_\/\.\(\)\&]+", "", desc).strip()
        return desc if desc else "Item"

    def _d(self, s: str) -> Decimal:
        return Decimal(s.replace(",", "").strip())