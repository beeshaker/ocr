# plantec_reader.py
from __future__ import annotations

import configparser
import re
import unicodedata
import pdfplumber
from decimal import Decimal, ROUND_HALF_UP, getcontext
from typing import Tuple, List, Dict, Any, Optional

getcontext().prec = 28  # enough precision for money maths


class Reader:
    """
    Plantech Kenya Ltd template.

    Notes:
      - Qty in PDF is whole-number (e.g. 20400). Your TXT requires qty_100 => qty * 100.
        So 20400 becomes 2,040,000 (this is expected).
      - VAT is a LETTER in the last column:
          O => 0%
          S => 16%
        We must use this per-line instead of relying on "ZeroRated" token.

    Currency rule:
      - Default is KES.
      - Only treat as USD/EUR if the PDF explicitly contains USD or EUR markers.
      - DO NOT check for KES markers (assume KES unless USD/EUR is present).

    Contract:
      - ocr_output(path, usd_rate=None) returns dict with:
          - inv_no or credit_no
          - pin, line_items, total (INT CENTS)  ✅ keep for TXT
          - total_amount (STRING 2dp)           ✅ for GUI display
          - total_cents (INT CENTS)             ✅ explicit
          - currency, rate, items, items_raw, needs
        PLUS:
          - needs_rate (BOOL)                  ✅ explicit flag so GUI doesn't guess

      - apply_rate(data, usd_rate) recalculates totals/line_items using items_raw.
        ✅ Rate affects ONLY money (unit prices / totals). Qty NEVER changes.
    """

    AMT_RE = re.compile(r"^-?\d[\d,]*\.?\d*$")
    PCT_RE = re.compile(r"^\d+(?:\.\d+)?%$")
    HS_CODE_RE = re.compile(r"([0][0-9]{3}\.[0-9]{2}\.[0-9]{2})")
    PIN_RE = re.compile(r"[A-Z]\d{9}[A-Z]")

    # ---------------------------
    # Public API
    # ---------------------------
    def ocr_output(self, path: str, usd_rate: float | None = None) -> dict:
        config = configparser.ConfigParser(interpolation=None)
        config.read(r"C:\NewAgeOcr\QR\settings.ini")

        invoice_settings = config.get("OCR", "invoice")
        credit = config.get("OCR", "credit")
        cpinn = config.get("OCR", "cpin")

        invoice_re = re.compile(invoice_settings)
        credit_re = re.compile(credit, re.IGNORECASE)
        not_pin_re = re.compile(cpinn)

        # matches rows that end with:  27,840.00 O   OR   59,160.00 S
        line_re = re.compile(r"\b\d{1,3}(?:,\d{3})*\.\d{2}\s+[A-Z]\s*$")

        invoice = path
        all_text = ""
        credit_no: str | int = 0
        invoice_no = ""
        credit_flag = False
        inv_flag = False
        desc_len = int(config.get("OCR", "desc_len"))
        counter = 0

        # ---------------------------
        # Parse PDF text (once)
        # ---------------------------
        with pdfplumber.open(invoice) as pdf:
            for pdf_page in pdf.pages:
                single_page_text = pdf_page.extract_text() or ""
                all_text = all_text + "\n" + single_page_text

        # ---------------------------
        # Currency + Rate (DEFAULT KES; only USD/EUR if explicitly present)
        # ---------------------------
        currency = self.detect_currency_text(all_text)  # "KES" | "USD" | "EUR"

        rate: Optional[Decimal] = None
        needs: Optional[dict] = None

        # treat 0 / "" / invalid as "missing", so we still ASK for rate
        def _rate_ok(v) -> bool:
            try:
                if v is None:
                    return False
                vf = float(v)
                return vf > 0
            except Exception:
                return False

        if currency in ("USD", "EUR"):
            if not _rate_ok(usd_rate):
                needs = {
                    "type": "rate",
                    "prompt": f"Please input the {currency} rate",
                    "rule": "positive_float_3dp",
                }
                effective_rate = Decimal("1.0")  # placeholder for preview
            else:
                rate = Decimal(str(self._validate_rate(usd_rate)))
                effective_rate = rate
        else:
            effective_rate = Decimal("1.0")

        # ✅ explicit boolean so the GUI can show it reliably
        needs_rate = bool(needs)

        line_items = ""
        pin = ""
        x = 0

        items: list[dict] = []
        items_raw: list[dict] = []
        total_amount_dec = Decimal("0.00")

        for line in all_text.split("\n"):
            # PIN
            if not not_pin_re.search(line) and x < 1:
                r = self.PIN_RE.findall(line)
                if r:
                    valid_pins = [p for p in r if p != "P051528857X"]
                    if valid_pins:
                        pin = valid_pins[0]
                        x = 1

            # CREDIT NUMBER
            if credit_re.search(line):
                m_cr = re.search(r"\b(\d{6,})\b", line.replace(",", ""))
                if m_cr:
                    credit_no = m_cr.group(1)
                    credit_flag = False
                    counter = 0
                else:
                    credit_flag = True
                    counter = 0

            elif credit_flag:
                counter += 1
                m_next = re.search(r"\b(\d{6,})\b", line.replace(",", ""))
                if m_next:
                    credit_no = m_next.group(1)
                    credit_flag = False
                    counter = 0
                elif counter >= 5:
                    credit_flag = False
                    counter = 0

            # INVOICE NUMBER
            elif invoice_re.search(line):
                m_inv = re.search(r"\b(\d{6,})\b", line.replace(",", ""))
                if m_inv:
                    invoice_no = m_inv.group(0)
                    inv_flag = False
                    counter = 0
                else:
                    inv_flag = True
                    counter = 0

            elif inv_flag:
                counter += 1
                if counter == 1:
                    parts = line.split()
                    invoice_no = parts[-1] if len(parts) >= 1 else ""
                    inv_flag = False
                    counter = 0

            # LINE ITEMS
            if line_re.search(line) and len(line.split()) > desc_len and self.ignore(line):
                tokens = line.split()

                # VAT code is last token in this template (O or S)
                vat_code = tokens[-1].strip().upper() if tokens and tokens[-1].isalpha() else ""

                # Fallback VAT% from settings.ini
                default_vat_percent = Decimal(str(config.get("OCR", "tax_rate")))  # e.g. 16

                # Map Plantech VAT codes
                if vat_code == "O":
                    vat_percent = Decimal("0")
                elif vat_code == "S":
                    vat_percent = Decimal("16")
                else:
                    vat_percent = default_vat_percent

                # Discount (legacy offset logic)
                discount_bp = 0
                offset = 0
                for token in tokens:
                    if self.PCT_RE.match(token):
                        # NOTE: keep your legacy offsets
                        discount_bp = int(float(tokens[-3 + offset].replace("%", "")) * 100)
                        offset -= 1

                # HS code
                found_hs = None
                m = self.HS_CODE_RE.search(line)
                if m:
                    found_hs = m.group(1).replace(".", "")

                # Description (keep your ranges)
                d_start = int(config.get("OCR", "desc_range_start"))
                d_end = int(config.get("OCR", "desc_range_end"))

                desc = " ".join(tokens[d_start : d_end + 1 + offset])
                if found_hs:
                    desc = re.sub(r"[^0-9a-zA-Z]+", " ", desc).strip()
                else:
                    desc = re.sub(r"[^0-9a-zA-Z]+", "", desc).strip()

                # Qty + Unit Price: parse from right side
                qty, qty_100, raw_price = self._parse_qty_rate_from_right(tokens)

                # ✅ Store qty explicitly as a NUMBER (so apply_rate NEVER "re-parses" it)
                #    This prevents any accidental "rate affects qty" bug caused by string parsing.
                items_raw.append(
                    {
                        "desc": desc,
                        "hscode": found_hs,
                        "qty": str(qty),
                        "qty_100": int(qty_100),
                        "raw_price": str(raw_price),
                        "discount_bp": int(discount_bp),
                        "vat_percent": str(vat_percent),
                        "vat_code": vat_code,
                        "is_hs": bool(found_hs),
                    }
                )

                unit_price_amount = self._calc_unit_price_amount(
                    raw_price=raw_price,
                    vat_percent=vat_percent,
                    found_hs=found_hs,
                    effective_rate=effective_rate,
                )

                discount_factor = Decimal("1") - (Decimal(discount_bp) / Decimal("10000"))
                unit_after_discount_amount = unit_price_amount * discount_factor

                line_total_amount = (qty * unit_after_discount_amount).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                total_amount_dec += line_total_amount

                unit_price_cents = int((unit_price_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                line_total_cents = int((line_total_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

                if found_hs and discount_bp > 0:
                    line_items += (
                        f"\"{desc}\"@{qty_100}*{unit_price_cents}H\"{found_hs}\"@P\n"
                        f"\"Discount\"@{discount_bp}*1M\n"
                    )
                elif discount_bp > 0:
                    line_items += (
                        f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"
                        f"\"Discount\"@{discount_bp}*1M\n"
                    )
                elif found_hs:
                    line_items += f"\"{desc}\"@{qty_100}*{unit_price_cents}H\"{found_hs}\"@P\n"
                else:
                    line_items += f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"

                items.append(
                    {
                        "desc": desc,
                        "hscode": found_hs,
                        "qty_100": int(qty_100),
                        "unit_price_cents_kes_equiv": int(unit_price_cents),
                        "discount_bp": int(discount_bp),
                        "line_total_cents_kes_equiv": int(line_total_cents),
                        "vat_percent": float(vat_percent),
                        "vat_code": vat_code,
                        "currency": currency,
                        "rate": float(rate) if rate else None,
                    }
                )

        # Final totals
        total_amount_dec = total_amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int((total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        total_amount = f"{total_amount_dec:.2f}"

        total_kes_cents = total_cents if currency == "KES" else 0
        total_fx_kes_cents = total_cents if currency in ("USD", "EUR") else 0

        # Keep legacy naming for pipeline compatibility: total_usd_* also used for EUR
        total_fx_cents = 0
        if currency in ("USD", "EUR") and rate and float(rate) > 0:
            total_fx_cents = int(round((total_fx_kes_cents / float(rate)), 0))

        if credit_no != 0:
            base = {
                "credit_no": credit_no,
                "pin": pin,
                "line_items": line_items,
                "total": total_cents,
                "total_cents": total_cents,
                "total_amount": total_amount,
            }
        else:
            base = {
                "inv_no": invoice_no,
                "pin": pin,
                "line_items": line_items,
                "total": total_cents,
                "total_cents": total_cents,
                "total_amount": total_amount,
            }

        base.update(
            {
                "currency": currency,
                "rate": float(rate) if rate else None,
                "items": items,
                "items_raw": items_raw,
                "needs": needs,
                "needs_rate": needs_rate,
                "total_kes_cents": int(total_kes_cents),
                "total_usd_cents": int(total_fx_cents),
                "total_usd_kes_cents": int(total_fx_kes_cents),
            }
        )
        return base

    def apply_rate(self, data: dict, usd_rate: float) -> dict:
        """
        Recalculate line_items + totals using items_raw, after user provides USD/EUR rate.
        ✅ CRITICAL RULE:
            - FX rate must affect ONLY MONEY (unit price / totals)
            - Qty / qty_100 MUST NOT change
        Uses same 'usd_rate' param for both currencies (name kept for backward compatibility).
        """
        rate = Decimal(str(self._validate_rate(usd_rate)))
        effective_rate = rate

        if (data.get("currency") or "").upper() not in ("USD", "EUR"):
            data["needs"] = None
            data["needs_rate"] = False
            return data

        raw = data.get("items_raw") or []
        if not raw:
            data["rate"] = float(rate)
            data["needs"] = None
            data["needs_rate"] = False
            if isinstance(data.get("total"), int):
                data["total_cents"] = int(data["total"])
                data["total_amount"] = f"{int(data['total'])/100:.2f}"
            return data

        line_items = ""
        total_amount_dec = Decimal("0.00")
        items: list[dict] = []

        for r in raw:
            desc = r.get("desc", "") or ""
            found_hs = r.get("hscode")
            discount_bp = int(r.get("discount_bp", 0))
            vat_percent = Decimal(str(r.get("vat_percent", "0")))
            vat_code = (r.get("vat_code") or "").upper()

            qty_100 = int(r.get("qty_100", 100))

            try:
                qty = Decimal(str(r.get("qty", Decimal(qty_100) / Decimal("100"))))
            except Exception:
                qty = (Decimal(qty_100) / Decimal("100"))

            try:
                raw_price = Decimal(str(r.get("raw_price", "0.00")))
            except Exception:
                raw_price = Decimal("0.00")

            unit_price_amount = self._calc_unit_price_amount(
                raw_price=raw_price,
                vat_percent=vat_percent,
                found_hs=found_hs,
                effective_rate=effective_rate,
            )

            discount_factor = Decimal("1") - (Decimal(discount_bp) / Decimal("10000"))
            unit_after_discount_amount = unit_price_amount * discount_factor

            line_total_amount = (qty * unit_after_discount_amount).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            total_amount_dec += line_total_amount

            unit_price_cents = int((unit_price_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            line_total_cents = int((line_total_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

            if found_hs and discount_bp > 0:
                line_items += (
                    f"\"{desc}\"@{qty_100}*{unit_price_cents}H\"{found_hs}\"@P\n"
                    f"\"Discount\"@{discount_bp}*1M\n"
                )
            elif discount_bp > 0:
                line_items += (
                    f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"
                    f"\"Discount\"@{discount_bp}*1M\n"
                )
            elif found_hs:
                line_items += f"\"{desc}\"@{qty_100}*{unit_price_cents}H\"{found_hs}\"@P\n"
            else:
                line_items += f"\"{desc}\"@{qty_100}*{unit_price_cents}H1R\n"

            items.append(
                {
                    "desc": desc,
                    "hscode": found_hs,
                    "qty_100": qty_100,
                    "unit_price_cents_kes_equiv": int(unit_price_cents),
                    "discount_bp": int(discount_bp),
                    "line_total_cents_kes_equiv": int(line_total_cents),
                    "vat_percent": float(vat_percent),
                    "vat_code": vat_code,
                    "currency": (data.get("currency") or "").upper(),
                    "rate": float(rate),
                }
            )

        total_amount_dec = total_amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_cents = int((total_amount_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        data["rate"] = float(rate)
        data["needs"] = None
        data["needs_rate"] = False
        data["line_items"] = line_items

        data["total"] = total_cents
        data["total_cents"] = total_cents
        data["total_amount"] = f"{total_amount_dec:.2f}"

        data["items"] = items

        data["total_kes_cents"] = 0
        data["total_usd_kes_cents"] = int(total_cents)
        data["total_usd_cents"] = int(round((int(total_cents) / float(rate)), 0)) if float(rate) > 0 else 0

        return data

    def _parse_qty_rate_from_right(self, tokens: list[str]) -> tuple[Decimal, int, Decimal]:
        """
        Plantech row shape:
          ... Qty  Rate  Amount  VATcode

        We take:
          qty   = tokens[-4]
          rate  = tokens[-3]
          amount= tokens[-2]  (not used here)
          vat   = tokens[-1]
        """
        try:
            if len(tokens) >= 4 and tokens[-1].isalpha():
                qty_tok = self.uom(tokens[-4].replace(",", ""))
                rate_tok = tokens[-3].replace(",", "").replace("$", "").replace("€", "")
                qty = Decimal(qty_tok)
                if qty < 0:
                    qty = -qty
                raw_price = Decimal(rate_tok)

                qty_100 = int((qty * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                return qty, qty_100, raw_price
        except Exception:
            pass

        qty = Decimal("1")
        raw_price = Decimal("0.00")
        qty_100 = 100
        return qty, qty_100, raw_price

    def _validate_rate(self, rate) -> float:
        if rate is None:
            raise RuntimeError("Rate not provided.")
        try:
            rate_f = float(rate)
        except Exception:
            raise RuntimeError("Invalid rate.")
        if rate_f <= 0:
            raise RuntimeError("Invalid rate (must be > 0).")
        rounded_num = round(rate_f, 3)
        if float(rate_f) != float(rounded_num):
            raise RuntimeError("Invalid rate. Please input up to 3 decimal places.")
        return rate_f

    def _calc_unit_price_amount(
        self,
        raw_price: Decimal,
        vat_percent: Decimal,
        found_hs: str | None,
        effective_rate: Decimal,
    ) -> Decimal:
        """
        Returns Decimal AMOUNT (KES equiv) NOT cents.

        HS:     raw_price * rate
        non-HS: raw_price * (1 + VAT%/100) * rate
        """
        base = raw_price * effective_rate
        if found_hs:
            return base
        vat_multiplier = Decimal("1") + (vat_percent / Decimal("100"))
        return base * vat_multiplier

    def ignore(self, desc):
        config = configparser.ConfigParser(interpolation=None)
        config.read(r"C:\NewAgeOcr\QR\settings.ini")
        ignore_words = config.get("OCR", "ignore_words").split(",")
        if any(word in desc for word in ignore_words):
            return False
        return True

    def uom(self, unit_price):
        config = configparser.ConfigParser(interpolation=None)
        config.read(r"C:\NewAgeOcr\QR\settings.ini")
        remove_words = config.get("OCR", "uom").split(",")
        for word in remove_words:
            if word in unit_price:
                unit_price = unit_price.replace(word, "")
        return unit_price

    def detect_currency_text(self, all_text: str) -> str:
        """
        Robustly detect USD/EUR from extracted PDF text.

        Handles cases where PDF extraction returns split tokens like:
          "E U R" or "U S D"
        and cases with NBSP / odd unicode spacing.
        """
        t = all_text or ""
        t = unicodedata.normalize("NFKC", t).replace("\u00A0", " ")
        t_up = t.upper()

        t_up = re.sub(r"\bE\s*U\s*R\b", "EUR", t_up)
        t_up = re.sub(r"\bU\s*S\s*D\b", "USD", t_up)

        if (
            re.search(r"\bUSD\b", t_up)
            or re.search(r"\bUS\$\b", t_up)
            or re.search(r"\bU\.S\.D\b", t_up)
            or re.search(r"\bDOLLAR(S)?\b", t_up)
            or re.search(r"\$\s*\d", t_up)
        ):
            return "USD"

        if (
            re.search(r"\bEUR\b", t_up)
            or re.search(r"\bEURO(S)?\b", t_up)
            or re.search(r"€\s*\d", t_up)
            or "€" in t
        ):
            return "EUR"

        return "KES"

    def checkusd(self, invoice) -> bool:
        all_text = ""
        with pdfplumber.open(invoice) as pdf:
            for pdf_page in pdf.pages:
                single_page_text = pdf_page.extract_text() or ""
                all_text = all_text + "\n" + single_page_text
        return self.detect_currency_text(all_text) in ("USD", "EUR")