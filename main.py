# main.py
import ctypes
import hashlib
import hmac
import base64
import json
import os
import queue
import socket
import shutil
import sys
import threading
import time
import csv
from datetime import datetime, timezone
from pathlib import Path
from tkinter import Tk, ttk, Text, BOTH, END, StringVar, BooleanVar
from tkinter import messagebox as tkmessagebox
from tkinter import simpledialog, filedialog
import configparser
import tkinter as tk

from stats_store import StatsStore
import pymongo
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from movefiles import movefiles
from dedupe_store import DedupeStore

# Optional PDF preview
try:
    import fitz  # PyMuPDF
    from PIL import Image, ImageTk
    import io
    PREVIEW_OK = True
except Exception:
    PREVIEW_OK = False

# Optional PIL (logo rendering)
try:
    from PIL import Image, ImageTk
    PIL_OK = True
except Exception:
    PIL_OK = False


# ===================== CONFIG =====================
MONGO_URL = "mongodb+srv://REPLACE_WITH_NEW_USER:REPLACE_WITH_NEW_PASSWORD@cluster0.stcbdtj.mongodb.net/?retryWrites=true&w=majority"
DB_NAME = "mydatabase"
COLL_NAME = "activated_keys"

CACHE_PATH = Path(r"C:\NewAgeOcr\license.json")
OFFLINE_LICENSE_PATH = Path(r"C:\NewAgeOcr\offline_license.json")

STATE_DB = r"C:\NewAgeOcr\state\processed_files.db"
STATS_DB = r"C:\NewAgeOcr\state\stats.db"

LOGO_PATH = "logo.png"  # place logo.png next to main.py (or change path here)

# where to move duplicates when user chooses NO
DUPLICATE_DIR = r"C:\NewAgeOcr\Duplicates"

# change this before building and keep it private
OFFLINE_LICENSE_SECRET = b"CHANGE_THIS_TO_A_LONG_RANDOM_PRIVATE_SECRET_2026"

# how long a recent online cache remains trusted if MongoDB is down
ONLINE_CACHE_GRACE_DAYS = 14


# ===================== HELPERS =====================
def machine_hostname() -> str:
    return socket.gethostname()


def machine_ip() -> str:
    try:
        return socket.gethostbyname(machine_hostname())
    except Exception:
        return "0.0.0.0"


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def wait_for_file_ready(path: str, timeout_s: int = 30) -> bool:
    """
    Wait until file size stabilizes and file can be opened.
    This prevents hashing/processing while a PDF is still being written.
    """
    start = time.time()
    last_size = -1
    stable_hits = 0

    while time.time() - start < timeout_s:
        if not os.path.exists(path):
            return False

        try:
            size = os.path.getsize(path)
            if size > 0 and size == last_size:
                stable_hits += 1
            else:
                stable_hits = 0

            # require 2 consecutive stable reads
            if stable_hits >= 2:
                with open(path, "rb") as f:
                    f.read(64)
                return True

            last_size = size
        except Exception:
            pass

        time.sleep(0.5)

    return False


def load_cache() -> dict | None:
    try:
        if CACHE_PATH.exists():
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def save_cache(data: dict) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def mongo_collection():
    client = pymongo.MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    return client[DB_NAME][COLL_NAME]


def get_admin_password() -> str:
    cfg = configparser.ConfigParser()
    cfg.read(r"C:\NewAgeOcr\QR\settings.ini")
    return cfg.get("GUI", "admin_password", fallback="1234").strip() or "1234"


def money(cents: int) -> str:
    try:
        return f"{(int(cents) / 100):,.2f}"
    except Exception:
        return "0.00"


# ===================== OFFLINE LICENCE HELPERS =====================
def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(s: str) -> datetime | None:
    try:
        s = (s or "").strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _canonical_offline_payload(data: dict) -> bytes:
    payload = {
        "license_key": data.get("license_key", ""),
        "hostname": data.get("hostname", ""),
        "expires_at": data.get("expires_at", ""),
        "issued_at": data.get("issued_at", ""),
        "customer": data.get("customer", ""),
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False
    ).encode("utf-8")


def sign_offline_license_payload(data: dict) -> str:
    sig = hmac.new(
        OFFLINE_LICENSE_SECRET,
        _canonical_offline_payload(data),
        hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(sig).decode("ascii")


def verify_offline_license(data: dict) -> tuple[bool, str]:
    try:
        if not isinstance(data, dict):
            return False, "Offline licence file format is invalid."

        host = machine_hostname()
        hostname = (data.get("hostname") or "").strip()
        expires_at = _parse_iso_utc(data.get("expires_at") or "")
        signature = (data.get("signature") or "").strip()

        if not hostname:
            return False, "Offline licence file has no hostname."

        if hostname.lower() != host.lower():
            return False, f"Offline licence is for '{hostname}', not this machine '{host}'."

        if expires_at is None:
            return False, "Offline licence expiry is invalid."

        if _utc_now() > expires_at:
            return False, "Offline licence has expired."

        expected = sign_offline_license_payload({
            "license_key": data.get("license_key", ""),
            "hostname": hostname,
            "expires_at": data.get("expires_at", ""),
            "issued_at": data.get("issued_at", ""),
            "customer": data.get("customer", ""),
        })

        if not hmac.compare_digest(signature, expected):
            return False, "Offline licence signature is invalid."

        return True, "OK"

    except Exception as e:
        return False, f"Offline licence verification failed: {e}"


def load_offline_license() -> dict | None:
    try:
        if OFFLINE_LICENSE_PATH.exists():
            with open(OFFLINE_LICENSE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def cache_is_within_grace(cache: dict, grace_days: int = ONLINE_CACHE_GRACE_DAYS) -> bool:
    try:
        activated_at = cache.get("activated_at")
        if activated_at is None:
            return False
        activated_at = int(activated_at)
        age_seconds = time.time() - activated_at
        return age_seconds <= (grace_days * 24 * 60 * 60)
    except Exception:
        return False


def cache_matches_this_machine(cache: dict) -> bool:
    try:
        if not isinstance(cache, dict):
            return False
        return (
            (cache.get("hostname") or "").strip().lower() == machine_hostname().lower()
            and bool((cache.get("valid_key") or "").strip())
            and bool((cache.get("key") or "").strip())
        )
    except Exception:
        return False


# ===================== ACTIVATION =====================
def ensure_activation() -> None:
    """
    Activation flow:
    1. Try MongoDB first
    2. If MongoDB is unavailable:
       - allow recent online cache within grace period
       - allow signed offline licence file
    """
    host = machine_hostname()
    cache = load_cache()

    # --- Try online first
    try:
        coll = mongo_collection()

        if cache_matches_this_machine(cache):
            return

        existing = coll.find_one(
            {"hostname": host, "key": {"$exists": True}},
            {"valid_key": 1, "key": 1, "hostname": 1, "ip_address": 1, "activated_at": 1},
        )
        if existing:
            save_cache({
                "valid_key": existing.get("valid_key"),
                "key": existing.get("key"),
                "hostname": host,
                "ip_address": existing.get("ip_address"),
                "activated_at": existing.get("activated_at") or int(time.time()),
            })
            return

        _tmp_root = None
        try:
            _tmp_root = Tk()
            _tmp_root.withdraw()
            _tmp_root.attributes("-topmost", True)
        except Exception:
            _tmp_root = None

        try:
            user_key = simpledialog.askstring(
                title="Licence Key",
                prompt="Please input the licence key",
                parent=_tmp_root
            )
        except Exception:
            user_key = None
        finally:
            try:
                if _tmp_root is not None:
                    _tmp_root.destroy()
            except Exception:
                pass

        if not user_key:
            ctypes.windll.user32.MessageBoxW(None, "No licence key entered.", "Licence", 0)
            sys.exit(1)

        user_key = user_key.strip()

        key_doc = coll.find_one(
            {"valid_key": user_key},
            {"valid_key": 1, "hostname": 1, "key": 1}
        )
        if not key_doc:
            ctypes.windll.user32.MessageBoxW(None, "Invalid Licence Key!", "Invalid Licence Key", 0)
            sys.exit(1)

        if key_doc.get("key") and key_doc.get("hostname") and key_doc["hostname"] != host:
            ctypes.windll.user32.MessageBoxW(
                None,
                f"This licence key is already in use on another machine:\n{key_doc['hostname']}",
                "Licence Key in Use",
                0,
            )
            sys.exit(1)

        hashed = sha256_hex(user_key)
        activated_at = int(time.time())

        coll.update_one(
            {"valid_key": user_key},
            {
                "$set": {
                    "key": hashed,
                    "hostname": host,
                    "ip_address": machine_ip(),
                    "activated_at": activated_at,
                }
            },
            upsert=False,
        )

        save_cache({
            "valid_key": user_key,
            "key": hashed,
            "hostname": host,
            "ip_address": machine_ip(),
            "activated_at": activated_at,
        })

        ctypes.windll.user32.MessageBoxW(None, "Activation successful!", "Activation successful", 0)
        return

    except Exception:
        pass

    # --- If online unavailable, allow recent cached online activation
    if cache_matches_this_machine(cache) and cache_is_within_grace(cache):
        return

    # --- If online unavailable, allow signed offline licence
    offline = load_offline_license()
    if offline:
        ok, reason = verify_offline_license(offline)
        if ok:
            lk = (offline.get("license_key") or "").strip()
            save_cache({
                "valid_key": lk,
                "key": sha256_hex(lk) if lk else "offline-signed",
                "hostname": host,
                "ip_address": machine_ip(),
                "activated_at": int(time.time()),
                "offline": True,
                "offline_expires_at": offline.get("expires_at"),
            })
            ctypes.windll.user32.MessageBoxW(
                None,
                "Offline signed licence accepted.",
                "Offline activation",
                0,
            )
            return

    msg = (
        "Activation server unreachable.\n\n"
        "No recent online cache was found and no valid signed offline licence is available.\n\n"
        f"Expected offline file:\n{OFFLINE_LICENSE_PATH}"
    )
    ctypes.windll.user32.MessageBoxW(None, msg, "Activation error", 0)
    sys.exit(1)


# ===================== GUI APP =====================
class OCRGuiApp:
    def __init__(self):
        self.root = Tk()
        self.root.title("DigiAge OCR Monitor (Approval)")
        self.root.geometry("1450x860")

        ICON_ICO = Path(__file__).with_name("DigiAge.ico")
        LOGO_PNG = Path(__file__).with_name("logo.png")

        try:
            if ICON_ICO.exists():
                self.root.iconbitmap(default=str(ICON_ICO))
        except Exception:
            pass

        try:
            if LOGO_PNG.exists():
                img = tk.PhotoImage(file=str(LOGO_PNG))
                self.root.iconphoto(True, img)
                self._logo_icon_ref = img
        except Exception:
            pass

        self.q = queue.Queue()
        self.mover = movefiles()
        self.dedupe = DedupeStore(STATE_DB)
        self.stats = StatsStore(STATS_DB)

        self.admin_password = get_admin_password()
        self.is_admin = BooleanVar(value=False)
        self.auto_approve = BooleanVar(value=False)
        self.search_var = StringVar(value="")
        self.preview_mode = StringVar(value="final")

        self._all_jobs: dict[str, dict] = {}
        self.selected_key: str | None = None
        self._preview_img_ref = None

        self.fx_rate_var = StringVar(value="")
        self.fx_rate_hint_var = StringVar(value="")

        self.report_win = None
        self.report_kpi_vars = {}
        self.report_canvas_donut = None
        self.report_canvas_hs = None
        self.report_canvas_items = None
        self._report_refresh_job = None
        self._report_resize_job = None

        self._watch_lock = threading.Lock()
        self._inflight_paths: set[str] = set()
        self._recent_paths: dict[str, float] = {}
        self._event_cooldown_s = 8.0

        self.observer = None

        # safe placeholder because original pasted code references it
        self.btn_reprocess = None

        def _on_main_close():
            try:
                if self.observer is not None:
                    try:
                        self.observer.stop()
                    except Exception:
                        pass
                    try:
                        self.observer.join(timeout=2)
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass

        self.root.protocol("WM_DELETE_WINDOW", _on_main_close)

        self._apply_theme()
        self._make_root_scrollable()
        self._build_ui(parent=self._scroll_frame)

        os.makedirs(DUPLICATE_DIR, exist_ok=True)

        self._start_watcher()
        self.root.after(200, self._poll_queue)

        self.fx_rate_var.trace_add("write", lambda *_: self._update_approve_gate_for_selected())

    # ---------------- Needs helpers
    def _job_needs_rate(self, job: dict) -> bool:
        needs = job.get("needs")
        if not isinstance(needs, dict):
            return False
        if needs.get("type") == "rate":
            return True
        if needs.get("type") == "multi":
            return any(x.get("type") == "rate" for x in (needs.get("items") or []))
        return False

    def _parse_fx_rate_3dp(self, s: str) -> float | None:
        try:
            s = (s or "").strip().replace(",", "")
            if not s:
                return None
            r = float(s)
            if r <= 0:
                return None
            if round(r, 3) != r:
                return None
            return r
        except Exception:
            return None

    def _update_approve_gate_for_selected(self):
        try:
            if not self.selected_key:
                if hasattr(self, "fx_rate_frame"):
                    self.fx_rate_frame.pack_forget()
                self.fx_rate_hint_var.set("")
                return

            j = self._all_jobs.get(self.selected_key, {})
            status = (j.get("status") or "")
            if status != "Pending Approval":
                if hasattr(self, "fx_rate_frame"):
                    self.fx_rate_frame.pack_forget()
                self.fx_rate_hint_var.set("")
                return

            cur = (j.get("currency") or "").upper()
            needs_rate = self._job_needs_rate(j) and (cur in ("USD", "EUR")) and (not j.get("rate"))

            if not needs_rate:
                if hasattr(self, "fx_rate_frame"):
                    self.fx_rate_frame.pack_forget()
                self.fx_rate_hint_var.set("")
                return

            if hasattr(self, "fx_rate_frame"):
                self.fx_rate_frame.pack(fill="x", padx=12, pady=(8, 0))

            rate_val = self._parse_fx_rate_3dp(self.fx_rate_var.get())
            if rate_val is None:
                self.fx_rate_hint_var.set(f"{cur} rate required (KES per 1 {cur}), up to 3dp (e.g. 156.250).")
                try:
                    self.btn_approve.configure(state="disabled")
                except Exception:
                    pass
            else:
                self.fx_rate_hint_var.set(f"{cur} rate OK: {rate_val:,.3f}")
                try:
                    self.btn_approve.configure(state="normal")
                except Exception:
                    pass

        except Exception:
            pass

    def _prompt_cuin_19digit(self) -> str | None:
        while True:
            cuin = simpledialog.askstring(
                title="CUIN Required",
                prompt="Please input the 19 digit CUIN no. of the original invoice:",
            )
            if cuin is None:
                return None
            cuin = (cuin or "").strip()

            if len(cuin) != 19 or (not cuin.isdigit()):
                tkmessagebox.showerror("Invalid CUIN", "CUIN must be exactly 19 digits (numbers only).")
                continue

            return cuin

    def _prompt_fx_rate_3dp(self, currency: str) -> float | None:
        currency = (currency or "USD").upper()
        while True:
            s = simpledialog.askstring(
                title=f"{currency} Rate Required",
                prompt=f"Please input the {currency} rate (KES per 1 {currency}) up to 3 decimal places:",
            )
            if s is None:
                return None

            s = (s or "").strip().replace(",", "")
            try:
                r = float(s)
            except Exception:
                tkmessagebox.showerror("Invalid Rate", "Please enter a valid number.")
                continue

            if r <= 0:
                tkmessagebox.showerror("Invalid Rate", "Rate must be greater than 0.")
                continue

            if round(r, 3) != r:
                tkmessagebox.showerror("Invalid Rate", "Rate must be up to 3 decimal places.")
                continue

            return r

    def _prompt_usd_rate_3dp(self) -> float | None:
        return self._prompt_fx_rate_3dp("USD")

    def _apply_usd_rate_to_job(self, j: dict, usd_rate: float) -> None:
        self.mover.apply_usd_rate(j, usd_rate)

    def _refresh_txt_preview_from_job(self, j: dict):
        try:
            doc_type = j.get("doc_type") or j.get("type")
            if doc_type == "credit_note" and j.get("cuin"):
                total_cents = int(j.get("total_cents", j.get("total", 0)))
                payload = self.mover.build_txt_payload(
                    j.get("inv_id"),
                    j.get("pin"),
                    j.get("line_items"),
                    total_cents,
                    doc_type="credit_note",
                    cuin=j.get("cuin"),
                )
                j["txt_filename"] = payload.get("filename")
                j["txt_content"] = payload.get("content") or ""
                j["needs_cuin"] = payload.get("needs_cuin", False)
        except Exception:
            pass

    # ---------------- Theme / Styling
    def _apply_theme(self):
        self.COLORS = {
            "bg": "#F6F8FA",
            "card": "#FFFFFF",
            "text": "#111111",
            "muted": "#6B7280",
            "teal": "#00A0C0",
            "orange": "#F08000",
            "border": "#E5E7EB",
            "danger": "#DC2626",
            "success": "#16A34A",
            "warn": "#F59E0B",
        }

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        self.root.configure(bg=self.COLORS["bg"])

        style.configure(".", font=("Segoe UI", 10))
        style.configure("TFrame", background=self.COLORS["bg"])
        style.configure("TLabel", background=self.COLORS["bg"], foreground=self.COLORS["text"])
        style.configure("TLabelframe", background=self.COLORS["bg"])
        style.configure(
            "TLabelframe.Label",
            background=self.COLORS["bg"],
            foreground=self.COLORS["text"],
            font=("Segoe UI", 10, "bold"),
        )

        style.configure("Accent.TButton", background=self.COLORS["teal"], foreground="white", padding=(12, 8))
        style.map(
            "Accent.TButton",
            background=[("active", "#008EAA"), ("disabled", self.COLORS["border"])],
            foreground=[("disabled", self.COLORS["muted"])],
        )

        style.configure("Warn.TButton", background=self.COLORS["orange"], foreground="white", padding=(12, 8))
        style.map(
            "Warn.TButton",
            background=[("active", "#D96E00"), ("disabled", self.COLORS["border"])],
            foreground=[("disabled", self.COLORS["muted"])],
        )

        style.configure("Danger.TButton", background=self.COLORS["danger"], foreground="white", padding=(12, 8))
        style.map(
            "Danger.TButton",
            background=[("active", "#B91C1C"), ("disabled", self.COLORS["border"])],
            foreground=[("disabled", self.COLORS["muted"])],
        )

        style.configure(
            "Treeview",
            background=self.COLORS["card"],
            fieldbackground=self.COLORS["card"],
            foreground=self.COLORS["text"],
            rowheight=28,
            bordercolor=self.COLORS["border"],
            borderwidth=1,
        )

        style.configure(
            "Treeview.Heading",
            font=("Segoe UI", 10, "bold"),
            background="#EEF2F7",
            foreground=self.COLORS["text"],
            padding=(8, 6),
        )

        style.map("Treeview", background=[("selected", "#D9F2F8")], foreground=[("selected", self.COLORS["text"])])

    # ---------------- Scrollable Root
    def _make_root_scrollable(self):
        self._scroll_canvas = tk.Canvas(self.root, bg=self.COLORS["bg"], highlightthickness=0)
        self._scroll_vbar = ttk.Scrollbar(self.root, orient="vertical", command=self._scroll_canvas.yview)
        self._scroll_canvas.configure(yscrollcommand=self._scroll_vbar.set)

        self._scroll_vbar.pack(side="right", fill="y")
        self._scroll_canvas.pack(side="left", fill="both", expand=True)

        self._scroll_frame = tk.Frame(self._scroll_canvas, bg=self.COLORS["bg"])
        self._scroll_window = self._scroll_canvas.create_window((0, 0), window=self._scroll_frame, anchor="nw")

        def _on_frame_configure(_evt=None):
            self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))

        def _on_canvas_configure(_evt=None):
            canvas_w = self._scroll_canvas.winfo_width()
            self._scroll_canvas.itemconfig(self._scroll_window, width=canvas_w)

        self._scroll_frame.bind("<Configure>", _on_frame_configure)
        self._scroll_canvas.bind("<Configure>", _on_canvas_configure)

        def _on_mousewheel(event):
            delta = event.delta
            if delta == 0:
                return
            self._scroll_canvas.yview_scroll(int(-1 * (delta / 120)), "units")

        def _on_linux_scroll_up(_e):
            self._scroll_canvas.yview_scroll(-3, "units")

        def _on_linux_scroll_down(_e):
            self._scroll_canvas.yview_scroll(3, "units")

        self._scroll_canvas.bind_all("<MouseWheel>", _on_mousewheel)
        self._scroll_canvas.bind_all("<Button-4>", _on_linux_scroll_up)
        self._scroll_canvas.bind_all("<Button-5>", _on_linux_scroll_down)

    # ---------------- UI
    def _build_ui(self, parent):
        accent = tk.Frame(parent, height=3, bg=self.COLORS["teal"])
        accent.pack(fill="x", padx=10, pady=(0, 10))

        controls = tk.Frame(parent, bg=self.COLORS["bg"])
        controls.pack(fill="x", padx=10, pady=(0, 10))

        tk.Label(controls, text="Search:", bg=self.COLORS["bg"], fg=self.COLORS["muted"]).pack(side="left")
        search = ttk.Entry(controls, textvariable=self.search_var, width=40)
        search.pack(side="left", padx=8)
        self.search_var.trace_add("write", lambda *_: self._refresh_tables())

        admin_chk = ttk.Checkbutton(controls, text="Admin mode", variable=self.is_admin, command=self._on_admin_toggle)
        admin_chk.pack(side="left", padx=(12, 8))

        auto_chk = ttk.Checkbutton(controls, text="Auto-approve", variable=self.auto_approve)
        auto_chk.pack(side="left", padx=(0, 12))

        ttk.Button(
            controls,
            text="Open Visual Report",
            style="Accent.TButton",
            command=self.open_report_window,
        ).pack(side="left", padx=(10, 0))

        paned = ttk.Panedwindow(parent, orient="horizontal")
        paned.pack(fill=BOTH, expand=True, padx=10, pady=(0, 10))

        left = ttk.Frame(paned)
        right = ttk.Frame(paned)
        paned.add(left, weight=2)
        paned.add(right, weight=3)

        self.nb = ttk.Notebook(left)
        self.nb.pack(fill=BOTH, expand=True)

        tab_active = ttk.Frame(self.nb)
        tab_rejected = ttk.Frame(self.nb)
        self.nb.add(tab_active, text="Active")
        self.nb.add(tab_rejected, text="Rejected")

        cols = ("time", "filename", "status", "inv_id", "type")

        self.tree_active = ttk.Treeview(tab_active, columns=cols, show="headings", height=22)
        for c in cols:
            self.tree_active.heading(c, text=c.upper())
            self.tree_active.column(c, width=160 if c != "filename" else 380, anchor="w")
        self.tree_active.pack(fill=BOTH, expand=True)
        self.tree_active.bind("<<TreeviewSelect>>", lambda e: self.on_select(e, which="active"))

        self.tree_rejected = ttk.Treeview(tab_rejected, columns=cols, show="headings", height=22)
        for c in cols:
            self.tree_rejected.heading(c, text=c.upper())
            self.tree_rejected.column(c, width=160 if c != "filename" else 380, anchor="w")
        self.tree_rejected.pack(fill=BOTH, expand=True)
        self.tree_rejected.bind("<<TreeviewSelect>>", lambda e: self.on_select(e, which="rejected"))

        for t in (self.tree_active, self.tree_rejected):
            t.tag_configure("pending", background="#FFF7ED")
            t.tag_configure("sent", background="#ECFEFF")
            t.tag_configure("done", background="#F0FDF4")
            t.tag_configure("failed", background="#FEF2F2")
            t.tag_configure("rejected", background="#F3F4F6")

        self._row_map_active: dict[str, str] = {}
        self._row_map_rejected: dict[str, str] = {}

        self.right_nb = ttk.Notebook(right)
        self.right_nb.pack(fill="both", expand=True)

        tab_ops = ttk.Frame(self.right_nb)
        self.right_nb.add(tab_ops, text="Processing")

        right_canvas = tk.Frame(tab_ops, bg=self.COLORS["bg"])
        right_canvas.pack(fill="both", expand=True)

        kpi_row = tk.Frame(right_canvas, bg=self.COLORS["bg"])
        kpi_row.pack(fill="x", pady=(0, 10))

        self.kpi_pending_var = StringVar(value="0")
        self.kpi_sent_var = StringVar(value="0")
        self.kpi_done_var = StringVar(value="0")
        self.kpi_failed_var = StringVar(value="0")

        def kpi_card(parent_, title, var, color):
            card = tk.Frame(parent_, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
            card.pack(side="left", padx=6, ipadx=12, ipady=8)
            bar = tk.Frame(card, bg=color, height=4)
            bar.pack(fill="x", side="top")
            tk.Label(card, text=title, bg="white", fg=self.COLORS["muted"], font=("Segoe UI", 9, "bold")).pack(
                anchor="w", padx=10, pady=(8, 0)
            )
            tk.Label(card, textvariable=var, bg="white", fg=self.COLORS["text"], font=("Segoe UI", 16, "bold")).pack(
                anchor="w", padx=10, pady=(0, 8)
            )
            return card

        kpi_card(kpi_row, "Pending", self.kpi_pending_var, self.COLORS["orange"])
        kpi_card(kpi_row, "Sent", self.kpi_sent_var, self.COLORS["teal"])
        kpi_card(kpi_row, "Done", self.kpi_done_var, self.COLORS["success"])
        kpi_card(kpi_row, "Failed", self.kpi_failed_var, self.COLORS["danger"])

        details_card = tk.Frame(right_canvas, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        details_card.pack(fill="x", pady=(0, 10))

        tk.Label(details_card, text="Details", bg="white", fg=self.COLORS["text"], font=("Segoe UI", 11, "bold")).pack(
            anchor="w", padx=12, pady=(10, 0)
        )

        self.details_var = StringVar(value="Select a job to view details.")
        self.details_label = tk.Label(
            details_card,
            textvariable=self.details_var,
            bg="white",
            fg=self.COLORS["text"],
            justify="left",
            anchor="w",
            font=("Segoe UI", 10),
        )
        self.details_label.pack(fill="x", padx=12, pady=(8, 6))

        self.timeline = tk.Canvas(details_card, height=42, bg="white", highlightthickness=0)
        self.timeline.pack(fill="x", padx=12, pady=(0, 12))

        actions_card = tk.Frame(right_canvas, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        actions_card.pack(fill="x", pady=(0, 10))

        tk.Label(actions_card, text="Actions", bg="white", fg=self.COLORS["text"], font=("Segoe UI", 11, "bold")).pack(
            anchor="w", padx=12, pady=(10, 0)
        )

        actions_row = tk.Frame(actions_card, bg="white")
        actions_row.pack(fill="x", padx=12, pady=(8, 0))

        self.btn_approve = ttk.Button(
            actions_row, text="Approve & Send TXT", command=self.approve_selected, state="disabled", style="Accent.TButton"
        )
        self.btn_reject = ttk.Button(
            actions_row, text="Reject", command=self.reject_selected, state="disabled", style="Danger.TButton"
        )
        self.btn_approve.pack(side="left", padx=(0, 10))
        self.btn_reject.pack(side="left")

        self.fx_rate_frame = tk.Frame(actions_card, bg="white")
        fx_row = tk.Frame(self.fx_rate_frame, bg="white")
        fx_row.pack(fill="x", padx=0, pady=(6, 0))

        self.fx_rate_label = tk.Label(
            fx_row, text="FX Rate (KES per 1 unit):", bg="white", fg=self.COLORS["muted"]
        )
        self.fx_rate_label.pack(side="left")

        self.fx_rate_entry = ttk.Entry(fx_row, textvariable=self.fx_rate_var, width=16)
        self.fx_rate_entry.pack(side="left", padx=(8, 0))

        self.fx_rate_hint_lbl = tk.Label(
            self.fx_rate_frame, textvariable=self.fx_rate_hint_var, bg="white", fg=self.COLORS["muted"], justify="left"
        )
        self.fx_rate_hint_lbl.pack(anchor="w", pady=(2, 0))

        self.fx_rate_frame.pack_forget()

        txt_card = tk.Frame(right_canvas, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        txt_card.pack(fill="x", pady=(0, 10))

        tk.Label(txt_card, text="TXT Preview (what will be sent)", bg="white", fg=self.COLORS["text"],
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 0))

        self.txt_preview = Text(
            txt_card,
            height=10,
            bg="#FCFCFD",
            fg=self.COLORS["text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.COLORS["border"],
        )
        self.txt_preview.pack(fill="x", padx=12, pady=(8, 12))

        preview_card = tk.Frame(right_canvas, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        preview_card.pack(fill="both", expand=True)

        top = tk.Frame(preview_card, bg="white")
        top.pack(fill="x", padx=12, pady=(10, 0))
        tk.Label(top, text="PDF Preview", bg="white", fg=self.COLORS["text"], font=("Segoe UI", 11, "bold")).pack(
            side="left"
        )

        toggle = tk.Frame(preview_card, bg="white")
        toggle.pack(fill="x", padx=12, pady=(8, 8))
        tk.Label(toggle, text="View:", bg="white", fg=self.COLORS["muted"]).pack(side="left")
        ttk.Radiobutton(toggle, text="Final", variable=self.preview_mode, value="final", command=self._refresh_preview).pack(
            side="left", padx=6
        )
        ttk.Radiobutton(
            toggle, text="Original", variable=self.preview_mode, value="original", command=self._refresh_preview
        ).pack(side="left", padx=6)

        self.pdf_label = tk.Label(
            preview_card,
            bg="#FCFCFD",
            fg=self.COLORS["muted"],
            text="Preview not available (install pymupdf + pillow).",
            relief="flat",
            anchor="center",
        )
        self.pdf_label.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        log_card = tk.Frame(parent, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        log_card.pack(fill="both", expand=False, padx=10, pady=(0, 10))

        tk.Label(log_card, text="Audit / System Log", bg="white", fg=self.COLORS["text"],
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 0))

        self.log = Text(
            log_card,
            height=8,
            bg="#FCFCFD",
            fg=self.COLORS["text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.COLORS["border"],
        )
        self.log.pack(fill="both", expand=True, padx=12, pady=(8, 12))

        self._render_timeline("")

    # ===================== VISUAL REPORT WINDOW =====================
    def open_report_window(self):
        try:
            if self.report_win is not None and self.report_win.winfo_exists():
                self.report_win.deiconify()
                self.report_win.lift()
                self.report_win.focus_force()
                self.root.after(150, self._refresh_reports)
                return
        except Exception:
            pass

        self.report_win = tk.Toplevel(self.root)
        self.report_win.title("DigiAge OCR Monitor — Visual Report")
        self.report_win.geometry("1200x760")
        self.report_win.configure(bg=self.COLORS["bg"])

        def on_close():
            try:
                if self._report_refresh_job:
                    self.report_win.after_cancel(self._report_refresh_job)
            except Exception:
                pass
            self._report_refresh_job = None
            self.report_win.destroy()
            self.report_win = None

        self.report_win.protocol("WM_DELETE_WINDOW", on_close)

        self._build_report_window_ui(self.report_win)
        self.report_win.after(200, self._refresh_reports)
        self._schedule_report_refresh(interval_ms=5000)

    def _schedule_report_refresh(self, interval_ms: int = 5000):
        try:
            if self.report_win is None or not self.report_win.winfo_exists():
                self._report_refresh_job = None
                return
        except Exception:
            self._report_refresh_job = None
            return

        self._refresh_reports()
        self._report_refresh_job = self.report_win.after(interval_ms, lambda: self._schedule_report_refresh(interval_ms))

    def _export_report_csv(self):
        if self.report_win is None:
            return

        out_dir = filedialog.askdirectory(title="Choose folder to save CSV files")
        if not out_dir:
            return

        try:
            overview = self.stats.get_overview()
            hs = self.stats.get_hscode_totals_sent(limit=1000)
            items = self.stats.get_top_items(limit=1000)

            ov_path = os.path.join(out_dir, "digia_ge_ocr_overview.csv")
            with open(ov_path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["section", "key", "value"])
                for section_key in ("counts", "amounts", "rates"):
                    data = overview.get(section_key, {}) or {}
                    for k, v in data.items():
                        w.writerow([section_key, k, v])

            hs_path = os.path.join(out_dir, "digia_ge_ocr_hs_totals.csv")
            with open(hs_path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["hs_code", "total_kes_cents"])
                for label, val in hs or []:
                    w.writerow([label, int(val)])

            items_path = os.path.join(out_dir, "digia_ge_ocr_top_items.csv")
            with open(items_path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["item", "total_kes_cents"])
                for label, val in items or []:
                    w.writerow([label, int(val)])

            extra_done = False
            try:
                rec_path = os.path.join(out_dir, "digia_ge_ocr_records.csv")

                if hasattr(self.stats, "export_records_csv"):
                    getattr(self.stats, "export_records_csv")(rec_path)
                    extra_done = True
                elif hasattr(self.stats, "export_jobs_csv"):
                    getattr(self.stats, "export_jobs_csv")(rec_path)
                    extra_done = True
                elif hasattr(self.stats, "get_records"):
                    rows = getattr(self.stats, "get_records")()
                    self._write_dict_rows_csv(rec_path, rows)
                    extra_done = True
                elif hasattr(self.stats, "get_jobs"):
                    rows = getattr(self.stats, "get_jobs")()
                    self._write_dict_rows_csv(rec_path, rows)
                    extra_done = True
            except Exception as ex:
                self._log(f"[CSV] records export skipped/failed: {ex}")

            msg = f"Saved:\n- {ov_path}\n- {hs_path}\n- {items_path}"
            if extra_done:
                msg += "\n- digia_ge_ocr_records.csv"
            tkmessagebox.showinfo("CSV Export", msg)
            self._log(f"[CSV] Exported Visual Report CSVs to: {out_dir}")
        except Exception as ex:
            tkmessagebox.showerror("CSV Export Error", str(ex))
            self._log(f"[CSV] export failed: {ex}")

    @staticmethod
    def _write_dict_rows_csv(path: str, rows):
        rows = rows or []
        if not rows:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["no_data"])
            return

        header = set()
        for r in rows:
            if isinstance(r, dict):
                header.update(r.keys())
        header = list(sorted(header))

        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            for r in rows:
                if not isinstance(r, dict):
                    continue
                w.writerow([r.get(h, "") for h in header])

    def _build_report_window_ui(self, parent):
        self.report_kpi_vars = {}
        self.report_canvas_donut = None
        self.report_canvas_hs = None
        self.report_canvas_items = None

        report_wrap = tk.Frame(parent, bg=self.COLORS["bg"])
        report_wrap.pack(fill="both", expand=True, padx=10, pady=10)

        report_hdr = tk.Frame(report_wrap, bg=self.COLORS["bg"])
        report_hdr.pack(fill="x", pady=(0, 10))
        tk.Label(report_hdr, text="Visual Report", bg=self.COLORS["bg"], fg=self.COLORS["text"],
                 font=("Segoe UI", 14, "bold")).pack(side="left")

        btns = tk.Frame(report_hdr, bg=self.COLORS["bg"])
        btns.pack(side="right")
        ttk.Button(btns, text="Export CSV", style="Warn.TButton", command=self._export_report_csv).pack(side="right", padx=(8, 0))
        ttk.Button(btns, text="Refresh", style="Accent.TButton", command=self._refresh_reports).pack(side="right")

        report_kpi_row = tk.Frame(report_wrap, bg=self.COLORS["bg"])
        report_kpi_row.pack(fill="x", pady=(0, 10))

        def report_kpi(parent_, title, key, color, subtitle=""):
            var = StringVar(value="—")
            self.report_kpi_vars[key] = var
            card = tk.Frame(parent_, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
            card.pack(side="left", padx=6, ipadx=12, ipady=8)
            tk.Frame(card, bg=color, height=4).pack(fill="x", side="top")
            tk.Label(card, text=title, bg="white", fg=self.COLORS["muted"],
                     font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(8, 0))
            tk.Label(card, textvariable=var, bg="white", fg=self.COLORS["text"],
                     font=("Segoe UI", 14, "bold")).pack(anchor="w", padx=10, pady=(0, 0))
            if subtitle:
                tk.Label(card, text=subtitle, bg="white", fg=self.COLORS["muted"],
                         font=("Segoe UI", 9)).pack(anchor="w", padx=10, pady=(0, 8))
            else:
                tk.Label(card, text=" ", bg="white").pack(anchor="w", padx=10, pady=(0, 8))
            return card

        report_kpi(report_kpi_row, "KES Extracted", "kes_total", self.COLORS["teal"], "Total (KES invoices)")
        report_kpi(report_kpi_row, "USD Extracted", "usd_total", self.COLORS["orange"], "Total (USD invoices)")
        report_kpi(report_kpi_row, "USD as KES", "usd_as_kes", self.COLORS["success"], "Converted using user rates")
        report_kpi(report_kpi_row, "Avg USD Rate", "avg_rate", self.COLORS["warn"], "simple / weighted")

        charts = tk.Frame(report_wrap, bg=self.COLORS["bg"])
        charts.pack(fill="both", expand=True)

        left_col = tk.Frame(charts, bg=self.COLORS["bg"])
        left_col.pack(side="left", fill="both", expand=True, padx=(0, 6))

        donut_card = tk.Frame(left_col, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        donut_card.pack(fill="both", expand=True, pady=(0, 10))
        tk.Label(donut_card, text="Invoice Mix (USD vs KES)", bg="white", fg=self.COLORS["text"],
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 0))
        self.report_canvas_donut = tk.Canvas(donut_card, bg="white", highlightthickness=0, height=240)
        self.report_canvas_donut.pack(fill="both", expand=True, padx=12, pady=(8, 12))

        hs_card = tk.Frame(left_col, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        hs_card.pack(fill="both", expand=True)
        tk.Label(hs_card, text="Sent Totals by HS Code (KES equiv.)", bg="white", fg=self.COLORS["text"],
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 0))
        self.report_canvas_hs = tk.Canvas(hs_card, bg="white", highlightthickness=0)
        self.report_canvas_hs.pack(fill="both", expand=True, padx=12, pady=(8, 12))

        right_col = tk.Frame(charts, bg=self.COLORS["bg"])
        right_col.pack(side="left", fill="both", expand=True, padx=(6, 0))

        items_card = tk.Frame(right_col, bg="white", highlightbackground=self.COLORS["border"], highlightthickness=1)
        items_card.pack(fill="both", expand=True)
        tk.Label(items_card, text="Top Items (KES equiv.)", bg="white", fg=self.COLORS["text"],
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 0))
        self.report_canvas_items = tk.Canvas(items_card, bg="white", highlightthickness=0)
        self.report_canvas_items.pack(fill="both", expand=True, padx=12, pady=(8, 12))

        def debounced_redraw(_evt=None):
            if self._report_resize_job:
                try:
                    parent.after_cancel(self._report_resize_job)
                except Exception:
                    pass
            self._report_resize_job = parent.after(200, self._refresh_reports)

        parent.bind("<Configure>", debounced_redraw)

    def _refresh_reports(self):
        try:
            if self.report_win is None or not self.report_win.winfo_exists():
                return
        except Exception:
            return

        if not self.report_canvas_donut or not self.report_canvas_hs or not self.report_canvas_items:
            return

        try:
            overview = self.stats.get_overview()
            counts = overview.get("counts", {})
            amounts = overview.get("amounts", {})
            rates = overview.get("rates", {})

            kes_total = int(amounts.get("KES_total_kes_cents", 0))
            usd_total = int(amounts.get("USD_total_usd_cents", 0))
            usd_as_kes = int(amounts.get("USD_total_as_kes_cents", 0))

            usd_invoices = int(counts.get("USD_invoices", 0))
            kes_invoices = int(counts.get("KES_invoices", 0))

            avg_simple = float(rates.get("avg_rate_simple", 0.0))
            avg_weighted = float(rates.get("avg_rate_weighted", 0.0))

            if "kes_total" in self.report_kpi_vars:
                self.report_kpi_vars["kes_total"].set(f"KES {money(kes_total)}")
            if "usd_total" in self.report_kpi_vars:
                self.report_kpi_vars["usd_total"].set(f"USD {money(usd_total)}")
            if "usd_as_kes" in self.report_kpi_vars:
                self.report_kpi_vars["usd_as_kes"].set(f"KES {money(usd_as_kes)}")
            if "avg_rate" in self.report_kpi_vars:
                self.report_kpi_vars["avg_rate"].set(f"{avg_simple:,.3f} / {avg_weighted:,.3f}")

            hs = self.stats.get_hscode_totals_sent(limit=10)
            items = self.stats.get_top_items(limit=12)

            self._draw_donut(self.report_canvas_donut, usd_invoices, kes_invoices)
            self._draw_bars(
                self.report_canvas_hs,
                hs,
                value_fmt=lambda v: f"KES {money(v)}",
                label_max=16,
                bar_color=self.COLORS["teal"],
            )
            self._draw_bars(
                self.report_canvas_items,
                items,
                value_fmt=lambda v: f"KES {money(v)}",
                label_max=26,
                bar_color=self.COLORS["orange"],
            )
        except Exception as e:
            self._log(f"[REPORT] refresh failed: {e}")

    def _draw_donut(self, canvas: tk.Canvas, usd_count: int, kes_count: int):
        canvas.delete("all")
        w = max(canvas.winfo_width(), 10)
        h = max(canvas.winfo_height(), 10)

        pad = 10
        cx, cy = w // 2, h // 2
        r = min(w, h) // 2 - 20
        if r < 40:
            r = 40

        total = max(usd_count + kes_count, 1)
        usd_angle = int((usd_count / total) * 360)

        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#EEF2F7", outline=self.COLORS["border"], width=1)
        canvas.create_arc(
            cx - r, cy - r, cx + r, cy + r,
            start=90, extent=-usd_angle,
            fill=self.COLORS["orange"], outline=self.COLORS["orange"],
        )
        canvas.create_arc(
            cx - r, cy - r, cx + r, cy + r,
            start=90 - usd_angle, extent=-(360 - usd_angle),
            fill=self.COLORS["teal"], outline=self.COLORS["teal"],
        )

        hole = int(r * 0.62)
        canvas.create_oval(cx - hole, cy - hole, cx + hole, cy + hole, fill="white", outline="white")

        canvas.create_text(cx, cy - 10, text=f"{usd_count + kes_count}", fill=self.COLORS["text"], font=("Segoe UI", 16, "bold"))
        canvas.create_text(cx, cy + 14, text="invoices", fill=self.COLORS["muted"], font=("Segoe UI", 10))

        lx = pad + 10
        ly = h - 40
        canvas.create_rectangle(lx, ly, lx + 14, ly + 14, fill=self.COLORS["orange"], outline=self.COLORS["orange"])
        canvas.create_text(lx + 60, ly + 7, text=f"USD: {usd_count}", fill=self.COLORS["text"], font=("Segoe UI", 10), anchor="w")

        lx2 = lx + 140
        canvas.create_rectangle(lx2, ly, lx2 + 14, ly + 14, fill=self.COLORS["teal"], outline=self.COLORS["teal"])
        canvas.create_text(lx2 + 60, ly + 7, text=f"KES: {kes_count}", fill=self.COLORS["text"], font=("Segoe UI", 10), anchor="w")

    def _draw_bars(self, canvas: tk.Canvas, rows, value_fmt, label_max=20, bar_color="#00A0C0"):
        canvas.delete("all")
        w = max(canvas.winfo_width(), 10)
        h = max(canvas.winfo_height(), 10)

        pad = 12
        top = 10
        left = pad
        right = w - pad
        bottom = h - pad

        if not rows:
            canvas.create_text(w // 2, h // 2, text="No data yet", fill=self.COLORS["muted"], font=("Segoe UI", 11))
            return

        max_val = max(int(v) for _, v in rows) or 1
        n = len(rows)
        row_h = max(int((bottom - top) / max(n, 1)), 28)

        canvas.create_rectangle(left, top, right, bottom, fill="white", outline=self.COLORS["border"])

        for i, (label, val) in enumerate(rows):
            y0 = top + i * row_h + 8
            y1 = y0 + row_h - 14

            lab = (label or "").strip()
            if len(lab) > label_max:
                lab = lab[: label_max - 1] + "…"

            canvas.create_text(left + 8, (y0 + y1) / 2, text=lab, fill=self.COLORS["text"], font=("Segoe UI", 10), anchor="w")

            bar_x0 = left + 220
            bar_x1 = right - 90
            if bar_x1 <= bar_x0:
                bar_x0 = left + 140
                bar_x1 = right - 70

            frac = float(int(val)) / float(max_val)
            bw = int((bar_x1 - bar_x0) * frac)

            canvas.create_rectangle(bar_x0, y0, bar_x1, y1, fill="#F8FAFC", outline="#F1F5F9")
            canvas.create_rectangle(bar_x0, y0, bar_x0 + bw, y1, fill=bar_color, outline=bar_color)

            canvas.create_text(right - 10, (y0 + y1) / 2, text=value_fmt(int(val)), fill=self.COLORS["muted"], font=("Segoe UI", 10), anchor="e")

    # ---------------- Status helpers
    def _status_icon(self, status: str) -> str:
        s = (status or "").lower()
        if "pending" in s:
            return "⏳"
        if "sent" in s or "waiting" in s:
            return "⏳"
        if "done" in s:
            return "✅"
        if "failed" in s:
            return "❌"
        if "reject" in s:
            return "🚫"
        return "•"

    def _status_color(self, status: str) -> str:
        s = (status or "").lower()
        if "pending" in s:
            return self.COLORS["warn"]
        if "sent" in s or "waiting" in s:
            return self.COLORS["teal"]
        if "done" in s:
            return self.COLORS["success"]
        if "failed" in s:
            return self.COLORS["danger"]
        if "rejected" in s:
            return self.COLORS["muted"]
        return self.COLORS["text"]

    def _timeline_stage(self, status: str) -> int:
        s = (status or "").lower()
        if "done" in s:
            return 3
        if "sent" in s or "waiting" in s:
            return 2
        if "pending" in s:
            return 1
        if "failed" in s:
            return 2 if "sent" in s else 1
        if "rejected" in s:
            return 1
        return 0

    def _render_timeline(self, status: str):
        self.timeline.delete("all")
        w = self.timeline.winfo_width()
        if w <= 10:
            self.root.after(100, lambda: self._render_timeline(status))
            return

        stage = self._timeline_stage(status)
        steps = ["Detected", "Pending", "Sent", "Done"]
        x0, x1 = 20, w - 20
        y = 20
        gap = (x1 - x0) / (len(steps) - 1)

        for i in range(len(steps) - 1):
            sx = x0 + i * gap
            ex = x0 + (i + 1) * gap
            active = (i < stage)
            self.timeline.create_line(
                sx, y, ex, y,
                fill=(self.COLORS["teal"] if active else self.COLORS["border"]),
                width=4,
            )

        for i, label in enumerate(steps):
            cx = x0 + i * gap
            reached = (i <= stage)
            fill = self.COLORS["teal"] if reached else self.COLORS["card"]
            outline = self.COLORS["teal"] if reached else self.COLORS["border"]
            self.timeline.create_oval(cx - 8, y - 8, cx + 8, y + 8, fill=fill, outline=outline, width=2)
            self.timeline.create_text(cx, y + 16, text=label, fill=self.COLORS["muted"], font=("Segoe UI", 9))

    # ---------------- KPI helpers
    def _kpi_counts(self):
        counts = {"pending": 0, "sent": 0, "done": 0, "failed": 0}
        for j in self._all_jobs.values():
            s = (j.get("status") or "").lower()
            if "rejected" in s:
                continue
            if "pending" in s:
                counts["pending"] += 1
            elif "sent" in s or "waiting" in s:
                counts["sent"] += 1
            elif "done" in s:
                counts["done"] += 1
            elif "failed" in s:
                counts["failed"] += 1
        return counts

    def _update_kpis(self):
        c = self._kpi_counts()
        self.kpi_pending_var.set(str(c["pending"]))
        self.kpi_sent_var.set(str(c["sent"]))
        self.kpi_done_var.set(str(c["done"]))
        self.kpi_failed_var.set(str(c["failed"]))

    # ---------------- Admin
    def _on_admin_toggle(self):
        if self.is_admin.get():
            pwd = simpledialog.askstring("Admin", "Enter admin password:", show="*")
            if (pwd or "").strip() != self.admin_password:
                tkmessagebox.showerror("Admin", "Wrong password.")
                self.is_admin.set(False)
                if self.btn_reprocess is not None:
                    self.btn_reprocess.configure(state="disabled")
                return
            if self.btn_reprocess is not None:
                self.btn_reprocess.configure(state="normal")
            self._log("[ADMIN] enabled")
        else:
            if self.btn_reprocess is not None:
                self.btn_reprocess.configure(state="disabled")
            self._log("[ADMIN] disabled")

    # ---------------- Queue pump
    def _poll_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg.get("kind")
                if kind == "log":
                    self._log(msg["text"])
                elif kind == "job":
                    self._upsert_job(msg["payload"])
        except queue.Empty:
            pass
        self.root.after(200, self._poll_queue)

    # ---------------- Job store + table
    def _upsert_job(self, payload: dict):
        key = payload["key"]
        existing = self._all_jobs.get(key, {})
        self._all_jobs[key] = {**existing, **payload}
        self._refresh_tables()

        if self.selected_key == key:
            self._render_selected()

        try:
            if self.report_win is not None and self.report_win.winfo_exists():
                self._refresh_reports()
        except Exception:
            pass

    def _row_tag_for_status(self, status: str) -> str:
        s = (status or "").lower()
        if "rejected" in s:
            return "rejected"
        if "failed" in s:
            return "failed"
        if "done" in s:
            return "done"
        if "sent" in s or "waiting" in s:
            return "sent"
        if "pending" in s:
            return "pending"
        return ""

    def _refresh_tables(self):
        query = (self.search_var.get() or "").strip().lower()

        for item in self.tree_active.get_children():
            self.tree_active.delete(item)
        for item in self.tree_rejected.get_children():
            self.tree_rejected.delete(item)

        self._row_map_active.clear()
        self._row_map_rejected.clear()

        jobs = list(self._all_jobs.values())
        jobs.sort(key=lambda j: j.get("time", ""), reverse=True)

        for j in jobs:
            hay = " ".join([j.get("filename", ""), j.get("status", ""), j.get("inv_id", ""), j.get("type", "")]).lower()
            if query and query not in hay:
                continue

            row = (j.get("time", ""), j.get("filename", ""), j.get("status", ""), j.get("inv_id", ""), j.get("type", ""))
            status = (j.get("status") or "")
            tag = self._row_tag_for_status(status)

            if status == "Rejected":
                tree_id = self.tree_rejected.insert("", END, values=row, tags=(tag,))
                self._row_map_rejected[tree_id] = j["key"]
            else:
                tree_id = self.tree_active.insert("", END, values=row, tags=(tag,))
                self._row_map_active[tree_id] = j["key"]

        self._update_kpis()

    def on_select(self, _evt=None, which: str = "active"):
        tree = self.tree_active if which == "active" else self.tree_rejected
        row_map = self._row_map_active if which == "active" else self._row_map_rejected

        sel = tree.selection()
        if not sel:
            return
        tree_id = sel[0]
        key = row_map.get(tree_id)
        if not key:
            return

        self.selected_key = key
        self.fx_rate_var.set("")
        self.fx_rate_hint_var.set("")
        self._render_selected()

    def _render_selected(self):
        if not self.selected_key:
            return
        job = self._all_jobs.get(self.selected_key, {})
        status = job.get("status", "")

        icon = self._status_icon(status)
        color = self._status_color(status)

        base_details = job.get("details_text") or self._build_details(job, status=status)
        self.details_var.set(f"{icon}  {base_details}")
        self.details_label.configure(fg=color)

        self._render_timeline(status)

        self.txt_preview.delete("1.0", END)
        self.txt_preview.insert(END, job.get("txt_content", "") or "")

        if status == "Pending Approval":
            self.btn_reject.configure(state="normal")
            self.btn_approve.configure(state="normal")
        else:
            self.btn_approve.configure(state="disabled")
            self.btn_reject.configure(state="disabled")

        self._update_approve_gate_for_selected()
        self._refresh_preview()

    # ---------------- Preview
    def _refresh_preview(self):
        if not PREVIEW_OK:
            self.pdf_label.configure(text="Install preview deps: pip install pymupdf pillow", image="")
            self._preview_img_ref = None
            return
        if not self.selected_key:
            return
        j = self._all_jobs.get(self.selected_key)
        if not j:
            return

        mode = self.preview_mode.get()
        path = j.get("final_pdf") if mode == "final" else j.get("original_pdf")
        if not path or not os.path.exists(path):
            self.pdf_label.configure(text=f"Missing file for {mode} preview:\n{path}", image="")
            self._preview_img_ref = None
            return

        doc = None
        try:
            doc = fitz.open(path)
            page = doc.load_page(0)
            pix = page.get_pixmap(matrix=fitz.Matrix(1.4, 1.4), alpha=False)

            try:
                doc.close()
            except Exception:
                pass
            doc = None

            img = Image.open(io.BytesIO(pix.tobytes("png")))
            tk_img = ImageTk.PhotoImage(img)
            self._preview_img_ref = tk_img
            self.pdf_label.configure(image=tk_img, text="")
        except Exception as e:
            self.pdf_label.configure(text=f"Preview error:\n{e}", image="")
            self._preview_img_ref = None
        finally:
            try:
                if doc is not None:
                    doc.close()
            except Exception:
                pass

    # ---------------- Actions
    def approve_selected(self):
        if not self.selected_key:
            return
        j = self._all_jobs.get(self.selected_key)
        if not j or j.get("status") != "Pending Approval":
            return

        needs = j.get("needs") or {}
        cur = (j.get("currency") or "").upper()

        needs_rate = (cur in ("USD", "EUR")) and self._job_needs_rate(j) and (not j.get("rate"))
        if needs_rate:
            fx_rate = self._parse_fx_rate_3dp(self.fx_rate_var.get())
            if fx_rate is None:
                tkmessagebox.showerror(
                    "Rate Required",
                    f"{cur} invoice requires FX rate before approval.\n\nEnter a valid {cur} rate (KES per 1 {cur}) up to 3dp."
                )
                self._update_approve_gate_for_selected()
                return

            try:
                self._apply_usd_rate_to_job(j, fx_rate)
            except Exception as ex:
                tkmessagebox.showerror(f"{cur} Rate Error", str(ex))
                return

            self.q.put({"kind": "job", "payload": {
                "key": j["key"],
                "txt_content": j.get("txt_content", ""),
                "total": j.get("total"),
                "total_cents": j.get("total_cents"),
                "total_amount": j.get("total_amount"),
                "details_text": self._build_details(j, status="Pending Approval") + f"\n{cur} Rate: {fx_rate:,.3f}",
                "rate": j.get("rate"),
            }})

            self._update_approve_gate_for_selected()

        doc_type = j.get("doc_type") or j.get("type")
        if doc_type == "credit_note":
            if not j.get("cuin"):
                cuin = self._prompt_cuin_19digit()
                if not cuin:
                    self._log("[CUIN] user cancelled CUIN entry; approve aborted.")
                    return
                j["cuin"] = cuin
                j["needs_cuin"] = False
                self._refresh_txt_preview_from_job(j)

                self.q.put({"kind": "job", "payload": {
                    "key": j["key"],
                    "txt_content": j.get("txt_content", ""),
                    "details_text": self._build_details(j, status="Pending Approval") + f"\nCUIN: {cuin}",
                }})

        def worker():
            try:
                self.q.put({"kind": "log", "text": f"[APPROVE] Sending TXT for {j.get('filename')}..."})

                self.dedupe.add_audit(
                    "approve_send",
                    sha256=j.get("key"),
                    filename=j.get("filename"),
                    status_from="Pending Approval",
                    status_to="Sent",
                    note="User approved sending TXT",
                )

                cuin_to_pass = j.get("cuin")
                job = self.mover.send_txt(j, cuin=cuin_to_pass)

                try:
                    self.stats.update_status(job["key"], "Sent")
                except Exception:
                    pass

                self.q.put({"kind": "job", "payload": {
                    "key": job["key"],
                    "status": "Sent (waiting DB / overlay)",
                    "txt_content": job.get("txt_content", ""),
                    "details_text": self._build_details(job, status="Sent (waiting DB / overlay)"),
                }})

                job = self.mover.finish_overlay(job, move_original=True, output_suffix=job.get("reprocess_suffix"))

                self.dedupe.add_audit(
                    "overlay_done",
                    sha256=job.get("key"),
                    filename=job.get("filename"),
                    status_from="Sent",
                    status_to="Done",
                    note="Overlay completed",
                )

                try:
                    self.stats.update_status(job["key"], "Done")
                except Exception:
                    pass

                self.q.put({"kind": "job", "payload": {
                    "key": job["key"],
                    "status": "Done",
                    "final_pdf": job.get("final_pdf"),
                    "overlay": job.get("overlay"),
                    "original_pdf_processed_path": job.get("original_pdf_processed_path"),
                    "details_text": self._build_details(job, status="Done"),
                }})
                self.q.put({"kind": "log", "text": f"[DONE] {job.get('inv_id')} -> {job.get('final_pdf')}"})

            except Exception as e:
                try:
                    self.stats.update_status(j["key"], "Failed")
                except Exception:
                    pass

                self.q.put({"kind": "job", "payload": {
                    "key": j["key"],
                    "status": "Failed",
                    "details_text": self._build_details(j, status=f"Failed: {e}"),
                }})
                self.q.put({"kind": "log", "text": f"[FAILED] {j.get('filename')}: {e}"})

        threading.Thread(target=worker, daemon=True).start()

    def reject_selected(self):
        if not self.selected_key:
            return
        j = self._all_jobs.get(self.selected_key)
        if not j or j.get("status") != "Pending Approval":
            return

        reject_dir = r"C:\NewAgeOcr\Rejected"
        os.makedirs(reject_dir, exist_ok=True)
        src = j.get("original_pdf")
        dst = None
        try:
            if src and os.path.exists(src):
                dst = os.path.join(reject_dir, os.path.basename(src))
                shutil.move(src, dst)
        except Exception:
            pass

        self.dedupe.add_audit(
            "reject",
            sha256=j.get("key"),
            filename=j.get("filename"),
            status_from="Pending Approval",
            status_to="Rejected",
            note=f"Moved to {dst}" if dst else "Rejected",
        )

        try:
            self.stats.update_status(j["key"], "Rejected")
        except Exception:
            pass

        self.q.put({"kind": "job", "payload": {
            "key": j["key"],
            "status": "Rejected",
            "details_text": self._build_details(j, status="Rejected") + (f"\nRejected path: {dst}" if dst else ""),
        }})
        self.q.put({"kind": "log", "text": f"[REJECTED] {j.get('filename')}"})

    # ---------------- Watcher
    def _start_watcher(self):
        watch_dir = self.mover.createDir()[1]
        os.makedirs(watch_dir, exist_ok=True)
        os.makedirs(DUPLICATE_DIR, exist_ok=True)

        self._log(f"Watching: {watch_dir}")
        app = self

        def _ask_yes_no(title: str, message: str) -> bool:
            result = {"ok": False}
            done = threading.Event()

            def _ui():
                try:
                    result["ok"] = tkmessagebox.askyesno(title, message)
                finally:
                    done.set()

            app.root.after(0, _ui)
            done.wait()
            return bool(result["ok"])

        class Handler(FileSystemEventHandler):
            def on_created(self, event): self._handle(event)
            def on_modified(self, event): self._handle(event)
            def on_moved(self, event): self._handle(event)

            def _handle(self, event):
                if event.is_directory:
                    return

                src = getattr(event, "dest_path", None) or event.src_path
                if not src.lower().endswith(".pdf"):
                    return

                norm = os.path.normcase(os.path.abspath(src))

                now = time.time()
                with app._watch_lock:
                    for p, ts in list(app._recent_paths.items()):
                        if now - ts > max(app._event_cooldown_s * 3, 30):
                            app._recent_paths.pop(p, None)

                    if norm in app._inflight_paths:
                        return

                    last = app._recent_paths.get(norm)
                    if last and (now - last) < app._event_cooldown_s:
                        return

                    app._inflight_paths.add(norm)
                    app._recent_paths[norm] = now

                try:
                    if not wait_for_file_ready(src, timeout_s=30):
                        return

                    filename = os.path.basename(src)
                    file_hash = sha256_file(src)

                    is_new = app.dedupe.try_register(file_hash, filename, os.path.getsize(src), src)
                    if not is_new:
                        dup_msg = app.dedupe.format_duplicate_message(file_hash, filename_fallback=filename)
                        ok = _ask_yes_no("Duplicate detected", dup_msg + "\n\nDo you want to reprocess this file anyway?")

                        if not ok:
                            moved_to = None
                            try:
                                dst = os.path.join(DUPLICATE_DIR, filename)
                                if os.path.exists(dst):
                                    base, ext = os.path.splitext(filename)
                                    ts = time.strftime("%Y%m%d_%H%M%S")
                                    dst = os.path.join(DUPLICATE_DIR, f"{base}_{ts}{ext}")
                                shutil.move(src, dst)
                                moved_to = dst
                            except Exception as e:
                                app.q.put({"kind": "log", "text": f"[DUPLICATE] {filename} NO selected, but failed to move: {e}"})

                            app.q.put({"kind": "log", "text": dup_msg})
                            try:
                                app.dedupe.add_audit(
                                    action="duplicate_skipped",
                                    sha256=file_hash,
                                    filename=filename,
                                    status_from=None,
                                    status_to="Skipped",
                                    note=f"User chose NO. Moved to {moved_to}" if moved_to else "User chose NO (move failed)",
                                )
                            except Exception:
                                pass
                            return

                        tag = time.strftime("_DUPREPROCESS_%Y%m%d_%H%M%S")
                        job_key = f"{file_hash}{tag}"

                        try:
                            app.dedupe.add_audit(
                                action="duplicate_reprocess",
                                sha256=file_hash,
                                filename=filename,
                                status_from=None,
                                status_to="Reprocess",
                                note=f"User chose YES. job_key={job_key} path={src}",
                            )
                        except Exception:
                            pass

                        app.q.put({"kind": "log", "text": f"[DUPLICATE OVERRIDE] Reprocessing {filename} as {job_key}"})
                    else:
                        job_key = file_hash
                        app.q.put({"kind": "log", "text": f"[NEW] {filename} OCR preparing..."})

                    prepared = app.mover.prepare_job(src)
                    payload = app._job_payload_from_prepare(job_key, prepared, filename=filename, status="Pending Approval")

                    try:
                        app.stats.upsert_job_from_prepared(job_key, payload, status="Pending Approval")
                    except Exception:
                        pass

                    app.q.put({"kind": "job", "payload": payload})

                    if app.auto_approve.get():
                        needs = payload.get("needs") or {}
                        cur = (payload.get("currency") or "").upper()

                        if cur in ("USD", "EUR") and needs.get("type") == "rate" and not payload.get("rate"):
                            app.q.put({"kind": "log", "text": f"[AUTO] {filename} is {cur} — rate required. Auto-approve skipped."})
                            return

                        if payload.get("doc_type") == "credit_note" and payload.get("needs_cuin"):
                            app.q.put({"kind": "log", "text": f"[AUTO] {filename} is credit note — CUIN required. Auto-approve skipped."})
                            return

                        def auto_worker():
                            try:
                                job = app.mover.send_txt(payload, cuin=payload.get("cuin"))

                                try:
                                    app.stats.update_status(job["key"], "Sent")
                                except Exception:
                                    pass

                                job = app.mover.finish_overlay(job, move_original=True, output_suffix=None)

                                try:
                                    app.stats.update_status(job["key"], "Done")
                                except Exception:
                                    pass

                                app.q.put({"kind": "job", "payload": {
                                    "key": job["key"],
                                    "status": "Done",
                                    "final_pdf": job.get("final_pdf"),
                                    "overlay": job.get("overlay"),
                                    "original_pdf_processed_path": job.get("original_pdf_processed_path"),
                                    "details_text": app._build_details(job, status="Done (Auto)"),
                                }})
                                app.q.put({"kind": "log", "text": f"[AUTO DONE] {job.get('inv_id')} -> {job.get('final_pdf')}"})

                            except Exception as e:
                                try:
                                    app.stats.update_status(payload["key"], "Failed")
                                except Exception:
                                    pass

                                app.q.put({"kind": "job", "payload": {
                                    "key": payload["key"],
                                    "status": "Failed",
                                    "details_text": app._build_details(payload, status=f"Failed (Auto): {e}"),
                                }})
                                app.q.put({"kind": "log", "text": f"[AUTO FAILED] {filename}: {e}"})

                        threading.Thread(target=auto_worker, daemon=True).start()

                except Exception as e:
                    try:
                        app.stats.update_status(file_hash if "file_hash" in locals() else norm, "Failed")
                    except Exception:
                        pass

                    app.q.put({"kind": "job", "payload": {
                        "key": file_hash if "file_hash" in locals() else norm,
                        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "filename": os.path.basename(src),
                        "status": "Failed",
                        "details_text": f"Failed during OCR prepare:\n{e}\n\nFile: {src}",
                    }})
                    app.q.put({"kind": "log", "text": f"[FAILED] prepare {os.path.basename(src)}: {e}"})

                finally:
                    with app._watch_lock:
                        app._inflight_paths.discard(norm)

        self.observer = Observer()
        self.observer.schedule(Handler(), watch_dir, recursive=False)

        def run_obs():
            self.observer.start()
            try:
                while True:
                    time.sleep(1)
            finally:
                self.observer.stop()
                self.observer.join()

        threading.Thread(target=run_obs, daemon=True).start()

    # ---------------- Details builder
    @staticmethod
    def _build_details(j: dict, status: str):
        overlay = j.get("overlay") or {}
        needs = j.get("needs") or {}

        total_cents = int(j.get("total_cents", j.get("total", 0)))
        total_amount = j.get("total_amount")
        if not total_amount:
            try:
                total_amount = f"{total_cents / 100:.2f}"
            except Exception:
                total_amount = "0.00"

        needs_rate = (
            needs.get("type") == "rate"
            or (needs.get("type") == "multi" and any(x.get("type") == "rate" for x in needs.get("items", [])))
        )

        return (
            f"Status: {status}\n"
            f"Type: {j.get('type') or j.get('doc_type')}\n"
            f"ID: {j.get('inv_id')}\n"
            f"PIN: {j.get('pin')}\n"
            f"Currency: {j.get('currency')}\n"
            f"FX Rate: {j.get('rate')}\n"
            f"Needs Rate: {needs_rate}\n"
            f"Total Amount: {total_amount}\n"
            f"Total Cents: {total_cents}\n"
            f"Needs CUIN: {j.get('needs_cuin')}\n"
            f"CUIN: {j.get('cuin')}\n\n"
            f"TXT File: {j.get('txt_filename')}\n"
            f"Original PDF: {j.get('original_pdf')}\n"
            f"Final PDF: {j.get('final_pdf')}\n\n"
            f"Overlay:\n"
            f"Date: {overlay.get('date')}\n"
            f"CUIN: {overlay.get('cuin')}\n"
            f"CUSN: {overlay.get('cusn')}\n"
            f"QR: {overlay.get('qrcode')}\n"
        )

    def _job_payload_from_prepare(self, key: str, prepared: dict, filename: str, status: str):
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")

        payload = {
            "key": key,
            "time": now_str,
            "filename": filename,
            "status": status,

            "inv_id": prepared.get("inv_id"),
            "type": prepared.get("doc_type"),
            "doc_type": prepared.get("doc_type"),
            "pin": prepared.get("pin"),

            "total": prepared.get("total"),
            "total_cents": prepared.get("total_cents", prepared.get("total")),
            "total_amount": prepared.get("total_amount"),

            "needs_cuin": prepared.get("needs_cuin"),
            "txt_filename": prepared.get("txt_filename"),
            "txt_content": prepared.get("txt_content") or "",
            "original_pdf": prepared.get("pdf_path"),
            "pdf_path": prepared.get("pdf_path"),
            "line_items": prepared.get("line_items"),

            "ocr_data": prepared.get("ocr_data"),

            "currency": prepared.get("currency") or "KES",
            "rate": prepared.get("rate"),
            "needs": prepared.get("needs"),
            "items": prepared.get("items", []),
            "items_raw": prepared.get("items_raw", []),

            "total_kes_cents": prepared.get("total_kes_cents"),
            "total_usd_cents": prepared.get("total_usd_cents"),
            "total_usd_kes_cents": prepared.get("total_usd_kes_cents"),

            "cuin": None,
        }

        payload["details_text"] = self._build_details(payload, status=status)
        return payload

    def _log(self, msg: str):
        self.log.insert(END, msg + "\n")
        self.log.see(END)


if __name__ == "__main__":
    ensure_activation()
    OCRGuiApp().root.mainloop()