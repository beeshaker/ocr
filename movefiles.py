# movefiles.py
import os
import time
import shutil
import configparser

from ocr import Reader
from editpdf import PDFGen


class movefiles:
    """
    PURE PIPELINE (no tkinter, no dialogs).

    Contract:
      - prepare_job(pdf_path) -> job dict (may include needs for rate/cuin)
      - apply_usd_rate(job, usd_rate) -> updates job totals/line_items/txt_content using items_raw (no PDF reopen)
        (name kept for backward compatibility; applies to USD + EUR)
      - build_txt_payload(...) -> {filename, content, needs_cuin}
      - send_txt(job, cuin=None) -> writes TXT, NEVER prompts; raises if CUIN required but missing
      - finish_overlay(job, ...) -> overlays and moves original
      - generate_invoice(...) -> end-to-end (no prompts; CUIN/rate must be passed in if needed)

    Notes on totals:
      - Reader returns:
          total_amount: "1234.56" (string for UI)
          total_cents : 123456   (int cents for TXT)
          total       : (kept as cents for backward compatibility)
      - TXT ALWAYS uses cents (total_cents).

    Watch-folder reliability:
      - Write the TXT to a staging directory that is a SIBLING of the watch
        folder (same parent, same drive), never inside the watch folder.
      - The consumer app never sees a partial or temp file.
      - No file handle is ever re-opened after writing — no polling, no lock.
      - Local archive copy disabled by default to avoid duplicate interference.
    """

    FX_CURRENCIES = {"USD", "EUR"}

    def __init__(self):
        self.reader = Reader()
        self.pdfgen = PDFGen()

    # ---------------------------------------------------------------------
    # Paths
    # ---------------------------------------------------------------------
    def createDir(self):
        config = configparser.ConfigParser()
        config.read(r"C:\NewAgeOcr\QR\settings.ini")

        server_name = config.get("NETWORK", "fb_path")
        fb_path = r"{server}".format(server=server_name)

        save_path = r"C:\NewAgeOcr\Txt"
        directory = r"C:\NewAgeOcr\Invoice"
        processed = r"C:\NewAgeOcr\Processed"
        qr_path = r"C:\NewAgeOcr\QR"
        final_invoice = r"C:\NewAgeOcr\Final Invoice"
        processed_txt = r"C:\NewAgeOcr\ProcessedTxt"

        for p in (save_path, directory, processed, fb_path, qr_path, final_invoice, processed_txt):
            if not os.path.isdir(p):
                os.makedirs(p, exist_ok=True)

        return [save_path, directory, processed, fb_path, processed_txt]

    # ---------------------------------------------------------------------
    # TXT formatting
    # ---------------------------------------------------------------------
    @staticmethod
    def _format_invoice_txt(inv_no, pin, line_items, total_cents: int) -> str:
        return f"\"{inv_no}\"@1j \n\"{pin}\"@39F \n{line_items}{int(total_cents)}H0T\n{int(total_cents)}H1T\nS\n1J"

    @staticmethod
    def _format_creditnote_txt(credit_no, pin, line_items, total_cents: int, cuin) -> str:
        return f"\"{cuin}\"@\"{credit_no}\"@3j \n\"{pin}\"@39F \n{line_items}{int(total_cents)}H0T\n{int(total_cents)}H1T\nS\n1J"

    def build_txt_payload(
        self,
        inv_id: str,
        pin: str,
        line_items: str,
        total_cents: int,
        doc_type: str,
        cuin: str | None = None,
    ):
        filename = f"PC_{inv_id}.txt"

        if doc_type == "invoice":
            content = self._format_invoice_txt(inv_id, pin, line_items, int(total_cents))
            return {"filename": filename, "content": content, "needs_cuin": False}

        if not cuin:
            return {"filename": filename, "content": "", "needs_cuin": True}

        content = self._format_creditnote_txt(inv_id, pin, line_items, int(total_cents), cuin)
        return {"filename": filename, "content": content, "needs_cuin": False}

    # ---------------------------------------------------------------------
    # NEEDS MERGE
    # ---------------------------------------------------------------------
    @staticmethod
    def _merge_needs(rate_needs: dict | None, cuin_needs: dict | None) -> dict | None:
        if rate_needs and cuin_needs:
            return {"type": "multi", "items": [rate_needs, cuin_needs]}
        return rate_needs or cuin_needs

    # ---------------------------------------------------------------------
    # Prepare job
    # ---------------------------------------------------------------------
    def prepare_job(self, pdf_path: str) -> dict:
        if not pdf_path.lower().endswith(".pdf"):
            raise ValueError("Only .pdf files are supported.")
        if not os.path.exists(pdf_path):
            raise FileNotFoundError(pdf_path)

        data = self.reader.ocr_output(pdf_path, usd_rate=None)

        line_items = data.get("line_items") or ""
        pin = data.get("pin") or ""

        total_cents = data.get("total_cents")
        if total_cents is None:
            total_cents = data.get("total", 0)
        total_cents = int(total_cents)

        total_amount = data.get("total_amount")
        if not total_amount:
            total_amount = f"{total_cents/100:.2f}"

        inv_id = None
        doc_type = None

        rate_needs = data.get("needs")
        cuin_needs = None
        needs_cuin = False

        if data.get("inv_no"):
            inv_id = data.get("inv_no")
            doc_type = "invoice"
            payload = self.build_txt_payload(inv_id, pin, line_items, total_cents, doc_type="invoice")
            txt_filename, txt_content = payload["filename"], payload["content"]
            needs_cuin = False
        else:
            inv_id = data.get("credit_no")
            doc_type = "credit_note"
            payload = self.build_txt_payload(inv_id, pin, line_items, total_cents, doc_type="credit_note", cuin=None)
            txt_filename, txt_content = payload["filename"], payload["content"]
            needs_cuin = payload["needs_cuin"]

            if needs_cuin:
                cuin_needs = {
                    "type": "cuin",
                    "prompt": "Please input the 19 digit CUIN no. of the original invoice",
                    "rule": "19digit_numeric",
                }

        if not inv_id:
            raise RuntimeError("Could not extract inv_no or credit_no.")

        merged_needs = self._merge_needs(rate_needs, cuin_needs)

        return {
            "pdf_path": pdf_path,
            "inv_id": inv_id,
            "doc_type": doc_type,
            "pin": pin,
            "total": total_cents,
            "total_cents": total_cents,
            "total_amount": total_amount,
            "line_items": line_items,
            "ocr_data": data,
            "txt_filename": txt_filename,
            "txt_content": txt_content,
            "needs_cuin": needs_cuin,
            "needs": merged_needs,
            "currency": (data.get("currency") or "KES"),
            "rate": data.get("rate"),
            "items": data.get("items", []),
            "items_raw": data.get("items_raw", []),
            "total_kes_cents": data.get("total_kes_cents"),
            "total_usd_cents": data.get("total_usd_cents"),
            "total_usd_kes_cents": data.get("total_usd_kes_cents"),
            "cuin": None,
        }

    # ---------------------------------------------------------------------
    # Apply FX Rate (NO UI) — name kept as apply_usd_rate for compatibility
    # ---------------------------------------------------------------------
    def apply_usd_rate(self, job: dict, usd_rate: float) -> dict:
        """
        Uses Reader.apply_rate() on job['ocr_data'] to recalc totals/line_items
        without reopening the PDF. Applies to USD + EUR.
        """
        cur = (job.get("currency") or "").upper()

        if cur not in self.FX_CURRENCIES:
            return job

        data = job.get("ocr_data") or {}
        updated = self.reader.apply_rate(data, usd_rate)

        job["ocr_data"] = updated
        job["rate"] = updated.get("rate")
        job["items"] = updated.get("items", [])
        job["items_raw"] = updated.get("items_raw", job.get("items_raw", []))
        job["line_items"] = updated.get("line_items", job.get("line_items", ""))

        total_cents = updated.get("total_cents")
        if total_cents is None:
            total_cents = updated.get("total", job.get("total_cents", job.get("total", 0)))
        total_cents = int(total_cents)

        job["total"] = total_cents
        job["total_cents"] = total_cents
        job["total_amount"] = updated.get("total_amount") or f"{total_cents/100:.2f}"

        job["total_kes_cents"] = updated.get("total_kes_cents")
        job["total_usd_cents"] = updated.get("total_usd_cents")
        job["total_usd_kes_cents"] = updated.get("total_usd_kes_cents")

        inv_id = job["inv_id"]
        pin = job["pin"]
        doc_type = job["doc_type"]
        cuin = job.get("cuin")

        if doc_type == "credit_note":
            payload = self.build_txt_payload(
                inv_id, pin, job["line_items"], job["total_cents"],
                doc_type="credit_note", cuin=cuin
            )
        else:
            payload = self.build_txt_payload(
                inv_id, pin, job["line_items"], job["total_cents"],
                doc_type="invoice"
            )

        job["txt_filename"] = payload["filename"]
        job["txt_content"] = payload["content"]
        job["needs_cuin"] = payload["needs_cuin"]

        needs = job.get("needs")
        if isinstance(needs, dict):
            if needs.get("type") == "rate":
                job["needs"] = None
            elif needs.get("type") == "multi":
                remaining = [x for x in (needs.get("items") or []) if x.get("type") != "rate"]
                job["needs"] = (
                    {"type": "multi", "items": remaining}
                    if len(remaining) > 1
                    else (remaining[0] if remaining else None)
                )

        return job

    # ---------------------------------------------------------------------
    # Helpers
    # ---------------------------------------------------------------------
    @staticmethod
    def _normalize_crlf(s: str) -> str:
        return s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")

    @staticmethod
    def _safe_remove(path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    # ---------------------------------------------------------------------
    # Robust watch-folder TXT write
    # ---------------------------------------------------------------------
    def write_txt_to_watch_folder(
        self,
        filename: str,
        content: str,
        *,
        watch_encoding: str = "cp1252",
        use_crlf: bool = True,
        also_save_local: bool = False,
        settle_ms: int = 800,
        replace_retries: int = 12,
        replace_sleep_s: float = 0.25,
    ) -> dict:
        """
        Writes the TXT to a staging directory that is a SIBLING of the watch
        folder (same parent, same drive), then moves it into the watch folder
        under the FINAL filename in one atomic os.replace() call.

        Why sibling and not tempfile.gettempdir():
          - The system temp dir may be on a different drive (e.g. C:\\Users\\...
            vs a network share Z:\\FBtemp\\Ticket). os.replace() across drives
            is not atomic — it falls back to a copy+delete, meaning the file
            briefly exists as an incomplete copy inside the watch folder.
          - A sibling directory on the same drive guarantees os.replace() is a
            single-instruction rename: the file appears in the watch folder
            fully formed and instantaneously.

        Why NOT inside the watch folder:
          - Aggressive watcher software picks up ANY file that appears there,
            including .tmp files, and can grab/delete them before os.replace()
            fires — causing WinError 2 ("file not found").

        No file handle is ever re-opened after writing. No polling. No lock.
        """
        txt_save_path, _, _, fb_watch_folder, _ = self.createDir()

        for p in [txt_save_path, fb_watch_folder]:
            os.makedirs(p, exist_ok=True)

        if use_crlf:
            content = self._normalize_crlf(content)

        # Optional local archive copy (disabled by default)
        local_archive_path = None
        if also_save_local:
            local_archive_path = os.path.join(txt_save_path, filename)
            with open(local_archive_path, "w", encoding=watch_encoding, newline="") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            # Handle is closed here — no lingering lock

        # Staging dir: sibling of watch folder, same drive, never watched
        staging_dir = os.path.join(os.path.dirname(fb_watch_folder), "_ocr_staging")
        os.makedirs(staging_dir, exist_ok=True)
        staging_path = os.path.join(staging_dir, f"{time.time_ns()}_{filename}")

        # Write fully to staging — handle is closed before we attempt the rename
        with open(staging_path, "w", encoding=watch_encoding, newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        final_watch_path = os.path.join(fb_watch_folder, filename)

        try:
            # Small settle pause so the network/OS flushes the staging write
            if settle_ms:
                time.sleep(settle_ms / 1000.0)

            success = False
            last_err = None

            for _ in range(replace_retries):
                try:
                    # Atomic single-drive rename — file appears fully formed
                    os.replace(staging_path, final_watch_path)
                    success = True
                    staging_path = None  # ownership transferred; don't delete
                    break
                except FileNotFoundError as e:
                    # Staging file missing — something external removed it
                    last_err = e
                    break
                except OSError as e:
                    last_err = e
                    time.sleep(replace_sleep_s)

            if not success:
                raise RuntimeError(
                    f"Failed to publish TXT to watch folder: {last_err}"
                )

        finally:
            # Clean up staging file only if rename never succeeded
            if staging_path:
                self._safe_remove(staging_path)

        return {
            "watch_path": final_watch_path,
            "local_archive_path": local_archive_path,
        }

    # ---------------------------------------------------------------------
    # Send TXT
    # ---------------------------------------------------------------------
    def send_txt(self, job: dict, cuin: str | None = None) -> dict:
        # Prevent rewriting the same file if already sent
        existing_sent = job.get("txt_sent_path")
        if existing_sent and os.path.exists(existing_sent):
            return job

        inv_id = job["inv_id"]
        pin = job["pin"]
        line_items = job["line_items"]

        total_cents = int(job.get("total_cents", job.get("total", 0)))
        doc_type = job["doc_type"]

        if doc_type == "credit_note":
            if not cuin:
                raise RuntimeError("CUIN required for credit note.")
            payload = self.build_txt_payload(inv_id, pin, line_items, total_cents, doc_type="credit_note", cuin=cuin)
        else:
            payload = self.build_txt_payload(inv_id, pin, line_items, total_cents, doc_type="invoice")

        job["txt_filename"] = payload["filename"]
        job["txt_content"] = payload["content"]
        job["needs_cuin"] = payload["needs_cuin"]
        job["needs"] = None

        paths = self.write_txt_to_watch_folder(
            payload["filename"],
            payload["content"],
            watch_encoding="cp1252",
            use_crlf=True,
            also_save_local=False,
            settle_ms=800,
            replace_retries=12,
            replace_sleep_s=0.25,
        )

        job["txt_sent_path"] = paths.get("watch_path")
        job["watch_txt_path"] = paths.get("watch_path")
        job["local_txt_archive_path"] = paths.get("local_archive_path")
        job["local_txt_path"] = paths.get("local_archive_path") or paths.get("watch_path")

        return job

    # ---------------------------------------------------------------------
    # Overlay
    # ---------------------------------------------------------------------
    def finish_overlay(self, job: dict, move_original: bool = True, output_suffix: str | None = None) -> dict:
        pdf_path = job["pdf_path"]
        inv_id = job["inv_id"]

        merged = self.pdfgen.mergePDF(pdf_path, inv_id, output_suffix=output_suffix)

        job["final_pdf"] = merged.get("final_pdf")
        job["overlay"] = merged.get("overlay")

        processed_pdf_path = pdf_path
        if move_original:
            processed_dir = self.createDir()[2]
            os.makedirs(processed_dir, exist_ok=True)
            dst = os.path.join(processed_dir, os.path.basename(pdf_path))
            try:
                shutil.move(pdf_path, dst)
                processed_pdf_path = dst
            except Exception:
                processed_pdf_path = pdf_path

        job["original_pdf_processed_path"] = processed_pdf_path
        return job

    # ---------------------------------------------------------------------
    # End-to-end (NO prompts)
    # ---------------------------------------------------------------------
    def generate_invoice(
        self,
        pdf_path: str,
        move_original: bool = True,
        output_suffix: str | None = None,
        cuin: str | None = None,
        usd_rate: float | None = None,
    ) -> dict:
        job = self.prepare_job(pdf_path)

        cur = (job.get("currency") or "").upper()

        if cur in self.FX_CURRENCIES and job.get("rate") is None and usd_rate is not None:
            job = self.apply_usd_rate(job, usd_rate)

        if job.get("needs_cuin") and not cuin:
            raise RuntimeError("CUIN required for credit note (pass cuin=...).")

        needs = job.get("needs") or {}
        if isinstance(needs, dict) and (
            needs.get("type") == "rate"
            or (needs.get("type") == "multi" and any(x.get("type") == "rate" for x in needs.get("items", [])))
        ):
            raise RuntimeError("FX rate required (pass usd_rate=...).")

        job = self.send_txt(job, cuin=cuin)
        job = self.finish_overlay(job, move_original=move_original, output_suffix=output_suffix)
        return job