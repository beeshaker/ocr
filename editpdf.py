import configparser
import os
import time

import PyPDF2 as pypdf
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.utils import ImageReader
import qrcode

from conn import Conn

# Optional printer selection UI (some deployments won't ship this module)
try:
    from test import PrinterSelectDialog  # type: ignore
except Exception:
    PrinterSelectDialog = None  # noqa

try:
    from tkinter import messagebox
except Exception:
    messagebox = None


class PDFGen:
    """
    Behavior change requested:
      - If QR.x_pos_word == 0 in settings.ini, draw the QR code ABOVE the text block.
      - Otherwise, keep the legacy layout (text to the right of the QR).

    settings.ini:
      [QR]
      x_pos=...
      y_pos=...
      x_pos_word=...   ; if 0 -> QR above text
    """

    # ---------------------------
    # helpers
    # ---------------------------
    def _read_settings(self) -> configparser.ConfigParser:
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(r"C:\NewAgeOcr\QR\settings.ini")
        return cfg

    @staticmethod
    def _to_crlf(s: str) -> str:
        return s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")

    # ---------------------------
    # QR IMAGE (for PDF overlay)
    # ---------------------------
    def generateCode(self, url: str) -> str:
        path = r"C:\NewAgeOcr\QR"
        os.makedirs(path, exist_ok=True)

        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=1,
            border=4,
        )
        qr.add_data(url)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")
        completeName = os.path.join(path, "url_qrcode.png")
        img.save(completeName)
        return completeName

    def drawPDF(self, date, cuin, cusn, qrcode_url) -> str:
        """
        If x_pos_word == 0:
          - QR goes above
          - Text goes below QR (aligned to same x)

        Else (legacy):
          - QR at (x, y)
          - Text at (x + x_pos_word, y + offsets)
        """
        path = self.generateCode(qrcode_url)

        cfg = self._read_settings()

        x = int(cfg.get("QR", "x_pos"))
        y = int(cfg.get("QR", "y_pos"))
        x_word = int(cfg.get("QR", "x_pos_word"))

        pdf_path = r"C:\NewAgeOcr\QR"
        os.makedirs(pdf_path, exist_ok=True)

        pdf_filename = "overlay.pdf"
        pdf_file = os.path.join(pdf_path, pdf_filename)

        qr_img = ImageReader(path)
        canvas = Canvas(pdf_file)
        canvas.setFont("Helvetica", 10)

        if x_word == 0:
            # --- NEW MODE: QR above text ---
            # Draw QR slightly higher than the configured y so that the text fits below it.
            # These offsets are conservative and work with the default qrcode box_size=1/border=4.
            qr_y = y + 24  # lift QR up
            text_x = x     # align text with QR left edge
            text_y_top = y + 18  # first line below QR

            canvas.drawImage(qr_img, x, qr_y, mask="auto")
            canvas.drawString(text_x, text_y_top,       "Date: " + str(date))
            canvas.drawString(text_x, text_y_top - 10,  "CUSN: " + str(cusn))
            canvas.drawString(text_x, text_y_top - 20,  "CUIN: " + str(cuin))
        else:
            # --- LEGACY MODE: text to the right of QR ---
            canvas.drawImage(qr_img, x, y, mask="auto")
            canvas.drawString((x + x_word), (y + 30), "Date: " + str(date))
            canvas.drawString((x + x_word), (y + 20), "CUSN: " + str(cusn))
            canvas.drawString((x + x_word), (y + 10), "CUIN: " + str(cuin))

        canvas.save()
        return pdf_file

    # ---------------------------
    # TXT HEADER (optional)
    # ---------------------------
    def build_qr_txt_header(self, inv: str) -> str:
        listitems = Conn().connection(inv)

        datee = listitems.get("date", "")
        cuin = listitems.get("cuin", "")
        cusn = listitems.get("cusn", "")
        qrcode_url = listitems.get("qrcode", "")

        header = (
            "===== QR / VERIFY INFO =====\n"
            f"DATE : {datee}\n"
            f"CUSN : {cusn}\n"
            f"CUIN : {cuin}\n"
            f"QR   : {qrcode_url}\n"
            "============================\n"
        )

        cfg = self._read_settings()
        use_crlf = cfg.getint("TXT", "use_crlf", fallback=1) == 1
        return self._to_crlf(header) if use_crlf else header

    def should_include_qr_header(self) -> bool:
        cfg = self._read_settings()
        return cfg.getint("TXT", "include_qr_header", fallback=0) == 1

    # ---------------------------
    # PDF MERGE
    # ---------------------------
    def mergePDF(self, inv_path, inv, output_suffix: str | None = None):
        """
        Reads DB overlay values for `inv`, overlays them onto last page, and writes final PDF.

        Returns:
          {
            "final_pdf": "...",
            "overlay": {"date":..., "cuin":..., "cusn":..., "qrcode":...},
            "txt_header": "..."   # only if settings.ini include_qr_header=1
          }
        """
        listitems = Conn().connection(inv)

        # Keep a small wait for external system propagation (legacy)
        time.sleep(1)

        datee = listitems.get("date")
        cuin = listitems.get("cuin")
        cusn = listitems.get("cusn")
        qrcode_url = listitems.get("qrcode")

        overlay_pdf = self.drawPDF(datee, cuin, cusn, qrcode_url)

        with open(inv_path, "rb") as inFile, open(overlay_pdf, "rb") as overlay:
            original = pypdf.PdfReader(inFile)
            background = original.pages[-1]
            foreground = pypdf.PdfReader(overlay).pages[-1]

            background.merge_page(foreground)

            writer = pypdf.PdfWriter()
            for i in range(len(original.pages)):
                writer.add_page(original.pages[i])

            directory = r"C:\NewAgeOcr\Final Invoice"
            os.makedirs(directory, exist_ok=True)

            suffix = output_suffix or ""
            file = f"{inv}{suffix}.pdf"
            filename = os.path.join(directory, file)

            with open(filename, "wb") as outFile:
                writer.write(outFile)

        time.sleep(0.2)

        result = {
            "final_pdf": filename,
            "overlay": {
                "date": datee,
                "cuin": cuin,
                "cusn": cusn,
                "qrcode": qrcode_url,
            },
        }

        if self.should_include_qr_header():
            result["txt_header"] = self.build_qr_txt_header(inv)

        return result

    # ---------------------------
    # Printer selection (unchanged)
    # ---------------------------
    def select_printer(self):
        if PrinterSelectDialog is None:
            return None

        dialog = PrinterSelectDialog()
        while True:
            currentprinter = dialog.get_printer_name()
            if currentprinter:
                return currentprinter
            elif getattr(dialog, "window_closed", False):
                return None
            else:
                if messagebox:
                    messagebox.showerror(
                        "No Printer Selected",
                        "You haven't selected a printer. Please choose a printer to proceed.",
                    )
                dialog = PrinterSelectDialog()