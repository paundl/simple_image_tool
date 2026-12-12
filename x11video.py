"""Smooth videos inside the Flet window on Linux/X11.

Flet's own video player cannot use the GPU under GTK on X11 (no EGL context): it falls back to
software rendering, which stutters. Instead, like the Tk app, we let libmpv render straight into an
X window: a child window of the app's top-level window, placed exactly over the preview area. The
child window is drawn above Flutter's content, so it has to be hidden while a dialog or a menu is open.

Only plain libX11 calls through ctypes: no extra package needed.
"""
import ctypes
import ctypes.util
import os
from typing import Optional, Tuple

_xlib = None


def _lib():
    global _xlib
    if _xlib is None:
        name = ctypes.util.find_library("X11")
        if not name:
            raise OSError("libX11 not found")
        x = ctypes.CDLL(name)
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XDefaultRootWindow.restype = ctypes.c_ulong
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
                                 ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                 ctypes.POINTER(ctypes.c_uint)]
        x.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
        x.XFree.argtypes = [ctypes.c_void_p]
        x.XCreateSimpleWindow.restype = ctypes.c_ulong
        x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong,
                                          ctypes.c_ulong]
        for fn in ("XMapRaised", "XUnmapWindow", "XDestroyWindow"):
            getattr(x, fn).argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XMoveResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_uint, ctypes.c_uint]
        x.XFlush.argtypes = [ctypes.c_void_p]
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        _xlib = x
    return _xlib


def available() -> bool:
    """X11 session with libX11 (Wayland-only sessions and Windows use Flet's own player)."""
    if os.name == "nt" or not os.environ.get("DISPLAY"):
        return False
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        return False  # the Flet client would run as a native Wayland window
    try:
        _lib()
        return True
    except OSError:
        return False


class Display:
    """One connection to the X server, used only from the event-loop thread."""

    def __init__(self):
        self.x = _lib()
        self.dpy = self.x.XOpenDisplay(None)
        if not self.dpy:
            raise OSError("cannot open the X display")

    def find_window(self, title: str) -> Optional[int]:
        """The top-level window whose WM_NAME is exactly `title` (search the whole tree)."""
        x, dpy = self.x, self.dpy
        stack = [x.XDefaultRootWindow(dpy)]
        wanted = title.encode()
        while stack:
            win = stack.pop()
            name = ctypes.c_char_p()
            if x.XFetchName(dpy, win, ctypes.byref(name)) and name.value is not None:
                found = name.value == wanted
                x.XFree(name)
                if found:
                    return win
            root, parent = ctypes.c_ulong(), ctypes.c_ulong()
            children, count = ctypes.POINTER(ctypes.c_ulong)(), ctypes.c_uint()
            if x.XQueryTree(dpy, win, ctypes.byref(root), ctypes.byref(parent), ctypes.byref(children),
                            ctypes.byref(count)):
                stack.extend(children[i] for i in range(count.value))
                if children:
                    x.XFree(children)
        return None

    def close(self):
        if self.dpy:
            self.x.XCloseDisplay(self.dpy)
            self.dpy = None


class Surface:
    """A child window of `parent` for mpv to render into; hidden until placed."""

    def __init__(self, display: Display, parent: int, background: int = 0x16161a):
        self.d = display
        self.xid = display.x.XCreateSimpleWindow(display.dpy, parent, 0, 0, 1, 1, 0, background, background)
        self.rect: Optional[Tuple[int, int, int, int]] = None
        self.shown = False
        display.x.XSync(display.dpy, 0)

    def place(self, x: int, y: int, w: int, h: int):
        x_, dpy = self.d.x, self.d.dpy
        if w < 2 or h < 2:
            self.hide()
            return
        if (x, y, w, h) != self.rect:
            x_.XMoveResizeWindow(dpy, self.xid, x, y, w, h)
            self.rect = (x, y, w, h)
        if not self.shown:
            x_.XMapRaised(dpy, self.xid)
            self.shown = True
        x_.XFlush(dpy)

    def hide(self):
        if self.shown:
            self.d.x.XUnmapWindow(self.d.dpy, self.xid)
            self.d.x.XFlush(self.d.dpy)
            self.shown = False

    def destroy(self):
        if self.xid:
            self.d.x.XDestroyWindow(self.d.dpy, self.xid)
            self.d.x.XFlush(self.d.dpy)
            self.xid = 0
