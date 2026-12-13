"""Desktop GUI and System Tray application for OxaPlay Mount."""

from __future__ import annotations

import os
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
from typing import Callable

import customtkinter as ctk
import pystray

from oxaplay_mount import APP_NAME, APP_VERSION
from oxaplay_mount.chrome_extension_bridge import (
    ensure_extension_folder,
    run_open_chrome_extension_login,
)
from oxaplay_mount.config import ConfigManager, DriveProfile
from oxaplay_mount.default_browser import (
    BrowserInfo,
    detect_default_browser,
    find_installed_browsers,
    run_default_browser_login,
)
from oxaplay_mount.dependencies import (
    DependencyStatus,
    check_dependencies,
    install_rclone,
    install_winfsp,
)
from oxaplay_mount.icon_assets import create_app_icon_image, ensure_ico_file
from oxaplay_mount.mount_manager import (
    MountManager,
    get_free_drive_letters,
    set_windows_startup,
)
from oxaplay_mount.terabox_client import (
    TERABOX_MIRRORS,
    TeraBoxClient,
    probe_terabox_mirrors,
)
from oxaplay_mount.terabox_login import (
    launch_terabox_login_subprocess,
    run_official_oauth_browser_flow,
)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


def _format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


class GoogleDriveModal(ctk.CTkToplevel):
    """Modal dialog to sign into Google Drive via official OAuth."""

    def __init__(
        self,
        parent: "OxaPlayMountApp",
        profile: DriveProfile | None = None,
    ) -> None:
        super().__init__(parent)
        self.app = parent
        self.profile = profile or DriveProfile(
            name="Google Drive",
            provider="gdrive",
            drive_letter=get_free_drive_letters()[0],
            auto_mount=True,
        )
        self.title("Connect Google Drive — OxaPlay Mount")
        self.geometry("480x430")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text="Google Drive (Official OAuth 2.0)",
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            container,
            text="Your browser will open for official Google Sign-In.",
            text_color="#94A3B8",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", pady=(2, 14))

        ctk.CTkLabel(container, text="Drive Label").pack(anchor="w")
        self.name_entry = ctk.CTkEntry(container, placeholder_text="Google Drive")
        self.name_entry.insert(0, self.profile.name)
        self.name_entry.pack(fill="x", pady=(4, 10))

        ctk.CTkLabel(container, text="Drive Letter").pack(anchor="w")
        letters = sorted(set(get_free_drive_letters() + [self.profile.drive_letter]))
        self.letter_var = ctk.StringVar(value=self.profile.drive_letter)
        self.letter_menu = ctk.CTkOptionMenu(container, values=letters, variable=self.letter_var)
        self.letter_menu.pack(fill="x", pady=(4, 10))

        ctk.CTkLabel(
            container,
            text="Optional Custom Google OAuth Client ID (leave blank for default)",
            font=ctk.CTkFont(size=12),
            text_color="#94A3B8",
        ).pack(anchor="w", pady=(4, 0))
        self.client_id_entry = ctk.CTkEntry(container, placeholder_text="Optional Client ID")
        if self.profile.gdrive_client_id:
            self.client_id_entry.insert(0, self.profile.gdrive_client_id)
        self.client_id_entry.pack(fill="x", pady=(4, 8))

        self.client_secret_entry = ctk.CTkEntry(
            container,
            placeholder_text="Optional Client Secret",
            show="*",
        )
        if self.profile.gdrive_client_secret:
            self.client_secret_entry.insert(0, self.profile.gdrive_client_secret)
        self.client_secret_entry.pack(fill="x", pady=(0, 12))

        self.status_label = ctk.CTkLabel(container, text="", text_color="#60A5FA")
        self.status_label.pack(anchor="w", pady=(0, 10))

        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        ctk.CTkButton(
            btn_row,
            text="Cancel",
            fg_color="#334155",
            hover_color="#475569",
            width=100,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))

        self.connect_btn = ctk.CTkButton(
            btn_row,
            text="Sign in with Google",
            command=self._start_oauth,
        )
        self.connect_btn.pack(side="right")

    def _start_oauth(self) -> None:
        self.profile.name = self.name_entry.get().strip() or "Google Drive"
        self.profile.drive_letter = self.letter_var.get().strip().upper()
        self.profile.gdrive_client_id = self.client_id_entry.get().strip()
        self.profile.gdrive_client_secret = self.client_secret_entry.get().strip()
        self.connect_btn.configure(state="disabled", text="Waiting for Browser...")
        self.status_label.configure(text="Complete Google login in your browser...", text_color="#60A5FA")

        def worker() -> None:
            try:
                self.app.mount_manager.authorize_google_drive(self.profile)
                self.app.after(0, self._on_success)
            except Exception as exc:
                self.app.after(0, lambda err=str(exc): self._on_error(err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_success(self) -> None:
        self.app.refresh_drives()
        self.destroy()

    def _on_error(self, err: str) -> None:
        self.connect_btn.configure(state="normal", text="Sign in with Google")
        self.status_label.configure(text=err, text_color="#F87171")


class TeraBoxModal(ctk.CTkToplevel):
    """Modal dialog for TeraBox Browser Sign-In, Official OAuth, or Manual Cookie."""

    def __init__(
        self,
        parent: "OxaPlayMountApp",
        profile: DriveProfile | None = None,
    ) -> None:
        super().__init__(parent)
        self.app = parent
        default_letter = "T" if "T" in get_free_drive_letters() else get_free_drive_letters()[0]
        self.profile = profile or DriveProfile(
            name="TeraBox",
            provider="terabox",
            drive_letter=default_letter,
            auto_mount=True,
        )
        self.title("Connect TeraBox — OxaPlay Mount")
        self.geometry("560x630")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._default_browser = detect_default_browser()
        self._installed_browsers = find_installed_browsers()
        self._browser_map: dict[str, BrowserInfo | None] = {}

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text="Connect TeraBox Drive",
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            container,
            text="Sign in with your Default Browser, Official OAuth, or session cookie.",
            text_color="#94A3B8",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", pady=(2, 12))

        top_row = ctk.CTkFrame(container, fg_color="transparent")
        top_row.pack(fill="x", pady=(0, 8))
        top_row.grid_columnconfigure(0, weight=2)
        top_row.grid_columnconfigure(1, weight=1)

        name_col = ctk.CTkFrame(top_row, fg_color="transparent")
        name_col.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkLabel(name_col, text="Drive Label").pack(anchor="w")
        self.name_entry = ctk.CTkEntry(name_col)
        self.name_entry.insert(0, self.profile.name)
        self.name_entry.pack(fill="x", pady=(4, 0))

        letter_col = ctk.CTkFrame(top_row, fg_color="transparent")
        letter_col.grid(row=0, column=1, sticky="ew")
        ctk.CTkLabel(letter_col, text="Drive Letter").pack(anchor="w")
        letters = sorted(set(get_free_drive_letters() + [self.profile.drive_letter]))
        self.letter_var = ctk.StringVar(value=self.profile.drive_letter)
        ctk.CTkOptionMenu(letter_col, values=letters, variable=self.letter_var).pack(fill="x", pady=(4, 0))

        domain_hdr = ctk.CTkFrame(container, fg_color="transparent")
        domain_hdr.pack(fill="x", pady=(4, 0))
        ctk.CTkLabel(domain_hdr, text="TeraBox Domain (use 1024tera.com if terabox.com times out)").pack(side="left")
        self.mirror_hint = ctk.CTkLabel(domain_hdr, text="Checking mirrors...", text_color="#60A5FA", font=ctk.CTkFont(size=11))
        self.mirror_hint.pack(side="right")

        domain_row = ctk.CTkFrame(container, fg_color="transparent")
        domain_row.pack(fill="x", pady=(4, 10))
        self.domain_var = ctk.StringVar(value=self.profile.terabox_domain or TERABOX_MIRRORS[0])
        ctk.CTkOptionMenu(
            domain_row,
            values=list(TERABOX_MIRRORS),
            variable=self.domain_var,
        ).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            domain_row,
            text="Test Mirrors",
            width=105,
            fg_color="#334155",
            hover_color="#475569",
            command=self._check_mirrors_async,
        ).pack(side="right")

        self.tabs = ctk.CTkTabview(container, height=285)
        self.tabs.pack(fill="both", expand=True, pady=(0, 10))
        tab_browser = self.tabs.add("Browser Login")
        tab_oauth = self.tabs.add("Official OAuth")
        tab_cookie = self.tabs.add("Manual Cookie")

        # Tab 1: Open Chrome Auto-Detect (Extension) + Separate Window Fallback
        ext_choice = "Open Chrome Tab (Auto-Detect via Extension)"
        browser_choices: list[str] = [ext_choice]
        self._browser_map[ext_choice] = None
        if self._default_browser:
            lbl = f"{self._default_browser.name} (New Isolated Window)"
            browser_choices.append(lbl)
            self._browser_map[lbl] = self._default_browser
        for br in self._installed_browsers:
            lbl = f"{br.name} (New Isolated Window)"
            if lbl not in browser_choices:
                browser_choices.append(lbl)
                self._browser_map[lbl] = br
        browser_choices.append("Built-in Edge WebView2")
        self._browser_map["Built-in Edge WebView2"] = None

        self._login_cancel = threading.Event()

        ctk.CTkLabel(
            tab_browser,
            text=(
                "Uses a single tab in your ALREADY-OPEN Chrome to auto-detect your\n"
                "existing TeraBox login (requires 1-time OxaPlay Chrome Connector).\n"
                "Or pick '(New Isolated Window)' if you don't want the extension."
            ),
            justify="left",
            text_color="#CBD5E1",
        ).pack(anchor="w", padx=8, pady=(6, 6))

        ctk.CTkLabel(tab_browser, text="Sign-In Method", font=ctk.CTkFont(size=12), text_color="#94A3B8").pack(
            anchor="w", padx=8
        )
        self.browser_choice_var = ctk.StringVar(value=ext_choice)
        ctk.CTkOptionMenu(tab_browser, values=browser_choices, variable=self.browser_choice_var).pack(
            fill="x", padx=8, pady=(4, 8)
        )

        self.browser_login_btn = ctk.CTkButton(
            tab_browser,
            text="Auto-Detect from Open Chrome / Sign In",
            height=38,
            command=self._start_browser_login,
        )
        self.browser_login_btn.pack(fill="x", padx=8, pady=(2, 6))

        ctk.CTkButton(
            tab_browser,
            text="1-Time Setup: Open Chrome Extension Folder & Copy Path",
            height=30,
            fg_color="#334155",
            hover_color="#475569",
            command=self._open_extension_setup,
        ).pack(fill="x", padx=8, pady=(0, 4))

        self._check_mirrors_async()

        # Tab 2: Official OAuth
        ctk.CTkLabel(
            tab_oauth,
            text="For TeraBox Open Platform credentials (business@terabox.com)",
            text_color="#94A3B8",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=6, pady=(4, 6))
        self.tb_client_id = ctk.CTkEntry(tab_oauth, placeholder_text="Client ID")
        self.tb_client_id.insert(0, self.profile.terabox_client_id)
        self.tb_client_id.pack(fill="x", padx=6, pady=4)
        self.tb_client_secret = ctk.CTkEntry(tab_oauth, placeholder_text="Client Secret", show="*")
        self.tb_client_secret.insert(0, self.profile.terabox_client_secret)
        self.tb_client_secret.pack(fill="x", padx=6, pady=4)
        self.tb_private_secret = ctk.CTkEntry(tab_oauth, placeholder_text="Private Secret (optional)", show="*")
        self.tb_private_secret.insert(0, self.profile.terabox_private_secret)
        self.tb_private_secret.pack(fill="x", padx=6, pady=4)
        self.oauth_btn = ctk.CTkButton(
            tab_oauth,
            text="Authorize via TeraBox OAuth",
            command=self._start_official_oauth,
        )
        self.oauth_btn.pack(fill="x", padx=6, pady=(8, 4))

        # Tab 3: Manual Cookie
        ctk.CTkLabel(
            tab_cookie,
            text=(
                "1. Open TeraBox in your browser and press F12 (DevTools)\n"
                "2. Go to Application -> Cookies -> select the TeraBox domain\n"
                "3. Copy the value of 'ndus' and paste it below:"
            ),
            text_color="#CBD5E1",
            font=ctk.CTkFont(size=11),
            justify="left",
        ).pack(anchor="w", padx=6, pady=(4, 6))
        self.cookie_entry = ctk.CTkEntry(tab_cookie, placeholder_text="Paste ndus value or full Cookie header")
        if self.profile.terabox_cookie:
            self.cookie_entry.insert(0, self.profile.terabox_cookie)
        self.cookie_entry.pack(fill="x", padx=6, pady=(0, 8))

        cookie_btns = ctk.CTkFrame(tab_cookie, fg_color="transparent")
        cookie_btns.pack(fill="x", padx=6)
        ctk.CTkButton(
            cookie_btns,
            text="Open TeraBox Tab",
            width=145,
            fg_color="#334155",
            hover_color="#475569",
            command=self._open_in_existing_browser,
        ).pack(side="left", padx=(0, 8))
        self.verify_cookie_btn = ctk.CTkButton(
            cookie_btns,
            text="Verify & Save Cookie",
            command=self._verify_manual_cookie,
        )
        self.verify_cookie_btn.pack(side="left", fill="x", expand=True)

        self.auto_mount_now_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            container,
            text=f"Mount drive ({self.profile.drive_letter}:) immediately after sign-in",
            variable=self.auto_mount_now_var,
        ).pack(anchor="w", pady=(0, 6))

        self.status_label = ctk.CTkLabel(
            container,
            text=f"Status: {self.profile.terabox_user_label}" if self.profile.is_authenticated() else "Not signed in yet.",
            text_color="#34D399" if self.profile.is_authenticated() else "#94A3B8",
            wraplength=490,
            justify="left",
        )
        self.status_label.pack(anchor="w", pady=(0, 8))

        bottom_row = ctk.CTkFrame(container, fg_color="transparent")
        bottom_row.pack(fill="x")
        ctk.CTkButton(
            bottom_row,
            text="Close",
            fg_color="#334155",
            hover_color="#475569",
            width=100,
            command=self.destroy,
        ).pack(side="right")

    def _apply_common_fields(self) -> None:
        self.profile.name = self.name_entry.get().strip() or "TeraBox"
        self.profile.drive_letter = self.letter_var.get().strip().upper()
        self.profile.terabox_domain = self.domain_var.get().strip()

    def _check_mirrors_async(self) -> None:
        self.mirror_hint.configure(text="Checking mirrors...", text_color="#60A5FA")

        def worker() -> None:
            results = probe_terabox_mirrors(timeout=4.0)
            self.after(0, lambda: self._apply_mirror_results(results))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_mirror_results(self, results: dict[str, int | None]) -> None:
        if not self.winfo_exists():
            return
        reachable = [(m, ms) for m, ms in results.items() if ms is not None]
        current = self.domain_var.get().strip()
        if reachable:
            best_mirror, best_ms = min(reachable, key=lambda x: x[1] or 99999)
            if results.get(current) is None:
                self.domain_var.set(best_mirror)
                self.mirror_hint.configure(
                    text=f"Switched to {best_mirror.replace('https://www.', '')} ({best_ms}ms)",
                    text_color="#34D399",
                )
            else:
                self.mirror_hint.configure(
                    text=f"Reachable ({results[current]}ms)",
                    text_color="#34D399",
                )
        else:
            self.mirror_hint.configure(
                text="All mirrors timed out in direct probe (try Default Browser / VPN)",
                text_color="#F59E0B",
            )

    def _open_in_existing_browser(self) -> None:
        self._apply_common_fields()
        url = f"{self.profile.terabox_domain.rstrip('/')}/main"
        webbrowser.open(url)
        self.status_label.configure(
            text=f"Opened {url} in your default browser. If needed, paste 'ndus' in Manual Cookie tab.",
            text_color="#60A5FA",
        )

    def destroy(self) -> None:
        if hasattr(self, "_login_cancel"):
            self._login_cancel.set()
        super().destroy()

    def _open_extension_setup(self) -> None:
        ext_dir = ensure_extension_folder()
        try:
            self.clipboard_clear()
            self.clipboard_append(str(ext_dir))
            self.update()
        except Exception:
            pass
        if sys.platform == "win32":
            try:
                os.startfile(str(ext_dir))
            except Exception:
                pass
        self.status_label.configure(
            text=(
                f"Copied path: {ext_dir} — In Chrome open chrome://extensions -> "
                "Developer mode ON -> Load unpacked -> select this folder."
            ),
            text_color="#60A5FA",
        )

    def _start_browser_login(self) -> None:
        self._apply_common_fields()
        self._login_cancel.clear()
        choice = self.browser_choice_var.get()
        selected_browser = self._browser_map.get(choice)

        self.browser_login_btn.configure(state="disabled", text="Waiting for Chrome...")
        if choice == "Open Chrome Tab (Auto-Detect via Extension)":
            self.status_label.configure(
                text="Opened a tab in your open Chrome — auto-detecting TeraBox login...",
                text_color="#60A5FA",
            )

            def worker() -> None:
                res = run_open_chrome_extension_login(
                    domain=self.profile.terabox_domain,
                    progress_cb=self.app.log,
                    cancel_event=self._login_cancel,
                )
                self.app.after(0, lambda: self._handle_browser_result(res))

            threading.Thread(target=worker, daemon=True).start()
            return

        if choice == "Built-in Edge WebView2":
            self.status_label.configure(text="Sign in inside the opened WebView2 window...", text_color="#60A5FA")

            def worker() -> None:
                res = launch_terabox_login_subprocess(domain=self.profile.terabox_domain)
                self.app.after(0, lambda: self._handle_browser_result(res))

            threading.Thread(target=worker, daemon=True).start()
            return

        bname = selected_browser.name if selected_browser else "Default Browser"
        self.status_label.configure(
            text=f"Sign in inside {bname} — OxaPlay Mount will capture your session automatically...",
            text_color="#60A5FA",
        )

        def worker() -> None:
            res = run_default_browser_login(
                domain=self.profile.terabox_domain,
                browser=selected_browser,
                progress_cb=self.app.log,
                cancel_event=self._login_cancel,
            )
            self.app.after(0, lambda: self._handle_browser_result(res))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_browser_result(self, res: dict) -> None:
        if not self.winfo_exists():
            return
        self.browser_login_btn.configure(state="normal", text="Auto-Detect from Open Chrome / Sign In")
        if not res.get("ok"):
            self.status_label.configure(text=res.get("error", "Login cancelled."), text_color="#F87171")
            if res.get("opened_external"):
                self.tabs.set("Manual Cookie")
            return
        self.profile.terabox_auth_mode = "browser"
        self.profile.terabox_cookie = res.get("cookie", "")
        self.profile.terabox_js_token = res.get("js_token", "")
        if res.get("domain"):
            self.profile.terabox_domain = res["domain"]
        used = _format_bytes(int(res.get("used", 0)))
        total = _format_bytes(int(res.get("total", 0)))
        via = res.get("browser_name") or "Browser"
        self.profile.terabox_user_label = f"Connected ({used} / {total})"
        self.app.config_manager.upsert_drive(self.profile)
        self.app.log(f"TeraBox '{self.profile.name}' signed in via {via} ({used} / {total}).")
        self.app.refresh_drives()
        should_mount = self.auto_mount_now_var.get()
        drive_id = self.profile.id
        self.destroy()
        if should_mount and self.app.dep_status and self.app.dep_status.ready:
            self.app._mount_async(drive_id)

    def _start_official_oauth(self) -> None:
        self._apply_common_fields()
        cid = self.tb_client_id.get().strip()
        csec = self.tb_client_secret.get().strip()
        psec = self.tb_private_secret.get().strip()
        if not cid or not csec:
            self.status_label.configure(text="Client ID and Client Secret are required.", text_color="#F87171")
            return
        self.oauth_btn.configure(state="disabled", text="Waiting for OAuth...")
        self.status_label.configure(text="Complete authorization in your browser...", text_color="#60A5FA")

        def worker() -> None:
            try:
                res = run_official_oauth_browser_flow(cid, csec, psec)
                self.app.after(0, lambda: self._handle_oauth_result(cid, csec, psec, res))
            except Exception as exc:
                self.app.after(0, lambda err=str(exc): self._handle_oauth_error(err))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_oauth_result(self, cid: str, csec: str, psec: str, res: dict) -> None:
        self.oauth_btn.configure(state="normal", text="Authorize via TeraBox OAuth")
        self.profile.terabox_auth_mode = "official_oauth"
        self.profile.terabox_client_id = cid
        self.profile.terabox_client_secret = csec
        self.profile.terabox_private_secret = psec
        self.profile.terabox_oauth_access_token = res["access_token"]
        self.profile.terabox_oauth_refresh_token = res.get("refresh_token", "")
        self.profile.terabox_oauth_api_domain = res.get("api_domain", "")
        self.profile.terabox_oauth_upload_domain = res.get("upload_domain", "")
        self.profile.terabox_token_expires_at = time.time() + int(res.get("expires_in", 172800))
        self.profile.terabox_user_label = "Official OAuth Connected"
        self.app.config_manager.upsert_drive(self.profile)
        self.app.log(f"TeraBox '{self.profile.name}' authorized via Official OAuth.")
        self.app.refresh_drives()
        should_mount = self.auto_mount_now_var.get()
        drive_id = self.profile.id
        self.destroy()
        if should_mount and self.app.dep_status and self.app.dep_status.ready:
            self.app._mount_async(drive_id)

    def _handle_oauth_error(self, err: str) -> None:
        self.oauth_btn.configure(state="normal", text="Authorize via TeraBox OAuth")
        self.status_label.configure(text=err, text_color="#F87171")

    def _verify_manual_cookie(self) -> None:
        self._apply_common_fields()
        raw = self.cookie_entry.get().strip()
        if not raw:
            self.status_label.configure(text="Please paste a TeraBox ndus cookie.", text_color="#F87171")
            return
        self.verify_cookie_btn.configure(state="disabled", text="Verifying...")
        self.status_label.configure(text="Checking TeraBox session...", text_color="#60A5FA")

        def worker() -> None:
            try:
                client = TeraBoxClient(auth_mode="browser", domain=self.profile.terabox_domain, cookie=raw)
                info = client.verify_session()
                info["domain"] = client.domain
                self.app.after(0, lambda: self._handle_cookie_ok(raw, info))
            except Exception as exc:
                self.app.after(0, lambda err=str(exc): self._handle_cookie_err(err))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_cookie_ok(self, raw: str, info: dict) -> None:
        self.verify_cookie_btn.configure(state="normal", text="Verify & Save Cookie")
        self.profile.terabox_auth_mode = "browser"
        self.profile.terabox_cookie = raw
        self.profile.terabox_js_token = info.get("js_token", "")
        if info.get("domain"):
            self.profile.terabox_domain = info["domain"]
        used = _format_bytes(int(info.get("used", 0)))
        total = _format_bytes(int(info.get("total", 0)))
        self.profile.terabox_user_label = f"Connected ({used} / {total})"
        self.app.config_manager.upsert_drive(self.profile)
        self.app.log(f"TeraBox '{self.profile.name}' verified ({used} / {total}).")
        self.app.refresh_drives()
        should_mount = self.auto_mount_now_var.get()
        drive_id = self.profile.id
        self.destroy()
        if should_mount and self.app.dep_status and self.app.dep_status.ready:
            self.app._mount_async(drive_id)

    def _handle_cookie_err(self, err: str) -> None:
        self.verify_cookie_btn.configure(state="normal", text="Verify & Save Cookie")
        self.status_label.configure(text=err, text_color="#F87171")


class WebDAVModal(ctk.CTkToplevel):
    """Modal dialog to configure a generic WebDAV drive."""

    def __init__(self, parent: "OxaPlayMountApp") -> None:
        super().__init__(parent)
        self.app = parent
        self.title("Connect WebDAV — OxaPlay Mount")
        self.geometry("460x390")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(container, text="Generic WebDAV Drive", font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w")

        ctk.CTkLabel(container, text="Drive Label").pack(anchor="w", pady=(10, 0))
        self.name_entry = ctk.CTkEntry(container)
        self.name_entry.insert(0, "WebDAV Drive")
        self.name_entry.pack(fill="x", pady=(4, 8))

        ctk.CTkLabel(container, text="Drive Letter").pack(anchor="w")
        letters = get_free_drive_letters()
        self.letter_var = ctk.StringVar(value=letters[0])
        ctk.CTkOptionMenu(container, values=letters, variable=self.letter_var).pack(fill="x", pady=(4, 8))

        ctk.CTkLabel(container, text="WebDAV URL").pack(anchor="w")
        self.url_entry = ctk.CTkEntry(container, placeholder_text="http://127.0.0.1:5244/dav")
        self.url_entry.pack(fill="x", pady=(4, 8))

        ctk.CTkLabel(container, text="Username").pack(anchor="w")
        self.user_entry = ctk.CTkEntry(container, placeholder_text="Optional username")
        self.user_entry.pack(fill="x", pady=(4, 8))

        ctk.CTkLabel(container, text="Password").pack(anchor="w")
        self.pass_entry = ctk.CTkEntry(container, placeholder_text="Optional password", show="*")
        self.pass_entry.pack(fill="x", pady=(4, 14))

        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x")
        ctk.CTkButton(btn_row, text="Cancel", fg_color="#334155", width=100, command=self.destroy).pack(
            side="right", padx=(8, 0)
        )
        ctk.CTkButton(btn_row, text="Save WebDAV Drive", command=self._save).pack(side="right")

    def _save(self) -> None:
        url = self.url_entry.get().strip()
        if not url:
            messagebox.showerror("Missing URL", "Please enter a WebDAV URL.", parent=self)
            return
        profile = DriveProfile(
            name=self.name_entry.get().strip() or "WebDAV Drive",
            provider="webdav",
            drive_letter=self.letter_var.get().strip().upper(),
            webdav_url=url,
            webdav_user=self.user_entry.get().strip(),
            webdav_password=self.pass_entry.get(),
            auto_mount=True,
        )
        self.app.config_manager.upsert_drive(profile)
        self.app.refresh_drives()
        self.destroy()


class OxaPlayMountApp(ctk.CTk):
    """Main OxaPlay Mount window and System Tray controller."""

    def __init__(self, start_minimized: bool = False) -> None:
        super().__init__()
        self.config_manager = ConfigManager()
        self.mount_manager = MountManager(
            self.config_manager,
            log_callback=self.log,
            status_callback=lambda: self.after(0, self.refresh_drives),
        )
        self.dep_status: DependencyStatus | None = None
        self.tray_icon: pystray.Icon | None = None
        self._quitting = False

        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.geometry("920x640")
        self.minsize(820, 540)
        self.configure(fg_color="#0B1120")

        ico_path = self.config_manager.app_dir / "oxaplay_mount.ico"
        ensure_ico_file(ico_path)
        try:
            self.iconbitmap(str(ico_path))
        except Exception:
            pass

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self._setup_tray()
        self._refresh_dependencies()
        pending = self.mount_manager.get_pending_uploads()
        if pending:
            self.log(f"Warning: {len(pending)} pending upload(s) found in cache waiting to sync to cloud.")
        self._refresh_cache_usage()
        self.after(10000, self._schedule_cache_refresh)
        self.refresh_drives()

        if start_minimized or self.config_manager.settings.start_minimized:
            self.after(250, self.withdraw)

        if self.config_manager.settings.auto_mount_on_start:
            self.after(900, self._auto_mount_saved_drives)

    def _build_ui(self) -> None:
        # Header
        header = ctk.CTkFrame(self, fg_color="#111827", corner_radius=12)
        header.pack(fill="x", padx=18, pady=(16, 10))

        title_col = ctk.CTkFrame(header, fg_color="transparent")
        title_col.pack(side="left", padx=16, pady=12)
        ctk.CTkLabel(
            title_col,
            text=APP_NAME,
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color="#F8FAFC",
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_col,
            text="Mount Google Drive & TeraBox as native Windows PC drives",
            font=ctk.CTkFont(size=12),
            text_color="#94A3B8",
        ).pack(anchor="w")

        dep_col = ctk.CTkFrame(header, fg_color="transparent")
        dep_col.pack(side="right", padx=16, pady=12)
        self.winfsp_badge = ctk.CTkLabel(
            dep_col,
            text="WinFsp: Checking...",
            fg_color="#1E293B",
            corner_radius=8,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12),
        )
        self.winfsp_badge.pack(side="left", padx=4)
        self.rclone_badge = ctk.CTkLabel(
            dep_col,
            text="Rclone: Checking...",
            fg_color="#1E293B",
            corner_radius=8,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12),
        )
        self.rclone_badge.pack(side="left", padx=4)
        self.install_deps_btn = ctk.CTkButton(
            dep_col,
            text="Install Missing",
            width=120,
            fg_color="#2563EB",
            command=self._install_missing_deps,
        )
        self.install_deps_btn.pack(side="left", padx=(6, 0))

        # Action toolbar
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", padx=18, pady=(0, 8))

        ctk.CTkButton(
            toolbar,
            text="+ Google Drive",
            width=140,
            fg_color="#1D4ED8",
            hover_color="#1E40AF",
            command=lambda: GoogleDriveModal(self),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            toolbar,
            text="+ TeraBox Drive",
            width=145,
            fg_color="#0F766E",
            hover_color="#115E59",
            command=lambda: TeraBoxModal(self),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            toolbar,
            text="+ WebDAV",
            width=110,
            fg_color="#334155",
            hover_color="#475569",
            command=lambda: WebDAVModal(self),
        ).pack(side="left")

        ctk.CTkButton(
            toolbar,
            text="Unmount All",
            width=110,
            fg_color="#7F1D1D",
            hover_color="#991B1B",
            command=self.mount_manager.unmount_all,
        ).pack(side="right")

        # Main tabview
        self.tabview = ctk.CTkTabview(self, fg_color="#111827", corner_radius=12)
        self.tabview.pack(fill="both", expand=True, padx=18, pady=(0, 16))
        self.drives_tab = self.tabview.add("Drives")
        self.settings_tab = self.tabview.add("Settings")
        self.logs_tab = self.tabview.add("Logs")

        self.drives_scroll = ctk.CTkScrollableFrame(self.drives_tab, fg_color="transparent")
        self.drives_scroll.pack(fill="both", expand=True, padx=6, pady=6)

        self.upload_status_label = ctk.CTkLabel(
            self.drives_tab,
            text="",
            text_color="#60A5FA",
            font=ctk.CTkFont(size=12),
        )
        self.upload_status_label.pack(anchor="w", padx=12, pady=(0, 6))

        self._build_settings_tab()
        self._build_logs_tab()

    def _build_settings_tab(self) -> None:
        s = self.config_manager.settings
        frame = ctk.CTkScrollableFrame(self.settings_tab, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=14, pady=10)

        row1 = ctk.CTkFrame(frame, fg_color="transparent")
        row1.pack(fill="x", pady=5)
        ctk.CTkLabel(row1, text="VFS Cache Mode", width=180, anchor="w").pack(side="left")
        self.cache_mode_var = ctk.StringVar(value=s.vfs_cache_mode)
        ctk.CTkOptionMenu(row1, values=["minimal", "writes", "full", "off"], variable=self.cache_mode_var).pack(
            side="left"
        )
        ctk.CTkLabel(
            row1,
            text="minimal = direct cloud streaming (0 SSD copy)",
            text_color="#94A3B8",
            font=ctk.CTkFont(size=11),
        ).pack(side="left", padx=10)

        row2 = ctk.CTkFrame(frame, fg_color="transparent")
        row2.pack(fill="x", pady=5)
        ctk.CTkLabel(row2, text="Max Disk Cache Size", width=180, anchor="w").pack(side="left")
        self.cache_size_var = ctk.StringVar(value=s.vfs_cache_max_size)
        ctk.CTkOptionMenu(row2, values=["512M", "1G", "2G", "5G", "10G"], variable=self.cache_size_var).pack(
            side="left"
        )

        row_age = ctk.CTkFrame(frame, fg_color="transparent")
        row_age.pack(fill="x", pady=5)
        ctk.CTkLabel(row_age, text="Cache Auto-Expire Age", width=180, anchor="w").pack(side="left")
        self.cache_age_var = ctk.StringVar(value=s.vfs_cache_max_age)
        ctk.CTkOptionMenu(row_age, values=["10s", "30s", "1m", "2m", "15m", "1h"], variable=self.cache_age_var).pack(
            side="left"
        )

        row3 = ctk.CTkFrame(frame, fg_color="transparent")
        row3.pack(fill="x", pady=5)
        ctk.CTkLabel(row3, text="Read Chunk Size", width=180, anchor="w").pack(side="left")
        self.chunk_size_var = ctk.StringVar(value=s.vfs_read_chunk_size)
        ctk.CTkOptionMenu(row3, values=["16M", "32M", "64M", "128M"], variable=self.chunk_size_var).pack(side="left")

        cache_bar = ctk.CTkFrame(frame, fg_color="#1E293B", corner_radius=10)
        cache_bar.pack(fill="x", pady=(10, 8))
        self.cache_usage_label = ctk.CTkLabel(
            cache_bar,
            text="SSD Cache Used: Checking...",
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self.cache_usage_label.pack(side="left", padx=14, pady=10)
        ctk.CTkButton(
            cache_bar,
            text="Clear Cache Now",
            width=140,
            fg_color="#DC2626",
            hover_color="#B91C1C",
            command=self._clear_cache_clicked,
        ).pack(side="right", padx=(6, 12), pady=8)
        ctk.CTkButton(
            cache_bar,
            text="Refresh",
            width=80,
            fg_color="#334155",
            hover_color="#475569",
            command=self._refresh_cache_usage,
        ).pack(side="right", padx=4, pady=8)

        self.auto_clear_cache_var = ctk.BooleanVar(value=s.auto_clear_cache_on_unmount)
        ctk.CTkCheckBox(
            frame,
            text="Automatically clear SSD cache on Unmount, Startup, and Exit",
            variable=self.auto_clear_cache_var,
        ).pack(anchor="w", pady=(6, 6))

        self.network_mode_var = ctk.BooleanVar(value=s.network_mode)
        ctk.CTkCheckBox(
            frame,
            text="Mount as Windows Network Drive (--network-mode)",
            variable=self.network_mode_var,
        ).pack(anchor="w", pady=6)

        self.auto_mount_var = ctk.BooleanVar(value=s.auto_mount_on_start)
        ctk.CTkCheckBox(
            frame,
            text="Automatically mount enabled drives when OxaPlay Mount starts",
            variable=self.auto_mount_var,
        ).pack(anchor="w", pady=6)

        self.start_min_var = ctk.BooleanVar(value=s.start_minimized)
        ctk.CTkCheckBox(
            frame,
            text="Start minimized in System Tray",
            variable=self.start_min_var,
        ).pack(anchor="w", pady=6)

        self.win_startup_var = ctk.BooleanVar(value=s.launch_on_windows_startup)
        ctk.CTkCheckBox(
            frame,
            text="Launch OxaPlay Mount automatically when Windows starts",
            variable=self.win_startup_var,
        ).pack(anchor="w", pady=6)

        ctk.CTkButton(frame, text="Save Settings", width=150, command=self._save_settings).pack(anchor="w", pady=14)

    def _build_logs_tab(self) -> None:
        top = ctk.CTkFrame(self.logs_tab, fg_color="transparent")
        top.pack(fill="x", padx=10, pady=(8, 4))
        ctk.CTkLabel(top, text="Mount Engine & Auth Logs", text_color="#94A3B8").pack(side="left")
        ctk.CTkButton(top, text="Clear", width=80, fg_color="#334155", command=self._clear_logs).pack(side="right")

        self.log_box = ctk.CTkTextbox(self.logs_tab, fg_color="#0F172A", text_color="#E2E8F0")
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.log_box.configure(state="disabled")

    def log(self, message: str) -> None:
        def _append() -> None:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", message + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        if threading.current_thread() is threading.main_thread():
            _append()
        else:
            self.after(0, _append)

    def _clear_logs(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _refresh_cache_usage(self) -> None:
        def worker() -> None:
            used = self.mount_manager.get_cache_usage_bytes()
            self.after(0, lambda u=used: self._set_cache_label(u))

        threading.Thread(target=worker, daemon=True).start()

    def _set_cache_label(self, used_bytes: int) -> None:
        if hasattr(self, "cache_usage_label") and self.cache_usage_label.winfo_exists():
            self.cache_usage_label.configure(text=f"SSD Cache Used: {_format_bytes(used_bytes)}")

    def _schedule_cache_refresh(self) -> None:
        if self._quitting:
            return
        self._refresh_cache_usage()
        self.after(10000, self._schedule_cache_refresh)

    def _clear_cache_clicked(self) -> None:
        def worker() -> None:
            freed = self.mount_manager.clear_cache()
            remaining = self.mount_manager.get_cache_usage_bytes()
            self.after(0, lambda: self._on_cache_cleared(freed, remaining))

        threading.Thread(target=worker, daemon=True).start()

    def _on_cache_cleared(self, freed: int, remaining: int) -> None:
        self._set_cache_label(remaining)
        pending = self.mount_manager.get_pending_uploads()
        if pending:
            force = messagebox.askyesno(
                "Pending Uploads Found",
                f"Freed {_format_bytes(freed)} of clean cache.\n\n"
                f"{len(pending)} pending file(s) ({_format_bytes(remaining)}) have not finished uploading to cloud yet.\n"
                "Do you want to FORCE DELETE those pending cache files too?",
                parent=self,
            )
            if force:
                def force_worker() -> None:
                    extra = self.mount_manager.clear_cache(include_dirty=True)
                    rem = self.mount_manager.get_cache_usage_bytes()
                    self.after(
                        0,
                        lambda: (
                            self._set_cache_label(rem),
                            messagebox.showinfo(
                                "Force Cache Cleared",
                                f"Freed {_format_bytes(freed + extra)} total from C: drive.",
                                parent=self,
                            ),
                        ),
                    )

                threading.Thread(target=force_worker, daemon=True).start()
            return
        if freed > 0:
            messagebox.showinfo("Cache Cleared", f"Freed {_format_bytes(freed)} from C: drive cache.", parent=self)
        elif remaining > 0:
            messagebox.showinfo(
                "Cache Partially In Use",
                f"Active mounted files could not be deleted while open ({_format_bytes(remaining)} remaining). Unmount drives to clear completely.",
                parent=self,
            )
        else:
            messagebox.showinfo("Cache Clean", "SSD cache is already 0 B.", parent=self)

    def _save_settings(self) -> None:
        s = self.config_manager.settings
        s.vfs_cache_mode = self.cache_mode_var.get()
        s.vfs_cache_max_size = self.cache_size_var.get()
        s.vfs_cache_max_age = self.cache_age_var.get()
        s.vfs_read_chunk_size = self.chunk_size_var.get()
        s.auto_clear_cache_on_unmount = self.auto_clear_cache_var.get()
        s.network_mode = self.network_mode_var.get()
        s.auto_mount_on_start = self.auto_mount_var.get()
        s.start_minimized = self.start_min_var.get()
        s.launch_on_windows_startup = self.win_startup_var.get()
        s.settings_schema = 5
        self.config_manager.save()
        try:
            set_windows_startup(s.launch_on_windows_startup)
        except Exception as exc:
            self.log(f"Could not update Windows startup entry: {exc}")
        self.log("Settings saved. Remount active drives to apply new VFS flags.")

    def _refresh_dependencies(self) -> None:
        def worker() -> None:
            status = check_dependencies()
            self.after(0, lambda: self._apply_dep_status(status))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_dep_status(self, status: DependencyStatus) -> None:
        self.dep_status = status
        if status.winfsp_installed:
            self.winfsp_badge.configure(text="WinFsp: Ready", fg_color="#065F46")
        else:
            self.winfsp_badge.configure(text="WinFsp: Missing", fg_color="#991B1B")

        if status.rclone_path:
            self.rclone_badge.configure(text="Rclone: Ready", fg_color="#065F46")
        else:
            self.rclone_badge.configure(text="Rclone: Missing", fg_color="#991B1B")

        if status.ready:
            self.install_deps_btn.pack_forget()
        else:
            self.install_deps_btn.pack(side="left", padx=(6, 0))

    def _install_missing_deps(self) -> None:
        self.install_deps_btn.configure(state="disabled", text="Installing...")

        def worker() -> None:
            try:
                status = check_dependencies()
                if not status.rclone_path:
                    install_rclone(progress_cb=self.log)
                if not status.winfsp_installed:
                    install_winfsp(progress_cb=self.log)
                updated = check_dependencies()
                self.after(0, lambda: self._apply_dep_status(updated))
            except Exception as exc:
                self.log(f"Dependency install error: {exc}")
                self.after(
                    0,
                    lambda err=str(exc): messagebox.showerror("Install Failed", err, parent=self),
                )
            finally:
                self.after(0, lambda: self.install_deps_btn.configure(state="normal", text="Install Missing"))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_drives(self) -> None:
        for child in self.drives_scroll.winfo_children():
            child.destroy()

        drives = self.config_manager.drives
        if not drives:
            empty = ctk.CTkFrame(self.drives_scroll, fg_color="#1E293B", corner_radius=12)
            empty.pack(fill="x", pady=24, padx=16)
            ctk.CTkLabel(
                empty,
                text="No Cloud Drives Configured Yet",
                font=ctk.CTkFont(size=17, weight="bold"),
            ).pack(pady=(22, 6))
            ctk.CTkLabel(
                empty,
                text="Click '+ Google Drive' or '+ TeraBox Drive' above to sign in and mount a PC drive letter.",
                text_color="#94A3B8",
            ).pack(pady=(0, 22))
            return

        for profile in drives:
            self._render_drive_card(profile)

    def _render_drive_card(self, profile: DriveProfile) -> None:
        mounted = self.mount_manager.is_mounted(profile.id)
        authed = profile.is_authenticated()

        card = ctk.CTkFrame(self.drives_scroll, fg_color="#1E293B", corner_radius=12)
        card.pack(fill="x", pady=6, padx=4)

        left = ctk.CTkFrame(card, fg_color="transparent")
        left.pack(side="left", fill="both", expand=True, padx=16, pady=12)

        top_line = ctk.CTkFrame(left, fg_color="transparent")
        top_line.pack(fill="x")

        provider_colors = {
            "gdrive": ("Google Drive", "#1D4ED8"),
            "terabox": ("TeraBox", "#0F766E"),
            "webdav": ("WebDAV", "#475569"),
        }
        plabel, pcolor = provider_colors.get(profile.provider, (profile.provider.upper(), "#475569"))
        ctk.CTkLabel(
            top_line,
            text=plabel,
            fg_color=pcolor,
            corner_radius=6,
            padx=8,
            pady=2,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkLabel(
            top_line,
            text=profile.name,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(side="left")

        if mounted:
            status_text = f"Mounted at {profile.drive_letter}:\\"
            status_color = "#10B981"
        elif authed:
            status_text = profile.terabox_user_label or "Signed In (Ready)"
            status_color = "#60A5FA"
        else:
            status_text = "Sign-In Required"
            status_color = "#F59E0B"

        ctk.CTkLabel(
            left,
            text=status_text,
            text_color=status_color,
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", pady=(6, 0))

        right = ctk.CTkFrame(card, fg_color="transparent")
        right.pack(side="right", padx=14, pady=12)

        letters = sorted(set(get_free_drive_letters() + [profile.drive_letter]))
        letter_var = ctk.StringVar(value=profile.drive_letter)

        def on_letter_change(new_letter: str, pid: str = profile.id) -> None:
            p = self.config_manager.get_drive(pid)
            if p:
                p.drive_letter = new_letter.upper()
                self.config_manager.upsert_drive(p)

        letter_menu = ctk.CTkOptionMenu(
            right,
            values=[f"{l}:" for l in letters],
            variable=ctk.StringVar(value=f"{profile.drive_letter}:"),
            width=72,
            state="disabled" if mounted else "normal",
            command=lambda val: on_letter_change(val.rstrip(":")),
        )
        letter_menu.pack(side="left", padx=4)

        auto_var = ctk.BooleanVar(value=profile.auto_mount)

        def on_auto_toggle(pid: str = profile.id, var: ctk.BooleanVar = auto_var) -> None:
            p = self.config_manager.get_drive(pid)
            if p:
                p.auto_mount = var.get()
                self.config_manager.upsert_drive(p)

        ctk.CTkCheckBox(right, text="Auto", width=60, variable=auto_var, command=on_auto_toggle).pack(
            side="left", padx=4
        )

        if mounted:
            ctk.CTkButton(
                right,
                text="Open",
                width=70,
                fg_color="#334155",
                command=lambda ltr=profile.drive_letter: os.startfile(f"{ltr}:\\"),
            ).pack(side="left", padx=4)
            ctk.CTkButton(
                right,
                text="Unmount",
                width=90,
                fg_color="#B91C1C",
                hover_color="#991B1B",
                command=lambda pid=profile.id: self._unmount_async(pid),
            ).pack(side="left", padx=4)
        else:
            ctk.CTkButton(
                right,
                text="Mount",
                width=85,
                fg_color="#059669",
                hover_color="#047857",
                state="normal" if authed else "disabled",
                command=lambda pid=profile.id: self._mount_async(pid, interactive=True),
            ).pack(side="left", padx=4)

        if authed:
            ctk.CTkButton(
                right,
                text="Upload",
                width=78,
                fg_color="#7C3AED",
                hover_color="#6D28D9",
                command=lambda p=profile: self._direct_upload_clicked(p),
            ).pack(side="left", padx=4)

        if profile.provider in ("gdrive", "terabox"):
            ctk.CTkButton(
                right,
                text="Re-Login" if authed else "Sign In",
                width=85,
                fg_color="#2563EB",
                command=lambda p=profile: self._open_auth_modal(p),
            ).pack(side="left", padx=4)

        ctk.CTkButton(
            right,
            text="Remove",
            width=75,
            fg_color="#334155",
            hover_color="#7F1D1D",
            command=lambda pid=profile.id: self._remove_drive(pid),
        ).pack(side="left", padx=(4, 0))

    def _direct_upload_clicked(self, profile: DriveProfile) -> None:
        files = filedialog.askopenfilenames(
            title=f"Select files to upload directly to {profile.name} (no C: copy)",
            parent=self,
        )
        if not files:
            return
        remote_dir = simpledialog.askstring(
            "Target Cloud Folder",
            f"Enter folder path on {profile.name} (leave '/' for root):",
            initialvalue="/",
            parent=self,
        )
        if remote_dir is None:
            return
        self.upload_status_label.configure(text=f"Starting direct parallel upload to {profile.name}...", text_color="#60A5FA")

        def worker() -> None:
            try:
                self.mount_manager.direct_upload_files(
                    profile.id,
                    list(files),
                    remote_dir=remote_dir,
                    progress_cb=lambda msg: self.after(
                        0, lambda m=msg: self.upload_status_label.configure(text=m, text_color="#60A5FA")
                    ),
                )
                self.after(
                    0,
                    lambda: (
                        self.upload_status_label.configure(
                            text=f"Uploaded {len(files)} file(s) directly to {profile.name} (0 bytes cached on C:).",
                            text_color="#34D399",
                        ),
                        messagebox.showinfo(
                            "Upload Complete",
                            f"Uploaded {len(files)} file(s) directly to {profile.name} without saving to C: drive.",
                            parent=self,
                        ),
                    ),
                )
            except Exception as exc:
                self.log(f"Direct upload error: {exc}")
                self.after(
                    0,
                    lambda err=str(exc): (
                        self.upload_status_label.configure(text=f"Upload failed: {err}", text_color="#F87171"),
                        messagebox.showerror("Upload Failed", err, parent=self),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _open_auth_modal(self, profile: DriveProfile) -> None:
        if profile.provider == "gdrive":
            GoogleDriveModal(self, profile=profile)
        elif profile.provider == "terabox":
            TeraBoxModal(self, profile=profile)

    def _mount_async(self, drive_id: str, interactive: bool = False) -> None:
        if interactive:
            pending = self.mount_manager.get_pending_uploads()
            if pending:
                used = _format_bytes(self.mount_manager.get_cache_usage_bytes())
                clear_first = messagebox.askyesno(
                    "Stuck Pending Cache Found",
                    f"Found {len(pending)} pending file(s) ({used}) in cache from a previous session.\n"
                    "This can delay mounting the drive letter.\n\n"
                    "Clear this stuck cache now so the drive mounts immediately?",
                    parent=self,
                )
                if clear_first:
                    self.mount_manager.clear_cache(include_dirty=True)
                    self._refresh_cache_usage()

        def worker() -> None:
            try:
                self.mount_manager.mount_drive(drive_id)
            except Exception as exc:
                self.log(f"Mount error: {exc}")
                self.after(0, lambda err=str(exc): messagebox.showerror("Mount Error", err, parent=self))
                self.after(0, self.refresh_drives)

        threading.Thread(target=worker, daemon=True).start()

    def _unmount_async(self, drive_id: str) -> None:
        threading.Thread(target=lambda: self.mount_manager.unmount_drive(drive_id), daemon=True).start()

    def _remove_drive(self, drive_id: str) -> None:
        self.mount_manager.unmount_drive(drive_id)
        self.config_manager.remove_drive(drive_id)
        self.refresh_drives()

    def _auto_mount_saved_drives(self) -> None:
        for profile in self.config_manager.drives:
            if profile.auto_mount and profile.is_authenticated() and not self.mount_manager.is_mounted(profile.id):
                self._mount_async(profile.id)

    def _setup_tray(self) -> None:
        image = create_app_icon_image(64)
        menu = pystray.Menu(
            pystray.MenuItem("Show OxaPlay Mount", self._show_window, default=True),
            pystray.MenuItem("Unmount All Drives", lambda _icon, _item: self.mount_manager.unmount_all()),
            pystray.MenuItem("Quit OxaPlay Mount", self._quit_app),
        )
        self.tray_icon = pystray.Icon("OxaPlayMount", image, APP_NAME, menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _show_window(self, *_args) -> None:
        self.after(0, self._restore_window)

    def _restore_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _on_close_window(self) -> None:
        if self.tray_icon is not None and not self._quitting:
            self.withdraw()
            return
        self._quit_app()

    def _quit_app(self, *_args) -> None:
        self._quitting = True
        self.mount_manager.unmount_all()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.after(0, self.destroy)


def run_gui(start_minimized: bool = False) -> None:
    app = OxaPlayMountApp(start_minimized=start_minimized)
    app.mainloop()
