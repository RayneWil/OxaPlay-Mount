# OxaPlay Mount

Mount **Google Drive**, **TeraBox**, and **WebDAV** cloud storage directly as native Windows PC drives (`G:\`, `T:\`, etc.) so you can browse, stream media, copy, and edit files directly in Windows Explorer like a normal hard drive.

## Download (Windows PC)

Download **`OxaPlay Mount.exe`** from the [Latest Release](https://github.com/RayneWil/OxaPlay-Mount/releases/latest) page and run it directly. Inside the app, click **Install Missing** if Rclone or WinFsp are not already installed on your PC.

## Features

- **Google Drive (Official OAuth 2.0):** One-click Google sign-in via Rclone's official OAuth flow with automatic token refresh.
- **TeraBox Dual-Mode Login + Built-in WebDAV Bridge:**
  - **Default Browser Sign-In:** Automatically detects and launches your default Chromium browser (Chrome, Brave, Vivaldi, Opera, etc.) to sign into TeraBox with automatic cookie capture (`ndus` + `jsToken`), plus automatic mirror reachability probing (`1024tera.com` / `terabox.com` / `teraboxapp.com`) and Edge WebView2 fallback.
  - **Official TeraBox Open Platform OAuth 2.0:** Supports `client_id` / `client_secret` / `private_secret` (Authorization Code & Device Code flows) if you have TeraBox Open Platform credentials.
  - **Manual Cookie / External WebDAV:** Paste `ndus` cookie or connect any WebDAV endpoint.
- **Real Windows Drive Letters via Rclone + WinFsp:** Full Windows Explorer integration, VFS disk caching (`full` / `writes` / `minimal`), HTTP Range seeking for smooth video playback, and system tray support.
- **One-Click Dependency Setup:** Automatically detects and installs **Rclone** and **WinFsp** from official releases if missing.
- **Secure Local Storage:** Saved tokens and session cookies are encrypted on Windows using DPAPI (`CryptProtectData`).

## Requirements (Windows 10 / 11)

- **WinFsp** (Windows File System Proxy) — auto-installable from inside the app
- **Rclone** — auto-installable from inside the app
- **Microsoft Edge WebView2 Runtime** (pre-installed on Windows 10/11)

## Run from Source

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

## Build `OxaPlay Mount.exe`

```powershell
python build_exe.py
```

The standalone executable will be created at `dist\OxaPlay Mount.exe`.

## Important Note on TeraBox

TeraBox does not provide a self-service public developer console (official OAuth credentials require manual approval via `business@terabox.com`). When using Browser Sign-In mode without official Open Platform credentials, TeraBox may periodically ask you to re-authenticate or complete verification in the login window. OxaPlay Mount surfaces session status clearly and lets you re-sign in with one click without attempting to bypass any security or anti-bot checks.
