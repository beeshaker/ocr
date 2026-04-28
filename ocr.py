# eagle_industries.py
import re
import pdfplumber
from decimal import Decimal, ROUND_HALF_UP, getcontext

getcontext().prec = 28


class Reader:
    """
    Eagle Industries Ltd TAX CASH SALE template, KES only.

    Supported layout seen in uploaded samples:
      TAX CASH SALE. EAGLE INDUSTRIES LTD.
      ...
      BUYER PIN: P051135787K PIN No. P000610073L
      DATE CASH SALE NO.
      Cust Accno: 0001378 01/04/2026 0104260001
      STOCK CODE DESCRIPTION QTY. PRICE CODE TOTAL VALUE
      0003000182 BD STRAW 300G A1 APP 145'S 1.000 2,550.00 G 2,550.00
      ...
      GOODS VALUE: 2,198.28
      VAT VALUE: 351.72
      TOTAL VALUE: 2,550.00

    Extraction rules:
      - inv_no = CASH SALE NO. (e.g. 0104260001)
      - supplier PIN = PIN No. XXXXX on the BUYER PIN line (NOT the buyer PIN)
      - customer/buyer PIN may exist before supplier PIN; ignore it for supplier pin
      - unit price is the printed PRICE value
      - total is taken from printed TOTAL VALUE where possible
      - VAT percent is inferred from GOODS VALUE / VAT VALUE when available
    """

    def __init__(self, settings_path=None):
        self.settings_path = settings_path  # kept for compatibility

        self.cash_sale_meta_re = re.compile(
            r"Cust\s*Accno:\s*(?P<cust_accno>\S+)\s+(?P<date>\d{2}/\d{2}/\d{4})\s+(?P<cash_sale_no>[A-Za-z0-9\-\/]+)",
            re.IGNORECASE
        )

        # Prefer the PIN immediately after "PIN No."
        self.supplier_pin_re = re.compile(
            r"\bPIN\s*No\.?\s*([A-Z]\d{9}[A-Z])\b",
            re.IGNORECASE
        )

        # Optional buyer pin on same line, not used as supplier pin
        self.buyer_pin_re = re.compile(
            r"\bBUYER\s+PIN:\s*([A-Z]\d{9}[A-Z])\b",
            re.IGNORECASE
        )

        self.total_value_re = re.compile(
            r"TOTAL\s+VALUE:\s*(-?[\d,]+\.\d{2})",
            re.IGNORECASE
        )
        self.goods_value_re = re.compile(
            r"GOODS\s+VALUE:\s*(-?[\d,]+\.\d{2})",
            re.IGNORECASE
        )
        self.vat_value_re = re.compile(
            r"VAT\s+VALUE:\s*(-?[\d,]+\.\d{2})",
            re.IGNORECASE
        )

        # Row format:
        # stock_code description qty price code line_total
        self.item_row_re = re.compile(
            r"^(?P<stock>\d+)\s+"
            r"(?P<desc>.+?)\s+"
            r"(?P<qty>-?\d+(?:\.\d+)?)\s+"
            r"(?P<rate>-?[\d,]+\.\d{2})\s+"
            r"(?P<code>[A-Za-z0-9]+)\s+"
            r"(?P<amount>-?[\d,]+\.\d{2})$"
        )

    def ocr_output(self, path: str, usd_rate: float | None = None) -> dict:
        _ = usd_rate  # kept for compatibility with wider pipeline

        all_text = self._extract_pdf_text(path)
        lines = [self._normalize_spaces(ln) for ln in all_text.splitlines() if ln.strip()]

        meta = self.cash_sale_meta_re.search(all_text or "")
        inv_no = meta.group("cash_sale_no").strip() if meta else ""
        cust_accno = meta.group("cust_accno").strip() if meta else ""
        doc_date = meta.group("date").strip() if meta else ""

        # Supplier PIN = "PIN No. XXXXX"
        pin = self._find_first_group(self.supplier_pin_re, all_text) or ""

        vat_percent = self._extract_vat_percent(all_text)

        parsed_rows = self._extract_item_rows(lines)

        line_items_txt = ""
        items = []
        items_raw = []
        total_from_lines = Decimal("0.00")

        # Tax code mapping for your txt payload
        txt_tax_code = self._txt_tax_code_from_percent(vat_percent)

        for row in parsed_rows:
            desc = row["desc"]
            stock = row["stock"]
            qty = row["qty"]
            rate = row["rate"]
            amount = row["amount"]
            code = row["code"]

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

            # Keep description clean; include stock code separately in structured items only.
            line_items_txt += f"\"{desc}\"@{qty_100}*{unit_price_cents}{txt_tax_code}\n"

            items.append({
                "desc": desc,
                "hscode": stock,
                "qty_100": qty_100,
                "unit_price_cents_kes": unit_price_cents,
                "line_total_cents_kes": line_total_cents,
                "tax_percent": vat_percent,
                "currency": "KES",
                "source_code": code,
            })

            items_raw.append({
                "desc": desc,
                "hscode": stock,
                "qty_str": str(qty),
                "qty_100": qty_100,
                "unit_price": float(rate),
                "line_amount": float(amount),
                "tax_percent": vat_percent,
                "source_code": code,
            })

        printed_total = self._extract_decimal(self.total_value_re, all_text)
        total_amount_dec = printed_total if printed_total is not None else total_from_lines
        total_amount_dec = total_amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int(
            (total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

        out = {
            "inv_no": inv_no,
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
            "cust_accno": cust_accno,
            "doc_date": doc_date,
            "_parser": "eagle_industries_cash_sale_kes",
        }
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

    def _extract_decimal(self, compiled_re: re.Pattern, text: str) -> Decimal | None:
        m = compiled_re.search(text or "")
        if not m:
            return None
        try:
            return Decimal(m.group(1).replace(",", ""))
        except Exception:
            return None

    def _extract_vat_percent(self, text: str) -> int:
        goods = self._extract_decimal(self.goods_value_re, text)
        vat = self._extract_decimal(self.vat_value_re, text)

        if goods is not None and goods != 0 and vat is not None:
            try:
                pct = int((vat / goods * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                if pct in (0, 8, 16):
                    return pct
            except Exception:
                pass

        # fallback default for these samples
        return 16

    def _txt_tax_code_from_percent(self, vat_percent: int) -> str:
        # Adjust this mapping if your wider pipeline expects different suffixes.
        if vat_percent == 0:
            return "H0R"
        return "H1R"

    def _is_noise_line(self, line: str) -> bool:
        u = line.upper().strip()
        if not u:
            return True

        noise_prefixes = (
            "TAX CASH SALE",
            "EAGLE INDUSTRIES LTD",
            "P.O. BOX",
            "TEL:",
            "VAT NO.",
            "BUYER PIN:",
            "DATE CASH SALE NO.",
            "CUST ACCNO:",
            "STOCK CODE DESCRIPTION QTY. PRICE CODE TOTAL VALUE",
            "GOODS ONCE SOLD CANNOT BE RETURNED",
            "GOODS VALUE:",
            "VAT VALUE:",
            "TOTAL VALUE:",
            "TSIN.",
            "DATE:",
            "CUSN:",
            "CUIN:",
            "E & OE",
        )
        return u.startswith(noise_prefixes)

    def _extract_item_rows(self, lines: list[str]) -> list[dict]:
        rows = []

        for ln in lines:
            line = self._normalize_spaces(ln)
            if self._is_noise_line(line):
                continue

            m = self.item_row_re.match(line)
            if not m:
                continue

            desc = self._clean_desc(m.group("desc"))
            stock = m.group("stock").strip()
            qty = Decimal(m.group("qty").replace(",", ""))
            rate = Decimal(m.group("rate").replace(",", ""))
            amount = Decimal(m.group("amount").replace(",", ""))
            code = m.group("code").strip()

            if not desc:
                continue

            rows.append({
                "stock": stock,
                "desc": desc,
                "qty": qty,
                "rate": rate,
                "amount": amount,
                "code": code,
            })

        return rows
