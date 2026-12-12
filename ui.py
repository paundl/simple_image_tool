"""Look and feel helpers: theme (sv-ttk light/dark), colours, tooltips, drawn icons and
tag chips, and the remembered window state. No app logic here."""
import json
import os
import re
import subprocess
import sys
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import asdict, dataclass
from typing import Callable, Dict, Optional, Union

from PIL import Image, ImageDraw, ImageFont, ImageTk

try:
    import sv_ttk
except ImportError:  # the app still works with the plain Tk look
    sv_ttk = None

THEME_SYSTEM, THEME_LIGHT, THEME_DARK = "system", "light", "dark"

# Colours per theme. Tag colours and backgrounds keep enough contrast in both.
PALETTES = {
    THEME_LIGHT: {
        "fg": "#1c1c1c", "muted": "#5f5f5f", "ok": "#0f7b0f", "warning": "#9d5d00", "error": "#c42b1c",
        "outtakes": "#1f5fbf", "delete": "#c42b1c",
        "dup": "#ffd9a8", "partial": "#fff0dc",
        "menu_bg": "#f3f3f3", "menu_active": "#e0e0e0",
        "list_bg": "#ffffff",
    },
    THEME_DARK: {
        "fg": "#f0f0f0", "muted": "#a0a0a0", "ok": "#6ccb5f", "warning": "#fce100", "error": "#ff99a4",
        "outtakes": "#7ab8ff", "delete": "#ff8a80",
        "dup": "#6b4514", "partial": "#45341f",
        "menu_bg": "#202020", "menu_active": "#3a3a3a",
        "list_bg": "#1c1c1c",
    },
}
# the same in both themes: the preview is always on a neutral dark background
PREVIEW_BG, PREVIEW_FG, PANE_BG = "#262626", "#e6e6e6", "#1f1f1f"
CONSOLE = {"bg": "#1e1e1e", "fg": "#d4d4d4", "warning": "#e5a50a", "error": "#f48771", "time": "#808080"}
CHIP_COLORS = {"outtakes": "#2f6fd6", "delete": "#d13438"}


# ---------- theme ----------

def detect_dark_mode() -> Optional[bool]:
    """Whether the OS uses a dark theme; None if that cannot be told."""
    try:
        if sys.platform == "win32":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        if sys.platform == "darwin":
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                 capture_output=True, text=True, timeout=2)
            return "dark" in out.stdout.lower()
        for schema, key in (("org.gnome.desktop.interface", "color-scheme"),
                            ("org.cinnamon.desktop.interface", "gtk-theme"),
                            ("org.gnome.desktop.interface", "gtk-theme")):
            out = subprocess.run(["gsettings", "get", schema, key],
                                 capture_output=True, text=True, timeout=2)
            value = out.stdout.strip().strip("'").lower()
            if out.returncode == 0 and value and value != "default":
                return "dark" in value
    except Exception:
        pass
    return None


def resolve_theme(choice: str) -> str:
    if choice in (THEME_LIGHT, THEME_DARK):
        return choice
    return THEME_DARK if detect_dark_mode() else THEME_LIGHT


def apply_theme(root: tk.Tk, theme: str) -> bool:
    """Switch the ttk theme. Returns False if sv-ttk is not available."""
    if sv_ttk is None:
        return False
    sv_ttk.set_theme(theme, root)
    _scale_fonts(root)
    return True


def _scale_fonts(root: tk.Tk):
    """sv-ttk sizes its fonts in pixels, which stay tiny on HiDPI screens and use a
    Windows-only family elsewhere: base them on the system default font instead."""
    default = tkfont.nametofont("TkDefaultFont", root=root)
    # the configured size, not actual(): that one is already scaled for the screen
    size = default.cget("size") or 10   # points; negative = pixels
    family = default.actual("family") if sys.platform != "win32" else "Segoe UI"
    sizes = {"SunValleyCaptionFont": (0.85, "normal"), "SunValleyBodyFont": (1, "normal"),
             "SunValleyBodyStrongFont": (1, "bold"), "SunValleyBodyLargeFont": (1.25, "normal"),
             "SunValleySubtitleFont": (1.4, "bold"), "SunValleyTitleFont": (1.9, "bold")}
    for name, (factor, weight) in sizes.items():
        try:
            tkfont.nametofont(name, root=root).configure(family=family, size=round(size * factor) or size,
                                                         weight=weight)
        except tk.TclError:
            pass


# ---------- tooltips ----------

class Tooltip:
    """A small hint shown while the mouse rests on a widget. `text` may be a callable,
    so the hint can follow the widget's state (e.g. why it is greyed out)."""

    def __init__(self, widget: tk.Widget, text: Union[str, Callable[[], str]], delay_ms: int = 500):
        self.widget, self.text, self.delay = widget, text, delay_ms
        self.tip: Optional[tk.Toplevel] = None
        self._after = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")

    def current_text(self) -> str:
        return self.text() if callable(self.text) else self.text

    def _schedule(self, event=None):
        self._cancel()
        self._after = self.widget.after(self.delay, self.show)

    def _cancel(self):
        if self._after is not None:
            self.widget.after_cancel(self._after)
            self._after = None

    def show(self):
        text = self.current_text()
        if not text or self.tip is not None:
            return
        x = self.widget.winfo_rootx() + 8
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tip, text=text, justify=tk.LEFT, padx=8, pady=4, bg="#2b2b2b", fg="#f0f0f0",
                 relief=tk.SOLID, bd=1).pack()

    def hide(self, event=None):
        self._cancel()
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


# ---------- drawn images ----------

def _font(px: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=px)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def tag_chip(text: str, color: str, height: int, width: int) -> Image.Image:
    """A rounded label ("outtake", "delete") drawn at 4x and scaled down for smooth edges."""
    s = 4
    img = Image.new("RGBA", (width * s, height * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    chip_h = int(height * 0.78) * s
    top = (height * s - chip_h) // 2
    d.rounded_rectangle([0, top, width * s - 1, top + chip_h], radius=chip_h // 2, fill=color)
    font = _font(int(chip_h * 0.62))
    d.text((width * s // 2, height * s // 2), text, fill="white", font=font, anchor="mm")
    return img.resize((width, height), Image.LANCZOS)


def chip_width(texts, height: int) -> int:
    """A common width for chips holding these texts."""
    font = _font(int(height * 0.78 * 0.62 * 4))
    widest = max(font.getlength(t) for t in texts) / 4
    return int(widest + height * 0.9)


def blank(width: int, height: int) -> Image.Image:
    return Image.new("RGBA", (width, height), (0, 0, 0, 0))


def icon(name: str, color: str, size: int) -> Image.Image:
    """Simple line icons for the toolbar, drawn at 4x and scaled down."""
    s = 4
    n = size * s
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    w = max(2 * s, n // 12)          # line width
    m = n // 8                        # margin
    if name == "folder":
        d.rounded_rectangle([m, n * 3 // 10, n - m, n - m], radius=n // 14, outline=color, width=w)
        d.line([m, n * 3 // 10, m, n // 5, n * 2 // 5, n // 5, n // 2, n * 3 // 10], fill=color, width=w)
    elif name in ("outtake", "delete"):
        fill = CHIP_COLORS["outtakes" if name == "outtake" else "delete"]
        d.ellipse([m, m, n - m, n - m], fill=fill)
        font = _font(int(n * 0.55))
        d.text((n // 2, n // 2), "1" if name == "outtake" else "2", fill="white", font=font, anchor="mm")
    elif name == "move":
        d.rounded_rectangle([m, n // 2, n - m, n - m], radius=n // 14, outline=color, width=w)
        d.line([n // 2, m, n // 2, n * 5 // 8], fill=color, width=w)
        d.polygon([(n * 3 // 10, n * 7 // 16), (n * 7 // 10, n * 7 // 16), (n // 2, n * 11 // 16)], fill=color)
    elif name == "compare":
        d.rounded_rectangle([m, n // 4, n // 2 - w, n * 3 // 4], radius=n // 16, outline=color, width=w)
        d.rounded_rectangle([n // 2 + w, n // 4, n - m, n * 3 // 4], radius=n // 16, outline=color, width=w)
    elif name == "keyboard":
        d.rounded_rectangle([m, n // 4, n - m, n * 3 // 4], radius=n // 12, outline=color, width=w)
        for row, y in enumerate((n * 3 // 8, n // 2)):
            for i in range(4):
                x = m + n // 7 + i * n // 6 + (row * n // 12)
                d.rectangle([x, y - w // 2, x + w, y + w // 2], fill=color)
        d.line([n * 3 // 8, n * 5 // 8, n * 5 // 8, n * 5 // 8], fill=color, width=w)
    elif name == "console":
        d.rounded_rectangle([m, m * 3 // 2, n - m, n - m * 3 // 2], radius=n // 12, outline=color, width=w)
        d.line([n * 3 // 10, n * 2 // 5, n * 9 // 20, n // 2, n * 3 // 10, n * 3 // 5], fill=color, width=w)
        d.line([n // 2, n * 3 // 5, n * 7 // 10, n * 3 // 5], fill=color, width=w)
    return img.resize((size, size), Image.LANCZOS)


def photo(image: Image.Image, master: tk.Misc) -> ImageTk.PhotoImage:
    return ImageTk.PhotoImage(image, master=master)


# ---------- remembered window state ----------

@dataclass
class UiState:
    geometry: str = ""        # "WxH+X+Y" of the main window
    zoomed: bool = False
    list_width: int = 0       # pixels of the file list pane, 0 = default
    console_height: int = 0   # pixels of the console drawer, 0 = default
    theme: str = THEME_SYSTEM

    FILENAME = "ui.json"

    @classmethod
    def load(cls, config_dir: str) -> "UiState":
        state = cls()
        try:
            with open(os.path.join(config_dir, cls.FILENAME)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return state
        if isinstance(data, dict):
            for key, default in asdict(cls()).items():
                if isinstance(data.get(key), type(default)):
                    setattr(state, key, data[key])
        if state.theme not in (THEME_SYSTEM, THEME_LIGHT, THEME_DARK):
            state.theme = THEME_SYSTEM
        return state

    def save(self, config_dir: str):
        """Write the state (raises OSError)."""
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, self.FILENAME), "w") as f:
            json.dump(asdict(self), f, indent=2)


def fit_geometry(geometry: str, screen_w: int, screen_h: int, min_w: int, min_h: int) -> Optional[str]:
    """A remembered "WxH+X+Y" adjusted to the current screen (it may be smaller now,
    or the window was on a monitor that is gone). None if it cannot be parsed."""
    match = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geometry.strip())
    if not match:
        return None
    w, h, x, y = (int(v) for v in match.groups())
    w = max(min_w, min(w, screen_w))
    h = max(min_h, min(h, screen_h))
    x = max(0, min(x, screen_w - w))
    y = max(0, min(y, screen_h - h))
    return f"{w}x{h}+{x}+{y}"


def palette(theme: str) -> Dict[str, str]:
    return PALETTES[THEME_DARK if theme == THEME_DARK else THEME_LIGHT]


