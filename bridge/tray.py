from __future__ import annotations

from typing import Any, Callable


def create_tray_icon_image() -> Any:
    """Generate a crisp 64x64 RGBA dark-blue 'RA' icon without requiring an external .ico file."""
    from PIL import Image, ImageDraw, ImageFont

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=(15, 76, 129, 255), outline=(56, 189, 248, 255), width=2)
    draw.ellipse((43, 8, 55, 20), fill=(34, 197, 94, 255), outline=(255, 255, 255, 255), width=1)

    font = None
    for font_name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(font_name, 26)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()

    text = "RA"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (size - tw) / 2 - bbox[0]
    ty = (size - th) / 2 - bbox[1] + 2
    draw.text((tx, ty), text, fill=(255, 255, 255, 255), font=font)
    return img


class TrayManager:
    """Windows System Tray wrapper using pystray (detached background icon)."""

    def __init__(
        self,
        on_show: Callable[[], None],
        on_exit: Callable[[], None],
        title: str = "RadClinic MRI Bridge",
    ) -> None:
        self._on_show = on_show
        self._on_exit = on_exit
        self._title = title
        self._icon: Any = None

    @staticmethod
    def is_available() -> bool:
        try:
            import PIL  # noqa: F401
            import pystray  # noqa: F401

            return True
        except Exception:
            return False

    def start(self) -> bool:
        if self._icon is not None:
            return True
        if not self.is_available():
            return False
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem("📂 Oynani ochish", lambda icon, item: self._on_show(), default=True),
            pystray.MenuItem("🚪 Dasturdan to‘liq chiqish", lambda icon, item: self._on_exit()),
        )
        self._icon = pystray.Icon(
            "RadClinicMRIBridge",
            create_tray_icon_image(),
            self._title,
            menu=menu,
        )
        self._icon.run_detached()
        return True

    def notify(self, message: str, title: str = "RadClinic MRI Bridge") -> None:
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
