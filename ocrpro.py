# protective.py
import re
import configparser
import pdfplumber
from decimal import Decimal, ROUND_HALF_UP, getcontext

getcontext().prec = 28


class Reader:
    """
    Protective Custody template ONLY (Tax Invoice + Credit Note), KES ONLY.

    Assumptions based on this template:
      - Currency always KES.
      - Line items are usually structured as:
            <HS CODE> <description first line>
            <optional wrapped description lines>
            <tax line: 16% 9 27,840.00 250,560.00>
      - RATE in the PDF is already the unit price to use.
      - DO NOT add VAT onto the unit price.
      - TOTAL is computed as the sum of parsed line amounts.
    """

    def __init__(self, settings_path=r"C:\NewAgeOcr\QR\settings.ini"):
        self.settings_path = settings_path

        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(self.settings_path)

        p = cfg["PROTECTIVE"]
        self.invoice_no_re = re.compile(p.get("invoice_no_re"), re.IGNORECASE)
        self.credit_no_re = re.compile(p.get("credit_no_re"), re.IGNORECASE)
        self.pin_re = re.compile(p.get("pin_re"), re.IGNORECASE)

        self.hs_desc_re = re.compile(p.get("hs_desc_re"))
        self.tax_line_re = re.compile(p.get("tax_line_re"))

        self.skip_contains_re = re.compile(p.get("skip_line_contains"), re.IGNORECASE)
        self.default_vat_percent = int(p.get("default_vat_percent", fallback="16"))
        self.money_dp = int(p.get("money_dp", fallback="2"))

        # First line of a line-item block, e.g.
        # 16 Guarding Services for the month of January
        self.item_start_re = re.compile(r"^\s*(\d{1,6})\s+(.+?)\s*$")

        # Final tax/value line, e.g.
        # 16% 9 27,840.00 250,560.00
        self.item_tax_re = re.compile(
            r"^\s*(\d{1,2})\s*%\s+(\d+(?:\.\d+)?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*$"
        )

    def ocr_output(self, path: str, usd_rate: float | None = None) -> dict:
        # KES-only template: keep usd_rate for compatibility
        _ = usd_rate

        all_text = self._extract_pdf_text(path)
        lines = [ln.rstrip() for ln in all_text.splitlines() if ln.strip()]

        inv_no = self._find_first_group(re.compile(r"\bINVOICE\s+(\d+)\b", re.IGNORECASE), all_text) or ""
        credit_no = self._find_first_group(self.credit_no_re, all_text) or ""
        pin = self._find_first_group(self.pin_re, all_text) or ""

        line_items_txt = ""
        items = []
        items_raw = []
        total_amount_dec = Decimal("0.00")

        i = 0
        while i < len(lines):
            ln = lines[i].strip()

            if self._is_noise_or_boundary(ln):
                i += 1
                continue

            start_match = self.item_start_re.match(ln)
            if not start_match:
                i += 1
                continue

            # avoid matching non-item numeric/header lines
            if self.item_tax_re.match(ln):
                i += 1
                continue

            hs = start_match.group(1).strip()
            first_desc = start_match.group(2).strip()

            # HS CODE header line should be skipped
            if first_desc.upper().startswith("DESCRIPTION TAX QTY RATE AMOUNT"):
                i += 1
                continue

            # collect description lines until tax line
            desc_parts = [first_desc]
            j = i + 1
            tax_match = None

            while j < len(lines):
                nxt = lines[j].strip()

                if not nxt:
                    j += 1
                    continue

                if self._is_noise_or_boundary(nxt):
                    # page headers/footers can appear between items; ignore and keep scanning
                    j += 1
                    continue

                maybe_tax = self.item_tax_re.match(nxt)
                if maybe_tax:
                    tax_match = maybe_tax
                    break

                # another item start before tax line -> current block invalid
                if self.item_start_re.match(nxt):
                    break

                desc_parts.append(nxt)
                j += 1

            if not tax_match:
                i += 1
                continue

            tax_percent = int(tax_match.group(1))
            qty = Decimal(tax_match.group(2))
            unit_price = Decimal(tax_match.group(3).replace(",", ""))
            line_amount = Decimal(tax_match.group(4).replace(",", ""))

            desc = self._clean_desc(" ".join(desc_parts))

            qty_100 = int((qty * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if qty_100 < 0:
                qty_100 = -qty_100

            # IMPORTANT: do NOT add VAT. Use rate exactly as printed.
            unit_price_cents = int(
                (unit_price * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            line_total_cents = int(
                (line_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )

            total_amount_dec += line_amount

            line_items_txt += f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"

            items.append({
                "desc": desc,
                "hscode": hs,
                "qty_100": qty_100,
                "unit_price_cents_kes": unit_price_cents,
                "line_total_cents_kes": line_total_cents,
                "tax_percent": tax_percent,
                "currency": "KES",
            })

            items_raw.append({
                "desc": desc,
                "hscode": hs,
                "qty_str": str(qty),
                "qty_100": qty_100,
                "unit_price": float(unit_price),
                "line_amount": float(line_amount),
                "tax_percent": tax_percent,
            })

            # move to line after the tax line
            i = j + 1

        total_amount_dec = total_amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int((total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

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
            "_parser": "protective_kes_only",
        }

        if credit_no:
            out["credit_no"] = credit_no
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
                all_text += "\n" + (page.extract_text() or "")
        return all_text

    def _find_first_group(self, compiled_re: re.Pattern, text: str) -> str | None:
        m = compiled_re.search(text or "")
        return m.group(1) if m else None

    def _clean_desc(self, s: str) -> str:
        s = re.sub(r"\s+", " ", s).strip()
        s = re.sub(r"[^0-9A-Za-z()&/'\- ]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    def _is_noise_or_boundary(self, line: str) -> bool:
        u = line.upper().strip()

        if not u:
            return True

        # configured generic skips
        if self.skip_contains_re.search(line):
            return True

        # page/header/footer/company noise
        noise_starts = (
            "HEAD OFFICE:",
            "TEL:",
            "ELDORET BRANCH:",
            "KISUMU BRANCH:",
            "EMAIL:",
            "WEB:",
            "PAGE ",
            "COMPANY PIN:",
            "DATE:",
            "CUSN:",
            "CUIN:",
        )
        if u.startswith(noise_starts):
            return True

        # document headers / summary sections
        exact_or_prefix = (
            "TAX INVOICE",
            "CREDIT NOTE",
            "BILL TO",
            "CREDIT TO",
            "CUSTOMER PIN NO",
            "HS CODE DESCRIPTION TAX QTY RATE AMOUNT",
            "HS CODE",
            "INVOICE ",
            "CREDIT ",
            "TERMS ",
            "DUE DATE",
            "INCLUDES TAX",
            "TOTAL",
            "BALANCE DUE",
            "TAX SUMMARY",
            "RATE TAX NET",
            "VAT @",
        )
        if u.startswith(exact_or_prefix):
            return True

        return False