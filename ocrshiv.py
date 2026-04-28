# shiv.py
import re
import pdfplumber
from decimal import Decimal, ROUND_HALF_UP, getcontext

getcontext().prec = 28


class Reader:
    """
    Shivtronics Kenya Ltd template (Invoice + Credit Note), KES only.

    Supported samples:
      - Invoice No. 2023122
      - Credit No. 2023123

    Layout characteristics:
      - Header contains Invoice No. or Credit No.
      - Supplier PIN appears as:
            Company PIN Reg. P051565127G
        or
            Company VAT Number P051565127G
      - Customer PIN is also present, but should NOT be used as supplier PIN
      - Line items are in a simple tabular format:
            Item Description Qty Rate Amount
        Example:
            Service Charge for month of January 2026 to March 2026 1 25,000.00 25,000.00
            Service Charge -1 25,000.00 -25,000.00
      - Printed RATE is the unit price to use directly
      - Do NOT add VAT onto unit price
      - Total is taken from the printed Total where possible, else from line sum
    """

    def __init__(self, settings_path=None):
        self.settings_path = settings_path  # kept only for compatibility

        self.invoice_no_re = re.compile(
            r"Invoice\s*No\.\s*([A-Za-z0-9\-\/]+)",
            re.IGNORECASE
        )
        self.credit_no_re = re.compile(
            r"Credit\s*No\.\s*([A-Za-z0-9\-\/]+)",
            re.IGNORECASE
        )

        # Prefer supplier/company PIN, not customer PIN
        self.company_pin_re = re.compile(
            r"(?:Company\s+(?:PIN\s+Reg\.|VAT\s+Number))\s*([A-Z]\d{9}[A-Z])",
            re.IGNORECASE
        )
        self.customer_pin_re = re.compile(
            r"Customer\s+Pin\s+No\.?\s*([A-Z]\d{9}[A-Z])",
            re.IGNORECASE
        )

        self.total_re = re.compile(
            r"\bTotal\s*KES\s*(-?[\d,]+\.\d{2})",
            re.IGNORECASE
        )

        self.vat_summary_line_re = re.compile(
            r"(\d{1,2})%\s*@\s*\d+(?:\.\d+)?%\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})",
            re.IGNORECASE
        )

        # Main row format used by these PDFs:
        # <description text> <qty> <rate> <amount>
        # qty may be -1 or 1
        self.item_row_re = re.compile(
            r"^(?P<desc>.+?)\s+(?P<qty>-?\d+(?:\.\d+)?)\s+(?P<rate>-?[\d,]+\.\d{2})\s+(?P<amount>-?[\d,]+\.\d{2})$"
        )

    def ocr_output(self, path: str, usd_rate: float | None = None) -> dict:
        _ = usd_rate  # kept for compatibility with the wider pipeline

        all_text = self._extract_pdf_text(path)
        lines = [self._normalize_spaces(ln) for ln in all_text.splitlines() if ln.strip()]
        is_credit = bool(re.search(r"\bCredit\s+Note\b", all_text, re.IGNORECASE))

        inv_no = self._find_first_group(self.invoice_no_re, all_text) or ""
        credit_no = self._find_first_group(self.credit_no_re, all_text) or ""

        # Always prefer company/supplier PIN
        pin = self._find_first_group(self.company_pin_re, all_text) or ""
        if not pin:
            # fallback only if company pin somehow absent
            pin = self._find_first_group(self.customer_pin_re, all_text) or ""

        vat_percent = self._extract_vat_percent(all_text)
        line_items_txt = ""
        items = []
        items_raw = []

        parsed_rows = self._extract_item_rows(lines)
        total_from_lines = Decimal("0.00")

        for row in parsed_rows:
            desc = row["desc"]
            qty = row["qty"]
            rate = row["rate"]
            amount = row["amount"]

            qty_100 = int(
                (abs(qty) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            unit_price_cents = int(
                (abs(rate) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            line_total_cents = int(
                (amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )

            total_from_lines += amount

            # Keep output item line positive in qty/rate format like your other readers.
            # Credit behavior is conveyed by credit_no and the total sign.
            line_items_txt += f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"

            items.append({
                "desc": desc,
                "hscode": "",
                "qty_100": qty_100,
                "unit_price_cents_kes": unit_price_cents,
                "line_total_cents_kes": line_total_cents,
                "tax_percent": vat_percent,
                "currency": "KES",
            })

            items_raw.append({
                "desc": desc,
                "hscode": "",
                "qty_str": str(qty),
                "qty_100": qty_100,
                "unit_price": float(rate),
                "line_amount": float(amount),
                "tax_percent": vat_percent,
            })

        printed_total = self._extract_printed_total(all_text)
        total_amount_dec = printed_total if printed_total is not None else total_from_lines

        total_amount_dec = total_amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int(
            (total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

        out = {
            "pin": pin,
            "currency": "KES",
            "line_items": line_items_txt,
            "total": total_cents,
            "total_cents": total_cents,
            "total_amount": f"{total_amount_dec:.2f}",
            "items": items,
            "items_raw": items_raw,
            "needs": None,
            "total_kes_cents": total_cents,
            "total_usd_kes_cents": 0,
            "total_usd_cents": 0,
            "_parser": "shivtronics_kes",
        }

        if is_credit or credit_no:
            out["credit_no"] = credit_no or inv_no
        else:
            out["inv_no"] = inv_no

        return out

    # ---------------------------
    # helpers
    # ---------------------------
    def _extract_pdf_text(self, path: str) -> str:
        all_text = ""
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                txt = page.extract_text() or ""
                all_text += "\n" + txt
        return all_text

    def _find_first_group(self, compiled_re: re.Pattern, text: str) -> str | None:
        m = compiled_re.search(text or "")
        return m.group(1).strip() if m else None

    def _normalize_spaces(self, s: str) -> str:
        return re.sub(r"\s+", " ", s).strip()

    def _clean_desc(self, s: str) -> str:
        s = self._normalize_spaces(s)
        s = re.sub(r"[^0-9A-Za-z()&/'.,\- ]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    def _extract_vat_percent(self, text: str) -> int:
        m = self.vat_summary_line_re.search(text or "")
        if m:
            try:
                return int(m.group(1))
            except Exception:
                pass
        return 16

    def _extract_printed_total(self, text: str) -> Decimal | None:
        matches = self.total_re.findall(text or "")
        if not matches:
            return None

        # Prefer the last printed Total
        val = matches[-1].replace(",", "")
        try:
            return Decimal(val)
        except Exception:
            return None

    def _is_noise_line(self, line: str) -> bool:
        u = line.upper().strip()
        if not u:
            return True

        noise_prefixes = (
            "INVOICE",
            "CREDIT NOTE",
            "DATE",
            "TAX DATE",
            "INVOICE NO.",
            "CREDIT NO.",
            "INVOICE TO",
            "CUSTOMER",
            "TERMS",
            "L.P.O NO.",
            "CUSTOMER PIN NO.",
            "VAT SUMMARY",
            "COMPANY PIN REG.",
            "COMPANY VAT NUMBER",
            "SUBTOTAL",
            "VAT TOTAL",
            "TOTAL",
            "BALANCE CREDIT",
            "INVOICES",
            "ITEM DESCRIPTION QTY RATE AMOUNT",
            "ITEM DESCRIPTION",
            "RATE KES VAT KES NET",
            "TOTALS",
            "SHIVTRONICS KENYA LTD",
            "P.O. BOX",
            "P.O. Box",
            "NAIROBI",
            "TEL:",
        )
        return u.startswith(noise_prefixes)

    def _extract_item_rows(self, lines: list[str]) -> list[dict]:
        rows = []

        for ln in lines:
            line = self._normalize_spaces(ln)
            if self._is_noise_line(line):
                continue

            # skip obvious non-item numeric summary rows
            if re.match(r"^\d{1,2}%\s*@\s*\d", line, re.IGNORECASE):
                continue
            if re.match(r"^KES\s*-?[\d,]+\.\d{2}$", line, re.IGNORECASE):
                continue
            if re.match(r"^[A-Z]\d{9}[A-Z]$", line):
                continue

            m = self.item_row_re.match(line)
            if not m:
                continue

            desc = self._clean_desc(m.group("desc"))
            qty = Decimal(m.group("qty").replace(",", ""))
            rate = Decimal(m.group("rate").replace(",", ""))
            amount = Decimal(m.group("amount").replace(",", ""))

            # Guard against summary/footer rows accidentally matching
            if not desc:
                continue

            rows.append({
                "desc": desc,
                "qty": qty,
                "rate": rate,
                "amount": amount,
            })

        return rows