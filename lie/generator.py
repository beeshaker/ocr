import json
import hmac
import base64
import hashlib
from pathlib import Path
from datetime import datetime, timedelta, timezone
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# MUST match the same secret used in main.py
OFFLINE_LICENSE_SECRET = b"CHANGE_THIS_TO_A_LONG_RANDOM_PRIVATE_SECRET_2026"


def canonical_payload(data: dict) -> bytes:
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


def sign_payload(data: dict) -> str:
    sig = hmac.new(
        OFFLINE_LICENSE_SECRET,
        canonical_payload(data),
        hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(sig).decode("ascii")


def build_offline_license(license_key: str, hostname: str, customer: str, valid_days: int) -> dict:
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=valid_days)

    doc = {
        "license_key": license_key.strip(),
        "hostname": hostname.strip(),
        "customer": customer.strip(),
        "issued_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "expires_at": expires.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    doc["signature"] = sign_payload(doc)
    return doc


class LicenseGeneratorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Offline Licence Generator")
        self.root.geometry("760x620")
        self.root.configure(bg="#f6f8fa")

        self.license_key_var = tk.StringVar()
        self.hostname_var = tk.StringVar()
        self.customer_var = tk.StringVar()
        self.valid_days_var = tk.StringVar(value="14")
        self.output_path_var = tk.StringVar(value=str(Path.cwd() / "offline_license.json"))

        self._build_ui()

    def _build_ui(self):
        outer = tk.Frame(self.root, bg="#f6f8fa")
        outer.pack(fill="both", expand=True, padx=20, pady=20)

        title = tk.Label(
            outer,
            text="Offline Licence Generator",
            font=("Segoe UI", 16, "bold"),
            bg="#f6f8fa",
            fg="#111111"
        )
        title.pack(anchor="w", pady=(0, 6))

        subtitle = tk.Label(
            outer,
            text="Create a signed offline licence file for one specific client machine.",
            font=("Segoe UI", 10),
            bg="#f6f8fa",
            fg="#555555"
        )
        subtitle.pack(anchor="w", pady=(0, 18))

        form = tk.Frame(outer, bg="white", highlightbackground="#e5e7eb", highlightthickness=1)
        form.pack(fill="x", pady=(0, 15))

        self._add_field(form, "Licence Key", self.license_key_var, 0)
        self._add_field(form, "Hostname / Computer Name", self.hostname_var, 1)
        self._add_field(form, "Customer Name", self.customer_var, 2)
        self._add_field(form, "Valid Days", self.valid_days_var, 3)

        # Output path row
        lbl = tk.Label(form, text="Output File", font=("Segoe UI", 10, "bold"), bg="white", fg="#111111")
        lbl.grid(row=4, column=0, sticky="w", padx=14, pady=10)

        output_frame = tk.Frame(form, bg="white")
        output_frame.grid(row=4, column=1, sticky="ew", padx=14, pady=10)

        entry = ttk.Entry(output_frame, textvariable=self.output_path_var)
        entry.pack(side="left", fill="x", expand=True)

        ttk.Button(output_frame, text="Browse", command=self.browse_output).pack(side="left", padx=(8, 0))

        form.grid_columnconfigure(1, weight=1)

        btn_row = tk.Frame(outer, bg="#f6f8fa")
        btn_row.pack(fill="x", pady=(0, 15))

        ttk.Button(btn_row, text="Generate Licence", command=self.generate_licence).pack(side="left")
        ttk.Button(btn_row, text="Clear", command=self.clear_form).pack(side="left", padx=(10, 0))

        instructions = tk.Frame(outer, bg="white", highlightbackground="#e5e7eb", highlightthickness=1)
        instructions.pack(fill="x", pady=(0, 15))

        tk.Label(
            instructions,
            text="Technician Steps",
            font=("Segoe UI", 11, "bold"),
            bg="white",
            fg="#111111"
        ).pack(anchor="w", padx=12, pady=(10, 4))

        steps_text = (
            "1. Enter the client's licence key.\n"
            "2. Enter the exact PC hostname.\n"
            "3. Enter the customer name.\n"
            "4. Set how many days the offline licence should be valid.\n"
            "5. Click Generate Licence.\n"
            "6. Copy the generated file to:\n"
            "   C:\\NewAgeOcr\\offline_license.json\n"
            "7. Run the main OCR application on that client PC."
        )

        tk.Label(
            instructions,
            text=steps_text,
            justify="left",
            anchor="w",
            font=("Consolas", 10),
            bg="white",
            fg="#333333"
        ).pack(fill="x", padx=12, pady=(0, 12))

        preview_card = tk.Frame(outer, bg="white", highlightbackground="#e5e7eb", highlightthickness=1)
        preview_card.pack(fill="both", expand=True)

        tk.Label(
            preview_card,
            text="Generated JSON Preview",
            font=("Segoe UI", 11, "bold"),
            bg="white",
            fg="#111111"
        ).pack(anchor="w", padx=12, pady=(10, 4))

        self.preview = tk.Text(
            preview_card,
            height=16,
            wrap="word",
            font=("Consolas", 10),
            bg="#fcfcfd",
            fg="#111111"
        )
        self.preview.pack(fill="both", expand=True, padx=12, pady=(0, 12))

    def _add_field(self, parent, label_text, variable, row):
        lbl = tk.Label(parent, text=label_text, font=("Segoe UI", 10, "bold"), bg="white", fg="#111111")
        lbl.grid(row=row, column=0, sticky="w", padx=14, pady=10)

        entry = ttk.Entry(parent, textvariable=variable)
        entry.grid(row=row, column=1, sticky="ew", padx=14, pady=10)

    def browse_output(self):
        path = filedialog.asksaveasfilename(
            title="Save offline licence as",
            defaultextension=".json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if path:
            self.output_path_var.set(path)

    def clear_form(self):
        self.license_key_var.set("")
        self.hostname_var.set("")
        self.customer_var.set("")
        self.valid_days_var.set("14")
        self.preview.delete("1.0", tk.END)

    def generate_licence(self):
        license_key = self.license_key_var.get().strip()
        hostname = self.hostname_var.get().strip()
        customer = self.customer_var.get().strip()
        valid_days_raw = self.valid_days_var.get().strip()
        output_path = self.output_path_var.get().strip()

        if not license_key:
            messagebox.showerror("Missing Field", "Please enter the licence key.")
            return

        if not hostname:
            messagebox.showerror("Missing Field", "Please enter the hostname / computer name.")
            return

        if not customer:
            messagebox.showerror("Missing Field", "Please enter the customer name.")
            return

        try:
            valid_days = int(valid_days_raw)
            if valid_days <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Invalid Days", "Valid Days must be a whole number greater than 0.")
            return

        if not output_path:
            messagebox.showerror("Missing Output", "Please choose an output file path.")
            return

        try:
            doc = build_offline_license(
                license_key=license_key,
                hostname=hostname,
                customer=customer,
                valid_days=valid_days
            )

            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)

            with open(out, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, ensure_ascii=False)

            self.preview.delete("1.0", tk.END)
            self.preview.insert("1.0", json.dumps(doc, indent=2, ensure_ascii=False))

            messagebox.showinfo(
                "Success",
                f"Offline licence created successfully.\n\nSaved to:\n{out}"
            )

        except Exception as e:
            messagebox.showerror("Generation Error", str(e))


if __name__ == "__main__":
    root = tk.Tk()
    app = LicenseGeneratorApp(root)
    root.mainloop()