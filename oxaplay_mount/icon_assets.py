"""Programmatic app and tray icon generator using Pillow."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def create_app_icon_image(size: int = 256, accent: str = "#3B82F6") -> Image.Image:
    """Create a crisp modern OxaPlay Mount icon (cloud + drive badge)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.06)
    radius = int(size * 0.22)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill="#0F172A",
        outline=accent,
        width=max(2, size // 32),
    )

    # Stylized cloud silhouette
    cx, cy = size * 0.5, size * 0.43
    r1 = size * 0.16
    r2 = size * 0.13
    r3 = size * 0.12
    draw.ellipse([cx - r1, cy - r1, cx + r1, cy + r1], fill="#60A5FA")
    draw.ellipse([cx - r1 * 1.45 - r2 * 0.4, cy - r2 * 0.35, cx - r1 * 0.15, cy + r2 * 1.1], fill="#60A5FA")
    draw.ellipse([cx + r1 * 0.15, cy - r3 * 0.2, cx + r1 * 1.45 + r3 * 0.3, cy + r3 * 1.15], fill="#60A5FA")
    draw.rectangle(
        [cx - r1 * 1.25, cy + size * 0.01, cx + r1 * 1.25, cy + r2 * 1.1],
        fill="#60A5FA",
    )

    # Drive bar at bottom
    bar_top = int(size * 0.64)
    bar_bottom = int(size * 0.80)
    bar_left = int(size * 0.20)
    bar_right = int(size * 0.80)
    draw.rounded_rectangle(
        [bar_left, bar_top, bar_right, bar_bottom],
        radius=max(3, size // 24),
        fill="#1E293B",
        outline="#93C5FD",
        width=max(1, size // 48),
    )

    # Drive activity LED
    led_r = max(2, size // 30)
    led_cx = int(size * 0.70)
    led_cy = (bar_top + bar_bottom) // 2
    draw.ellipse([led_cx - led_r, led_cy - led_r, led_cx + led_r, led_cy + led_r], fill="#34D399")
    return img


def ensure_ico_file(target_path: Path) -> Path:
    """Write a multi-resolution .ico file for Windows executable and taskbar."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    img = create_app_icon_image(256)
    img.save(
        target_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return target_path
