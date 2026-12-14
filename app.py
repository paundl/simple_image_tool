"""Image Tool with a Flet (Flutter) interface. All logic lives in core.Session; this file only
renders its state and forwards clicks and keys.

Run: python app.py
"""
import asyncio
import time

STARTED = time.perf_counter()   # for "Window ready after …" in the console
import ctypes.util
import glob
import os
import sys
import threading
from collections import OrderedDict
from typing import Callable, Dict, List, Optional

# videos need the full desktop client (it includes the video player)
os.environ.setdefault("FLET_DESKTOP_FLAVOR", "full")

# The Linux executable (PyInstaller) points LD_LIBRARY_PATH at its own bundled libraries. Programs we
# start inherit it: the Flet client (built for the user's distribution) would then load the bundled,
# older libstdc++ and fail ("GLIBCXX_3.4.32 not found"); so would xdg-open. Give them the original value.
# This process keeps its libraries: the loader read LD_LIBRARY_PATH when it started.
if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
    if "LD_LIBRARY_PATH_ORIG" in os.environ:
        os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
    else:
        os.environ.pop("LD_LIBRARY_PATH", None)

import flet as ft  # noqa: E402

try:
    import flet_video as fv
except ImportError:  # images still work without it
    fv = None

# In the Linux executable, make python-mpv load the libmpv bundled with it. Otherwise
# find_library picks the system libmpv, whose dependencies clash with the bundled libs.
if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
    _bundled_mpv = sorted(glob.glob(os.path.join(getattr(sys, "_MEIPASS", ""), "libmpv.so*")))
    if _bundled_mpv:
        _find_library = ctypes.util.find_library
        ctypes.util.find_library = lambda name: _bundled_mpv[0] if name == "mpv" else _find_library(name)

try:  # libmpv with GPU output: videos in X child windows (x11video) or in a separate window
    import mpv
except (ImportError, OSError):
    mpv = None

import x11video  # noqa: E402

import core  # noqa: E402
import fileops  # noqa: E402
import library  # noqa: E402

APP_TITLE = "Image Tool"
# assets: next to this file, or unpacked to sys._MEIPASS in the executable
ASSETS_DIR = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets")
SEED = ft.Colors.INDIGO
PREVIEW_BG = "#16161a"          # the preview always sits on a neutral dark background
PREVIEW_FG = "#e6e6ea"
PREVIEW_MUTED = "#a0a0aa"
TAG_COLORS = {core.TAG_OUTTAKE: "#3b78e7", core.TAG_DELETE: "#d93a3a"}
ORANGE = "#ff9f1c"              # files already in the library
ROW_HEIGHT = 28
SLOW_PREVIEW = 1.0              # seconds: a preview taking longer is noted in the console
PREVIEW_CACHE = 12
CONSOLE_LINES = 500             # the console shows the last 500 messages
PREVIEW_SIDES = (1280, 1920, core.PREVIEW_MAX)   # preview sizes (longest side, physical pixels)
MIN_W, MIN_H = 860, 560
HANDLE_W = 6                    # the drag handle between list and preview
PANE_TITLE_H, PANE_CAPTION_H = 18, 30   # fixed, so the compare video rectangles can be computed


def name_color(tag: str) -> Optional[str]:
    return {core.TAG_OUTTAKE: ft.Colors.BLUE_400, core.TAG_DELETE: ft.Colors.RED_400}.get(tag)


def key_hint(text: str) -> ft.Control:
    """A small keycap next to a button label."""
    return ft.Container(ft.Text(text, size=11, weight=ft.FontWeight.W_600),
                        padding=ft.Padding.symmetric(horizontal=4, vertical=0), border_radius=4,
                        border=ft.Border.all(1, ft.Colors.with_opacity(0.4, ft.Colors.ON_SURFACE)))


class ImageToolApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.loop = asyncio.get_running_loop()
        self.dirty = set()
        self.session = core.Session(runner=self.run_in_background, notify=self.notify)
        self.previews: "OrderedDict[tuple, tuple]" = OrderedDict()   # (path, turn, mtime) -> (bytes, size)
        self._preview_gen = 0
        self._shown_resolution = ""
        self.search_focused = False
        self.rows: List[ft.Container] = []
        self._row_index: Dict[str, int] = {}
        self._scroll = (0.0, 600.0)  # list scroll position and height
        self.video: Optional[ft.Control] = None
        self.videos: List[ft.Control] = []
        self._compare_video_for: Optional[str] = None   # the file whose compare panes hold videos
        self.player = None                               # the "Play in window" mpv player
        self.native: Optional[NativeVideo] = None        # mpv inside the window (Linux/X11)
        self.native_mode: Optional[str] = None           # None, "single" or "compare"
        self.native_active: List = []                    # the playing mpv players, the lead first
        self.menu_open = False
        self._geo = {"header": 0.0, "toolbar": 0.0, "area": (0.0, 0.0)}
        self._seeking = False
        self._preview_side = 0
        self._log_shown = (0, None)  # console: how many messages are shown, and the first one
        self.library_dialog: Optional["LibraryDialog"] = None

    # ---------- plumbing ----------

    def notify(self, *what: str):
        """core asks for a re-render; "release" (files are about to move) closes the player at once."""
        self.dirty.update(what)
        if "release" in what and getattr(self, "native", None) is not None:
            self.native.stop()
        if "release" in what and getattr(self, "player", None) is not None:
            player, self.player = self.player, None
            try:
                player.terminate()
            except Exception:
                pass

    def run_in_background(self, work: Callable, done: Callable, error: Callable):
        """core's runner: work() in a thread, done/error back on the event loop, then render."""
        def target():
            try:
                result = work()
                callback = lambda: done(result)  # noqa: E731
            except Exception as exc:
                callback = lambda exc=exc: error(exc)  # noqa: E731
            asyncio.run_coroutine_threadsafe(self._deliver(callback), self.loop)
        threading.Thread(target=target, daemon=True).start()

    async def _deliver(self, callback: Callable):
        callback()
        self.refresh()

    def act(self, fn: Callable, *args, refocus: bool = True):
        """A click handler that calls fn, renders the changes and gives the keys back to the list."""
        async def handler(e=None):
            result = fn(*args)
            if asyncio.iscoroutine(result):
                await result
            self.refresh()
            if refocus:
                await self.focus_keys()
        return handler

    async def focus_keys(self):
        """Keep the keyboard focus away from buttons: Space must not click the last button."""
        try:
            await self.key_sink.focus()
        except Exception:
            pass

    def refresh(self):
        """Render what changed in the session, then send it to the client."""
        dirty = set(self.dirty)
        self.dirty.clear()
        if "workspace" in dirty:
            self.show_screen()
            dirty |= {"list", "selection", "library", "log"}
        if "release" in dirty:
            self.stop_videos()
            self.close_player()
        if "list" in dirty:
            self.render_list()
        if "selection" in dirty or "compare" in dirty:
            self.render_selection(full="selection" in dirty)
        if "library" in dirty:
            self.render_library()
            if self.library_dialog is not None:
                self.library_dialog.refresh()
        if "log" in dirty:
            self.render_log()
        if dirty & {"list", "selection", "workspace"}:
            self.render_counts()
        self.page.update()
        if self.dirty:  # rendering asked for more (e.g. a filter changed the selection)
            self.refresh()
        else:
            self.sync_native()

    def dialog_open(self) -> bool:
        dialogs = getattr(self.page, "_dialogs", None)
        return bool(dialogs and any(getattr(d, "open", False) for d in dialogs.controls))

    # ---------- building ----------

    def build(self):
        page, s = self.page, self.session
        page.title = APP_TITLE
        page.padding = 0
        page.spacing = 0
        page.theme = ft.Theme(color_scheme_seed=SEED, visual_density=ft.VisualDensity.COMPACT)
        page.dark_theme = ft.Theme(color_scheme_seed=SEED, visual_density=ft.VisualDensity.COMPACT)
        page.theme_mode = {"light": ft.ThemeMode.LIGHT, "dark": ft.ThemeMode.DARK}.get(
            s.window.theme, ft.ThemeMode.SYSTEM)
        w = s.window
        page.window.min_width, page.window.min_height = MIN_W, MIN_H
        if w.width and w.height:
            page.window.width, page.window.height = max(w.width, MIN_W), max(w.height, MIN_H)
        else:
            page.window.width, page.window.height = 1400, 900
        if w.left is not None and w.top is not None:
            page.window.left, page.window.top = max(w.left, 0), max(w.top, 0)
        page.window.maximized = w.maximized
        page.window.icon = os.path.join(ASSETS_DIR, "icon.ico" if os.name == "nt" else "icon.png")
        page.window.prevent_close = True
        page.window.on_event = self.on_window_event
        page.on_keyboard_event = self.on_key
        self.file_picker = ft.FilePicker()
        self.clipboard = ft.Clipboard()
        page.services.extend([self.file_picker, self.clipboard])

        # an invisible, read-only field that holds the keyboard focus (see focus_keys)
        self.key_sink = ft.TextField(read_only=True, width=1, height=1, border=ft.NoInputBorder(),
                                     on_focus=lambda e: None)
        self.workspace_screen = self.build_workspace_screen()
        self.browser = self.build_browser()
        page.add(ft.Stack([ft.Container(self.key_sink, opacity=0, width=1, height=1),
                           self.workspace_screen, self.browser], expand=True))
        self.dirty.update({"workspace"})
        self.refresh()
        page.run_task(self.focus_keys)
        page.run_task(self.watch_library)
        page.run_task(self.init_native_video)
        s.check_library()  # in the background: never delays the start
        self.refresh()

    def build_workspace_screen(self) -> ft.Control:
        self.ws_list = ft.ListView(spacing=0, expand=True, padding=ft.Padding.symmetric(vertical=2))
        return ft.Container(
            ft.Column([
                ft.Row([ft.Icon(ft.Icons.PHOTO_LIBRARY_OUTLINED, size=32, color=ft.Colors.PRIMARY),
                        ft.Column([ft.Text(APP_TITLE, size=22, weight=ft.FontWeight.BOLD),
                                   ft.Text("Cull a folder of photos and videos: tag outtakes and files to "
                                           "delete, then move them away – hash-verified.",
                                           color=ft.Colors.ON_SURFACE_VARIANT)], spacing=2, expand=True),
                        self.header_menus()]),
                ft.Container(height=4),
                ft.Row([ft.Text("Workspaces", size=16, weight=ft.FontWeight.W_600, expand=True),
                        ft.FilledButton("Add folder…", icon=ft.Icons.CREATE_NEW_FOLDER_OUTLINED,
                                        on_click=self.act(self.add_folder))]),
                ft.Card(ft.Container(self.ws_list, padding=4), expand=True, margin=0),
            ], expand=True),
            padding=ft.Padding.symmetric(horizontal=20, vertical=12), expand=True)

    def header_menus(self) -> ft.Control:
        """Help and Settings at the right end of the window (Settings last)."""
        s = self.session
        theme_items = [ft.PopupMenuItem(content=label, checked=s.window.theme == value,
                                        on_click=self.act(self.set_theme, value), data=value)
                       for value, label in (("system", "Theme: follow the system"), ("light", "Theme: light"),
                                            ("dark", "Theme: dark"))]
        help_menu = ft.PopupMenuButton(
            icon=ft.Icons.HELP_OUTLINE, tooltip="Help", **self.menu_events(),
            items=[ft.PopupMenuItem(content="Keyboard shortcuts  (? / F1)", icon=ft.Icons.KEYBOARD_OUTLINED,
                                    on_click=self.act(self.show_shortcuts, refocus=False)),
                   ft.PopupMenuItem(content="Console  (F12)", icon=ft.Icons.TERMINAL,
                                    on_click=self.act(self.toggle_console))])
        settings_menu = ft.PopupMenuButton(
            icon=ft.Icons.SETTINGS_OUTLINED, tooltip="Settings", **self.menu_events(),
            items=[ft.PopupMenuItem(content="Library…", icon=ft.Icons.LIBRARY_BOOKS_OUTLINED,
                                    on_click=self.act(self.open_library_settings, refocus=False)),
                   ft.PopupMenuItem(), *theme_items])
        if not hasattr(self, "theme_menus"):
            self.theme_menus = []
        self.theme_menus.append(theme_items)
        return ft.Row([help_menu, settings_menu], spacing=0)

    def build_browser(self) -> ft.Control:
        s = self.session
        # header: back to workspaces, folder, search, filter, menus
        self.folder_title = ft.Text("", size=15, weight=ft.FontWeight.W_600, no_wrap=True)
        self.folder_path = ft.Text("", size=11, color=ft.Colors.ON_SURFACE_VARIANT, no_wrap=True,
                                   overflow=ft.TextOverflow.ELLIPSIS)
        self.search_field = ft.TextField(
            hint_text="Search  (Ctrl+F)", prefix_icon=ft.Icons.SEARCH, dense=True, width=220,
            border=ft.OutlineInputBorder(border_radius=20),
            content_padding=ft.Padding.symmetric(horizontal=8, vertical=4), text_size=13, height=32,
            on_change=self.on_search, on_focus=self.on_search_focus, on_blur=self.on_search_blur,
            on_submit=self.act(lambda: None))
        self.filter_buttons = ft.SegmentedButton(
            segments=[ft.Segment(value=v, label=label) for v, label in core.FILTERS],
            selected=["all"], show_selected_icon=False, on_change=self.on_filter,
            tooltip="Filter by library (needs the duplicate check)")
        more = ft.PopupMenuButton(icon=ft.Icons.MORE_VERT, tooltip="More actions", **self.menu_events(), items=[
            ft.PopupMenuItem(content="Move outtakes only", icon=ft.Icons.DRIVE_FILE_MOVE_OUTLINE,
                             on_click=self.act(s.move_outtakes)),
            ft.PopupMenuItem(content="Move RAW files to folder RAW", icon=ft.Icons.CAMERA_OUTLINED,
                             on_click=self.act(self.move_raw, refocus=False)),
            ft.PopupMenuItem(),
            ft.PopupMenuItem(content="Tag duplicates (already in library) to delete",
                             icon=ft.Icons.LIBRARY_ADD_CHECK_OUTLINED,
                             on_click=self.act(s.tag_duplicates_for_delete)),
            ft.PopupMenuItem(content="Remove all tags", icon=ft.Icons.LABEL_OFF_OUTLINED,
                             on_click=self.act(self.remove_all_tags, refocus=False)),
            ft.PopupMenuItem(),
            ft.PopupMenuItem(content="Workspaces…", icon=ft.Icons.GRID_VIEW,
                             on_click=self.act(self.back_to_workspaces)),
        ])
        header = ft.Container(on_size_change=self.on_geometry("header"), content=ft.Row([
            ft.IconButton(ft.Icons.ARROW_BACK, tooltip="Workspaces", on_click=self.act(self.back_to_workspaces)),
            ft.Column([self.folder_title, self.folder_path], spacing=0, expand=True),
            self.search_field, self.filter_buttons, more, self.header_menus(),
        ], spacing=6), padding=ft.Padding(left=2, top=2, right=4, bottom=0))

        # toolbar: the main actions, the key on each button
        self.compare_button = ft.OutlinedButton(
            content=ft.Row([ft.Text("Compare"), key_hint("C")], spacing=6, tight=True),
            icon=ft.Icons.COMPARE, on_click=self.act(s.toggle_compare))
        self.window_button = ft.OutlinedButton(
            content=ft.Row([ft.Text("Play in window"), key_hint("Enter")], spacing=6, tight=True),
            icon=ft.Icons.OPEN_IN_NEW, visible=False, on_click=self.act(self.play_in_window),
            tooltip="Smooth playback in a separate player window (Q or Esc closes it)")
        self.console_button = ft.TextButton("Console", icon=ft.Icons.TERMINAL, tooltip="Show console (F12)",
                                            on_click=self.act(self.toggle_console))
        toolbar = ft.Container(on_size_change=self.on_geometry("toolbar"), content=ft.Row([
            ft.FilledTonalButton(content=ft.Row([ft.Text("Outtake"), key_hint("1")], spacing=6,
                                                tight=True),
                                 icon=ft.Icons.THUMB_DOWN_OUTLINED, tooltip="Tag as outtake – moved to OUTTAKES",
                                 on_click=self.act(s.toggle_tag, core.TAG_OUTTAKE)),
            ft.FilledTonalButton(content=ft.Row([ft.Text("Delete"), key_hint("2")], spacing=6,
                                                tight=True),
                                 icon=ft.Icons.DELETE_OUTLINE, tooltip="Tag to delete – moved to DELETE",
                                 on_click=self.act(s.toggle_tag, core.TAG_DELETE)),
            ft.IconButton(ft.Icons.ROTATE_LEFT, tooltip="Rotate left (Shift+R) – view only",
                          on_click=self.act(s.rotate, -90)),
            ft.IconButton(ft.Icons.ROTATE_RIGHT, tooltip="Rotate right (R) – view only",
                          on_click=self.act(s.rotate, 90)),
            ft.VerticalDivider(width=8),
            ft.FilledButton("Move tagged", icon=ft.Icons.DRIVE_FILE_MOVE,
                            tooltip="Move all tagged files to OUTTAKES / DELETE, hash-verified",
                            on_click=self.act(s.move_files)),
            self.compare_button,
            self.window_button,
            ft.Container(expand=True),
            ft.TextButton("Open folder", icon=ft.Icons.FOLDER_OPEN, tooltip="Show this folder in the file manager",
                          on_click=self.act(self.open_in_file_manager)),
            self.console_button,
        ], spacing=4), padding=ft.Padding(left=6, top=0, right=4, bottom=4))

        # list | drag handle | preview
        self.file_list = ft.ListView(item_extent=ROW_HEIGHT, expand=True, on_scroll=self.on_list_scroll,
                                     padding=ft.Padding.symmetric(horizontal=4, vertical=0))
        self.list_pane = ft.Container(self.file_list, width=s.window.list_width)
        handle = ft.GestureDetector(
            content=ft.Container(ft.Container(width=2, bgcolor=ft.Colors.OUTLINE_VARIANT,
                                              border_radius=1), width=HANDLE_W, alignment=ft.Alignment.CENTER),
            mouse_cursor=ft.MouseCursor.RESIZE_LEFT_RIGHT, drag_interval=20,
            on_horizontal_drag_update=self.on_drag_handle, on_horizontal_drag_end=self.on_drag_end)
        self.preview_area = ft.Container(expand=True, on_size_change=self.on_geometry("area"))
        self.caption = ft.Text("", color=PREVIEW_FG, size=12, selectable=True)
        # play/pause, position and time for the videos drawn by mpv (the Flet player has its own)
        self.play_button = ft.IconButton(ft.Icons.PAUSE, icon_color=PREVIEW_FG, icon_size=20,
                                         tooltip="Play / pause (Space)", on_click=self.act(self.toggle_pause))
        self.seek_slider = ft.Slider(min=0, max=1, value=0, expand=True, on_change_start=self.on_seek_start,
                                     on_change_end=self.on_seek_end)
        self.time_text = ft.Text("--:-- / --:--", color=PREVIEW_FG, size=12)
        self.video_bar = ft.Container(ft.Row([self.play_button, self.seek_slider, self.time_text], spacing=4,
                                             height=32), padding=ft.Padding(left=4, top=0, right=10, bottom=0),
                                      visible=False)
        preview = ft.Container(
            ft.Column([self.preview_area, self.video_bar,
                       ft.Container(self.caption, padding=ft.Padding.symmetric(horizontal=8, vertical=3))],
                      spacing=0, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor=PREVIEW_BG, border_radius=6, expand=True, margin=ft.Margin(0, 0, 4, 4),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS)
        body = ft.Row([self.list_pane, handle, preview], spacing=0, expand=True,
                      vertical_alignment=ft.CrossAxisAlignment.STRETCH)

        # console drawer
        self.console_list = ft.ListView(expand=True, auto_scroll=True, spacing=2,
                                        padding=ft.Padding.symmetric(horizontal=8, vertical=4))
        self.console_panel = ft.Container(ft.Column([
            ft.Row([ft.Icon(ft.Icons.TERMINAL, size=16), ft.Text("Console", weight=ft.FontWeight.W_600, size=13),
                    ft.Container(expand=True),
                    ft.TextButton("Clear", icon=ft.Icons.CLEAR_ALL, on_click=self.act(self.clear_console)),
                    ft.TextButton("Copy", icon=ft.Icons.COPY, on_click=self.act(self.copy_console)),
                    ft.IconButton(ft.Icons.CLOSE, tooltip="Hide (F12)", on_click=self.act(self.toggle_console))],
                   height=28),
            ft.Container(self.console_list, bgcolor="#1e1e1e", border_radius=6, expand=True),
        ], spacing=2), height=s.window.console_height, visible=False,
            padding=ft.Padding(left=4, top=0, right=4, bottom=4))

        # status bar
        self.counts_text = ft.Text("", size=12)
        self.library_text = ft.Text("", size=12)
        self.library_status = ft.Container(self.library_text, tooltip="")
        self.retry_button = ft.TextButton("Check again", on_click=self.act(s.check_library), visible=False,
                                          style=ft.ButtonStyle(padding=ft.Padding.symmetric(horizontal=8)))
        self.last_message = ft.Text("", size=12, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS)
        status = ft.Container(ft.Row([
            self.counts_text, ft.VerticalDivider(width=12), self.library_status, self.retry_button,
            ft.Container(ft.GestureDetector(self.last_message, on_tap=self.act(self.show_console),
                                            mouse_cursor=ft.MouseCursor.CLICK),
                         expand=True, alignment=ft.Alignment.CENTER_RIGHT, tooltip="Click to open the console"),
        ], height=20, spacing=4), bgcolor=ft.Colors.SURFACE_CONTAINER,
            padding=ft.Padding.symmetric(horizontal=8, vertical=1))

        return ft.Column([header, toolbar, body, self.console_panel, status], spacing=0, expand=True,
                         visible=False)

    # ---------- screens ----------

    def show_screen(self):
        s = self.session
        on_browser = bool(s.folder)
        self.browser.visible = on_browser
        self.workspace_screen.visible = not on_browser
        if on_browser:
            self.page.title = f"{APP_TITLE} – {s.folder}"
            self.folder_title.value = os.path.basename(s.folder) or s.folder
            self.folder_path.value = s.folder
            self.search_field.value = ""
            self.filter_buttons.selected = ["all"]
        else:
            self.page.title = f"{APP_TITLE} – Workspaces"
            self.stop_videos()
            self.render_workspaces()

    def render_workspaces(self):
        s = self.session
        tiles = []
        for folder in s.workspaces.folders:
            exists = os.path.isdir(folder)
            tiles.append(ft.ListTile(
                leading=ft.Icon(ft.Icons.FOLDER if exists else ft.Icons.FOLDER_OFF_OUTLINED,
                                color=ft.Colors.PRIMARY if exists else ft.Colors.ERROR),
                title=ft.Text(os.path.basename(folder) or folder, weight=ft.FontWeight.W_500,
                              color=None if exists else ft.Colors.ON_SURFACE_VARIANT),
                subtitle=ft.Text(folder if exists else f"{folder} – not found", no_wrap=True,
                                 overflow=ft.TextOverflow.ELLIPSIS),
                trailing=ft.IconButton(ft.Icons.CLOSE, tooltip="Remove from list (the folder is not touched)",
                                       on_click=self.act(self.remove_workspace, folder)),
                on_click=self.act(self.open_workspace, folder), shape=ft.RoundedRectangleBorder(radius=8),
                dense=True))  # not disabled when missing: the ✕ must still work
        if not tiles:
            tiles = [ft.Container(ft.Text("No workspaces yet – click “Add folder…” to choose one.",
                                          color=ft.Colors.ON_SURFACE_VARIANT), padding=16)]
        self.ws_list.controls = tiles

    def open_workspace(self, folder: str):
        if not os.path.isdir(folder):
            self.session.log(f"The folder no longer exists: {folder}", "warning")
            self.render_workspaces()  # it may also have come back (e.g. a share mounted again)
            return
        self.stop_videos()
        self.previews.clear()
        self.session.open_workspace(folder)

    def remove_workspace(self, folder: str):
        try:
            self.session.workspaces.remove(folder)
        except OSError as e:
            self.session.log(f"Could not save the workspace list: {e}", "error")
        self.render_workspaces()

    async def add_folder(self):
        folder = await self.file_picker.get_directory_path(dialog_title="Choose a folder with photos")
        if folder:
            self.open_workspace(folder)

    def back_to_workspaces(self):
        self.session.close_workspace()

    # ---------- the file list ----------

    def render_list(self):
        s = self.session
        if [r.data for r in self.rows] != s.filenames:
            self.rows = [self._make_row(i, name) for i, name in enumerate(s.filenames)]
            self._row_index = {name: i for i, name in enumerate(s.filenames)}
            self.file_list.controls = self.rows
        for i, name in enumerate(s.filenames):
            self._style_row(self.rows[i], name, i == s.index)
        self.filter_buttons.disabled = not s.statuses
        if not s.statuses:
            self.filter_buttons.selected = ["all"]

    def _make_row(self, index: int, name: str) -> ft.Container:
        chip = ft.Container(width=56, alignment=ft.Alignment.CENTER)
        marker = ft.Text("", width=12, text_align=ft.TextAlign.CENTER, weight=ft.FontWeight.BOLD,
                         color=ORANGE)
        text = ft.Text(name, size=13, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS, expand=True)
        icon = ft.Icon(ft.Icons.MOVIE_OUTLINED if core.is_video(name) else
                       ft.Icons.RAW_ON if fileops.is_raw(name) else ft.Icons.IMAGE_OUTLINED,
                       size=16, color=ft.Colors.ON_SURFACE_VARIANT)
        return ft.Container(ft.Row([chip, marker, icon, text], spacing=4), data=name, height=ROW_HEIGHT - 2,
                            border_radius=5, padding=ft.Padding.symmetric(horizontal=4),
                            on_click=self._row_click(name))

    def _row_click(self, name: str):
        async def handler(e):
            s = self.session
            if name in s.filenames:
                index = s.filenames.index(name)
                s.select(index, previous=index - 1 if index > s.index else index + 1)
            self.refresh()
            await self.focus_keys()
        return handler

    def _style_row(self, row: ft.Container, name: str, selected: bool):
        s = self.session
        chip_box, marker, _, text = row.content.controls
        tag = s.chip(name)
        chip_box.content = ft.Container(
            ft.Text(core.TAG_LABELS[tag], size=10, color=ft.Colors.WHITE, weight=ft.FontWeight.W_600),
            bgcolor=TAG_COLORS[tag], border_radius=8, alignment=ft.Alignment.CENTER, height=16) if tag else None
        status = s.statuses.get(name)
        marker.value = core.DUP_MARKERS.get(status, "")
        tagged = bool(s.tags.get(name))
        text.weight = ft.FontWeight.BOLD if tagged else ft.FontWeight.NORMAL
        text.color = name_color(tag)
        other = [t for t in s.tags.get(name, []) if t not in core.TAG_LABELS]
        text.value = name + (f"  [{', '.join(other)}]" if other else "")
        if selected:
            row.bgcolor = ft.Colors.SECONDARY_CONTAINER
        elif status == fileops.DUP:
            row.bgcolor = ft.Colors.with_opacity(0.30, ORANGE)
        elif status == fileops.PARTIAL:
            row.bgcolor = ft.Colors.with_opacity(0.14, ORANGE)
        else:
            row.bgcolor = None

    def on_list_scroll(self, e: ft.OnScrollEvent):
        self._scroll = (e.pixels, e.viewport_dimension)

    async def scroll_to_selection(self):
        index = self.session.index
        if index < 0:
            return
        top, height = self._scroll
        y = index * ROW_HEIGHT
        if y < top:
            await self.file_list.scroll_to(offset=y)
        elif y + ROW_HEIGHT > top + height:
            await self.file_list.scroll_to(offset=y + ROW_HEIGHT - height)

    def on_drag_handle(self, e):
        width = (self.list_pane.width or 360) + (e.primary_delta or 0)
        self.list_pane.width = max(220, min(width, (self.page.width or 1400) - 400))
        self.list_pane.update()
        self.sync_native()

    def on_drag_end(self, e):
        self.session.window.list_width = int(self.list_pane.width)
        self.session.save_window()

    async def on_search(self, e):
        self.session.set_search(self.search_field.value or "")
        self.refresh()

    def on_search_focus(self, e):
        self.search_focused = True

    def on_search_blur(self, e):
        self.search_focused = False

    async def on_filter(self, e):
        selected = self.filter_buttons.selected or ["all"]
        self.session.set_filter(selected[0])
        self.refresh()
        await self.focus_keys()

    # ---------- the preview ----------

    def render_selection(self, full: bool = True):
        s = self.session
        for i, row in enumerate(self.rows):
            selected = i == s.index
            if selected != (row.bgcolor == ft.Colors.SECONDARY_CONTAINER):
                self._style_row(row, row.data, selected)
        name = s.selected
        if name is None:
            self.window_button.visible = False
            self.stop_videos()
            hint = ("Only RAW files here – no preview." if s.filenames else
                    "No files match the search or filter." if s.all_files else "")
            self.show_empty(hint)
            return
        self.page.run_task(self.scroll_to_selection)
        self.window_button.visible = core.is_video(name) and mpv is not None and self.native is None
        if s.compare is not None:
            self.show_compare(full)
        elif core.is_video(name):
            if full or not (self.video or self.native_mode == "single"):
                self.show_video(os.path.join(s.folder, name))
            self.render_caption(name)
        else:
            self.stop_videos()
            self.show_image(name)

    def show_empty(self, hint: str = ""):
        self.caption.value = ""
        self.preview_area.content = ft.Column([
            ft.Icon(ft.Icons.PHOTO_OUTLINED, size=64, color=PREVIEW_MUTED),
            ft.Text(hint or "Select a file on the left to preview it.", size=16, color=PREVIEW_FG),
            ft.Text("Tag with 1 (outtake) or 2 (delete), then “Move tagged files”.\n"
                    "Press ? for all keyboard shortcuts.", color=PREVIEW_MUTED,
                    text_align=ft.TextAlign.CENTER),
        ], alignment=ft.MainAxisAlignment.CENTER, horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10)

    def render_caption(self, name: str, resolution: str = ""):
        s = self.session
        lines = [s.file_line(name, resolution), s.rotation_text(name), s.duplicate_text(name)]
        self.caption.value = "\n".join(line for line in lines if line)

    def preview_side(self) -> int:
        """How large previews are made: as large as the preview area on screen, in steps (a
        6000 px photo decodes 2-4x faster at 1280 or 1920 px than at full size)."""
        media = self.page.media
        dpr = media.device_pixel_ratio if media and media.device_pixel_ratio else 1.0
        need = max(self._geo["area"]) * dpr
        if not need:
            return 1920  # not measured yet
        return next((side for side in PREVIEW_SIDES if need <= side), PREVIEW_SIDES[-1])

    def _preview_key(self, path: str) -> tuple:
        """(path, turn, mtime, size): the decoded preview to reuse."""
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        return path, self.session.rotations.get(os.path.basename(path), 0), mtime, self.preview_side()

    def show_image(self, name: str):
        s = self.session
        path = os.path.join(s.folder, name)
        key = self._preview_key(path)
        cached = self.previews.get(key)
        if cached is not None:
            self.previews.move_to_end(key)
            self._show_preview_bytes(name, *cached)
            self._preload(name)
            return
        self._preview_gen += 1
        gen = self._preview_gen
        self.render_caption(name)
        if not isinstance(self.preview_area.content, ft.Image):
            self.preview_area.content = ft.ProgressRing(width=32, height=32)
            self.preview_area.alignment = ft.Alignment.CENTER
        degrees, side = key[1], key[3]
        started = time.perf_counter()

        def work():
            result = core.load_preview(path, degrees, side)
            return result, time.perf_counter() - started
        self.run_in_background(work,
                               lambda timed: self._preview_loaded(gen, key, name, *timed, started),
                               lambda error: self._preview_failed(gen, name, error))

    def _preview_loaded(self, gen: int, key: tuple, name: str, result, load_time: float, started: float):
        self._remember_preview(key, result)
        if gen == self._preview_gen and self.session.selected == name and self.session.compare is None:
            self._show_preview_bytes(name, *result)
            self._preload(name)
            total = time.perf_counter() - started
            if total > SLOW_PREVIEW:  # where the time goes, for reports from slow machines
                self.session.log(f"Slow preview: {name} took {total:.1f} s ({load_time:.1f} s reading and "
                                 f"decoding the file, {len(result[0]) // 1024} KB at {key[3]} px).", popup=False)

    def _remember_preview(self, key, result):
        self.previews[key] = result
        while len(self.previews) > PREVIEW_CACHE:
            self.previews.popitem(last=False)

    def _preview_failed(self, gen: int, name: str, error: Exception):
        if gen == self._preview_gen and self.session.selected == name:
            self.preview_area.content = ft.Text(f"Cannot show this file:\n{error}", color=PREVIEW_FG)
            self.preview_area.alignment = ft.Alignment.CENTER

    def _show_preview_bytes(self, name: str, data: bytes, size):
        self.preview_area.content = ft.Image(src=data, fit=ft.BoxFit.CONTAIN, gapless_playback=True,
                                             filter_quality=ft.FilterQuality.HIGH)
        self.preview_area.alignment = ft.Alignment.CENTER
        self.preview_area.padding = 4
        self.render_caption(name, f"{size[0]}x{size[1]}")

    def _preload(self, name: str):
        """Decode the next viewable image ahead of time."""
        s = self.session
        if name not in s.filenames:
            return
        for other in s.filenames[s.filenames.index(name) + 1:]:
            if fileops.is_raw(other):
                continue
            if core.is_video(other):
                return
            path = os.path.join(s.folder, other)
            key = self._preview_key(path)
            if key not in self.previews:
                self.run_in_background(lambda: core.load_preview(path, key[1], key[3]),
                                       lambda result: self._remember_preview(key, result), lambda e: None)
            return

    # ---------- videos ----------
    #
    # Linux/X11: mpv draws straight into X child windows over the preview (NativeVideo), on the GPU.
    # Elsewhere Flet's own player (flet-video) is used.

    async def init_native_video(self):
        if mpv is None or not x11video.available():
            return
        title = self.page.title
        marker = f"imagetool-{os.getpid()}-{id(self)}"
        self.page.title = marker
        self.page.update()
        try:
            display = x11video.Display()
            xid = None
            for _ in range(20):
                await asyncio.sleep(0.1)
                xid = display.find_window(marker)
                if xid:
                    break
            if xid:
                self.native = NativeVideo(display, xid)
            else:
                display.close()
        except Exception as e:
            self.session.log(f"Videos use the built-in player (no X11 window): {e}", "info", popup=False)
        finally:
            if self.page.title == marker:
                self.page.title = title
            self.page.update()
        if self.native is not None:
            self.page.on_media_change = lambda e: self.sync_native()
            self.page.run_task(self.native_ticker)
            if self.session.selected and core.is_video(self.session.selected):
                self.dirty.add("selection")  # a video shown meanwhile moves to mpv
                self.refresh()

    def on_geometry(self, part: str):
        def handler(e):
            if part == "area":
                self._geo["area"] = (e.width, e.height)
                side = self.preview_side()
                grew, self._preview_side = side > self._preview_side > 0, side
                name = self.session.selected
                if grew and name and not core.is_video(name):  # sharper preview for the larger area
                    self.dirty.add("selection")
                    self.refresh()
            else:
                self._geo[part] = e.height
            self.sync_native()
        return handler

    def menu_events(self) -> dict:
        """Menus open above the preview: the mpv windows (always on top) step aside meanwhile."""
        def opened(e):
            self.menu_open = True
            self.sync_native()

        def closed(e):
            self.menu_open = False
            self.sync_native()
        return {"on_open": opened, "on_cancel": closed, "on_select": closed}

    def _native_rects(self) -> Dict[str, tuple]:
        """Where the mpv windows go, in physical pixels."""
        media = self.page.media
        dpr = (media.device_pixel_ratio if media and media.device_pixel_ratio else 1.0)
        x0 = (self.list_pane.width or 0) + HANDLE_W
        y0 = self._geo["header"] + self._geo["toolbar"]
        w, h = self._geo["area"]
        if self.native_mode == "single":
            rects = {"workspace": (x0, y0, w, h)}
        else:  # the compare layout: preview_area padding 4, two panes 4 apart, pane padding 4
            pw, ph = (w - 8 - 4) / 2, h - 8
            rects = {}
            for i, key in enumerate(("workspace", "library")):
                px, py = x0 + 4 + i * (pw + 4), y0 + 4
                rects[key] = (px + 4, py + 4 + PANE_TITLE_H + 2, pw - 8, ph - 8 - PANE_TITLE_H - PANE_CAPTION_H - 4)
        return {k: tuple(int(round(v * dpr)) for v in r) for k, r in rects.items()}

    def sync_native(self):
        """Show the mpv windows over their places, or hide them (other screen, dialog, menu)."""
        if self.native is None:
            return
        show = (self.native_mode is not None and self.browser.visible and not self.menu_open
                and not self.dialog_open())
        rects = self._native_rects() if show else {}
        shown = {key for key, player in self.native.players.items() if player in self.native_active}
        if self.native_mode == "compare" and "library" not in shown:
            rects.pop("library", None)
        try:
            self.native.place({k: v for k, v in rects.items() if k in shown})
        except Exception:
            pass

    async def native_ticker(self):
        """Keep the mpv windows in place (dialogs come and go) and the time display current."""
        while True:
            await asyncio.sleep(0.25)
            if self.native is None:
                return
            self.sync_native()
            if not self.native_active or self._seeking:
                continue
            lead = self.native_active[0]
            try:
                pos, dur, paused = lead.time_pos, lead.duration, lead.pause
            except Exception:
                continue
            self.play_button.icon = ft.Icons.PLAY_ARROW if paused else ft.Icons.PAUSE
            self.seek_slider.max = max(dur or 0, 0.001)
            self.seek_slider.value = min(pos or 0, self.seek_slider.max)
            self.time_text.value = f"{_clock(pos)} / {_clock(dur)}"
            try:
                self.video_bar.update()
            except Exception:
                pass

    def on_seek_start(self, e):
        self._seeking = True

    def on_seek_end(self, e):
        self._seeking = False
        for player in self.native_active:
            try:
                player.seek(float(self.seek_slider.value or 0), "absolute+exact")
            except Exception:
                pass

    def _make_video(self, path: str, muted: bool = False, on_load=None) -> ft.Control:
        if fv is None:
            return ft.Text("Video playback needs the flet-video package.", color=PREVIEW_FG)
        return fv.Video(playlist=[fv.VideoMedia(path)], autoplay=True, muted=muted, expand=True,
                        fill_color=PREVIEW_BG, filter_quality=ft.FilterQuality.MEDIUM, on_load=on_load)

    def show_video(self, path: str):
        self.stop_videos(keep=True)
        self.preview_area.padding = 0
        if self.native is not None:
            player = self.native.player("workspace")
            if not self.native.keep(path):  # leaving compare: the same video plays on
                player.loadfile(path, mute="no", pause="no")
            self.native.loaded = path
            self.native_active = [player]
            self.native_mode = "single"
            self.preview_area.content = None
            self.video_bar.visible = True
            return
        self.video = self._make_video(path)
        self.videos = [self.video] if fv is not None else []
        self.preview_area.content = self.video

    def stop_videos(self, keep: bool = False):
        """Stop playback and release the files (needed before moving them); with keep, the
        workspace video goes on if it is shown again right away (compare on/off)."""
        self.video = None
        self.videos = []
        self._compare_video_for = None
        if self.native is not None:
            if keep:
                self.native.stop("library")
            else:
                self.native.stop()
        self.native_active = []
        self.native_mode = None
        self.video_bar.visible = False
        if isinstance(self.preview_area.content, ft.Control) and self.preview_area.content is not None:
            if fv is not None and (isinstance(self.preview_area.content, fv.Video) or
                                   isinstance(self.preview_area.content, ft.Row)):
                self.preview_area.content = None
        self.sync_native()

    async def _sync_videos(self, e=None):
        """The library copy starts later: restart both together so they run side by side."""
        for video in self.videos:
            try:
                await video.seek(ft.Duration(milliseconds=0))
            except Exception:
                pass

    def play_in_window(self):
        """Play the selected video in a separate mpv window (GPU output: smooth)."""
        s = self.session
        name = s.selected
        if not (name and core.is_video(name)):
            return
        if mpv is None:
            s.log("Play in window needs libmpv and the python-mpv package.", "warning")
            return
        self.close_player()
        self.page.run_task(self._pause_videos)
        try:
            player = mpv.MPV(input_default_bindings=True, input_vo_keyboard=True, osc=True,
                             title=f"{name} – {APP_TITLE}", keep_open="no", force_window="yes")
            player.play(os.path.join(s.folder, name))
            self.player = player
        except Exception as e:
            s.log(f"Could not open the player window: {e}", "error")

    def close_player(self):
        player, self.player = self.player, None
        if player is not None:  # terminate() waits for the player thread: not on the event loop
            threading.Thread(target=player.terminate, daemon=True).start()

    async def _pause_videos(self):
        for player in self.native_active:
            player.pause = True
        for video in self.videos:
            try:
                await video.pause()
            except Exception:
                pass

    async def toggle_pause(self):
        if self.native_active:
            paused = not self.native_active[0].pause
            for player in self.native_active:
                player.pause = paused
            self.play_button.icon = ft.Icons.PLAY_ARROW if paused else ft.Icons.PAUSE
            return
        for video in self.videos:
            try:
                await video.play_or_pause()
            except Exception:
                pass

    async def seek(self, seconds: float):
        if self.native_active:
            try:
                target = max(0.0, (self.native_active[0].time_pos or 0) + seconds)
                for player in self.native_active:
                    player.seek(target, "absolute+exact")
            except Exception:
                pass
            return
        if not self.videos:
            return
        try:
            position = await self.videos[0].get_current_position()
            target = max(0, position.in_milliseconds + int(seconds * 1000))
            for video in self.videos:
                await video.seek(ft.Duration(milliseconds=target))
        except Exception:
            pass

    # ---------- compare ----------

    def show_compare(self, full: bool):
        s = self.session
        c = s.compare
        name = c.filename
        entry = c.entry
        if core.is_video(name):
            if full or self._compare_video_for != name:
                self.stop_videos(keep=True)
                own_path = os.path.join(s.folder, name)
                if self.native is not None:
                    player = self.native.player("workspace")
                    if not self.native.keep(own_path):  # entering compare: the video plays on
                        player.loadfile(own_path, mute="no", pause="no")
                    self.native.loaded = own_path
                    self.native_active = [player]
                    self.native_mode = "compare"
                    self.video_bar.visible = True
                    own = ft.Container()
                else:
                    own = self._make_video(own_path)
                    self.videos = [own] if fv is not None else []
                self._compare_video_for = name
                own_caption, lib_caption = s.compare_captions(name, entry)
                self._compare_panes = (self._pane("This workspace", own, own_caption),
                                       self._pane("Library", ft.ProgressRing(width=32, height=32), lib_caption))
            lib_slot = self._compare_panes[1].content.controls[1]
            if c.library_video and self.native_mode == "compare" and len(self.native_active) == 1:
                lead = self.native_active[0]
                lib = self.native.player("library")
                # start where the workspace video is now, muted: both run in step
                lib.loadfile(c.library_video, start=f"{lead.time_pos or 0:.2f}", mute="yes",
                             pause="yes" if lead.pause else "no")
                self.native_active.append(lib)
                lib_slot.content = None
            elif c.library_video and self.native is None and len(self.videos) == 1:
                lib = self._make_video(c.library_video, muted=True, on_load=self._sync_videos)
                self.videos.append(lib)
                lib_slot.content = lib
            elif c.message:
                lib_slot.content = ft.Text(c.message, color=PREVIEW_FG, text_align=ft.TextAlign.CENTER)
        else:
            self.stop_videos()
            path = os.path.join(s.folder, name)
            key = self._preview_key(path)
            own = self.previews.get(key)
            if own is None:
                try:
                    own = core.load_preview(path, key[1], key[3])
                    self._remember_preview(key, own)
                except Exception as e:
                    own = e
            own_view = ft.Image(src=own[0], fit=ft.BoxFit.CONTAIN) if not isinstance(own, Exception) else \
                ft.Text(f"Error: {own}", color=PREVIEW_FG)
            resolution = f"{own[1][0]}x{own[1][1]}" if not isinstance(own, Exception) else ""
            taken = library.media_info(path)[2]
            if c.library_preview is not None:
                lib_view = ft.Image(src=c.library_preview, fit=ft.BoxFit.CONTAIN)
            elif c.message:
                lib_view = ft.Text(c.message, color=PREVIEW_FG, text_align=ft.TextAlign.CENTER)
            else:
                lib_view = ft.ProgressRing(width=32, height=32)
            own_caption, lib_caption = s.compare_captions(name, entry, resolution, taken)
            self._compare_panes = (self._pane("This workspace", own_view, own_caption),
                                   self._pane("Library", lib_view, lib_caption))
        self.preview_area.content = ft.Row(list(self._compare_panes), spacing=4, expand=True,
                                           vertical_alignment=ft.CrossAxisAlignment.STRETCH)
        self.preview_area.padding = 4
        self.caption.value = c.info

    @staticmethod
    def _pane(title: str, content: ft.Control, caption: str) -> ft.Container:
        # title and caption have fixed heights: the mpv windows are placed by computation
        return ft.Container(ft.Column([
            ft.Container(ft.Text(title, size=12, weight=ft.FontWeight.W_600, color=PREVIEW_FG,
                                 text_align=ft.TextAlign.CENTER), height=PANE_TITLE_H,
                         alignment=ft.Alignment.CENTER),
            ft.Container(content, expand=True, alignment=ft.Alignment.CENTER),
            # a long path is cut off at the end: the tooltip shows it whole
            ft.Container(ft.Text(caption, size=11, color=PREVIEW_MUTED, selectable=True, no_wrap=True,
                                 overflow=ft.TextOverflow.ELLIPSIS, max_lines=2), height=PANE_CAPTION_H,
                         tooltip=caption),
        ], spacing=2, horizontal_alignment=ft.CrossAxisAlignment.STRETCH), expand=True, bgcolor="#202026",
            border_radius=6, padding=4)

    # ---------- library ----------

    def render_library(self):
        s = self.session
        text, problem = s.library_status()
        self.library_text.value = text
        self.library_text.color = ft.Colors.ERROR if problem else ft.Colors.ON_SURFACE_VARIANT
        self.library_status.tooltip = s.library_details()
        self.retry_button.visible = problem and s.lib_settings.configured and not s.lib_checking
        reason = s.compare_unavailable_reason()
        self.compare_button.visible = s.lib_settings.configured
        self.compare_button.disabled = bool(reason) and not s.compare_on
        self.compare_button.tooltip = reason.capitalize() if reason and not s.compare_on else \
            "Workspace file and library copy side by side (C)"
        self.compare_button.style = ft.ButtonStyle(
            bgcolor=ft.Colors.PRIMARY_CONTAINER if s.compare_on else None,
            side=ft.BorderSide(2 if s.compare_on else 1,
                               ft.Colors.PRIMARY if s.compare_on else ft.Colors.OUTLINE))

    async def watch_library(self):
        while True:
            await asyncio.sleep(30)
            self.session.watch_library()

    def open_library_settings(self):
        if self.library_dialog is None:
            self.library_dialog = LibraryDialog(self)
        if self.library_dialog.dialog not in self.page._dialogs.controls:
            self.page.show_dialog(self.library_dialog.dialog)
        self.session.check_library(force_db=True)

    # ---------- console, counts ----------

    def render_log(self):
        con = self.session.console
        colors = {"warning": "#e5a50a", "error": "#f48771"}

        def line(e):
            return ft.Text(spans=[ft.TextSpan(e.time + "  ", ft.TextStyle(color="#808080")),
                                  ft.TextSpan(e.message, ft.TextStyle(color=colors.get(e.level, "#d4d4d4")))],
                           font_family="monospace", size=13, selectable=True)
        # messages are only appended (or all cleared): add the new lines instead of sending all again
        shown, first = self._log_shown
        entries = con.entries
        if entries and shown <= len(entries) and shown and entries[0] is first:
            self.console_list.controls.extend(line(e) for e in entries[shown:])
        else:
            self.console_list.controls = [line(e) for e in entries[-CONSOLE_LINES:]]
        del self.console_list.controls[:-CONSOLE_LINES]
        self._log_shown = (len(entries), entries[0] if entries else None)
        self.console_panel.visible = con.visible
        last = con.last
        self.last_message.value = " ".join(last.message.split()) if last else ""
        self.last_message.color = (ft.Colors.ERROR if last and last.level == "error" else
                                   ft.Colors.TERTIARY if last and last.level == "warning"
                                   else ft.Colors.ON_SURFACE_VARIANT)
        self.console_button.content = f"Console ({con.unread})" if con.unread else "Console"

    def render_counts(self):
        s = self.session
        if not s.folder:
            self.counts_text.value = ""
            return
        c = s.counts()
        files = f"{c['shown']} of {c['files']} files" if c["shown"] != c["files"] else f"{c['files']} files"
        self.counts_text.value = f"{files}   ·   {c['outtakes']} outtakes   ·   {c['deletes']} to delete"

    def toggle_console(self):
        self.session.console.toggle()
        self.dirty.add("log")

    def show_console(self):
        self.session.console.show()
        self.dirty.add("log")

    def clear_console(self):
        self.session.console.clear()
        self.dirty.add("log")

    async def copy_console(self):
        await self.clipboard.set(self.session.console.text())

    # ---------- dialogs ----------

    def show_shortcuts(self):
        rows = []
        for group, keys in core.SHORTCUTS:
            rows.append(ft.Text(group, weight=ft.FontWeight.W_600, size=15))
            for key, text in keys:
                rows.append(ft.Row([ft.Container(key_hint(key), width=130), ft.Text(text)]))
            rows.append(ft.Container(height=4))
        dialog = ft.AlertDialog(title=ft.Text("Keyboard shortcuts"),
                                content=ft.Column(rows, tight=True, spacing=6, scroll=ft.ScrollMode.AUTO),
                                actions=[ft.FilledButton("Close", on_click=self.act(self.page.pop_dialog))])
        self.page.show_dialog(dialog)

    def confirm(self, title: str, text: str, action: Callable, ok: str = "Continue"):
        async def yes(e):
            self.page.pop_dialog()
            action()
            self.refresh()
            await self.focus_keys()
        dialog = ft.AlertDialog(title=ft.Text(title), content=ft.Text(text), actions=[
            ft.TextButton("Cancel", on_click=self.act(self.page.pop_dialog)),
            ft.FilledButton(ok, on_click=yes)])
        self.page.show_dialog(dialog)

    def move_raw(self):
        s = self.session
        files = s.raw_files()
        if files:
            raw_dir = os.path.join(s.folder, fileops.RAW_DIRNAME)
            self.confirm("Move RAW files", f"This will move {len(files)} NEF file(s) into:\n{raw_dir}",
                         lambda: s.move_raw(files), ok="Move")

    def remove_all_tags(self):
        s = self.session
        if not s.folder:
            s.log("Please open a folder first.", "warning", popup=False)
        elif not s.tags:
            s.log("Remove all tags: there are no tags to remove.")
        else:
            self.confirm("Remove all tags", f"This will remove all tags for {len(s.tags)} file(s).",
                         s.remove_all_tags, ok="Remove")

    def open_in_file_manager(self):
        s = self.session
        if not s.folder:
            return
        try:
            fileops.open_in_file_browser(s.folder)
        except OSError as e:
            s.log(f"Could not open the file browser: {e}", "error")

    def set_theme(self, value: str):
        self.session.window.theme = value
        self.page.theme_mode = {"light": ft.ThemeMode.LIGHT, "dark": ft.ThemeMode.DARK}.get(
            value, ft.ThemeMode.SYSTEM)
        for items in self.theme_menus:
            for item in items:
                item.checked = item.data == value
        self.session.save_window()

    # ---------- keys and window ----------

    async def on_key(self, e: ft.KeyboardEvent):
        s, key = self.session, e.key
        if self.dialog_open():
            return
        if key == "F12":
            self.toggle_console()
        elif key == "F1" or key == "?" or (e.shift and key in ("/", "ß")):
            if not self.search_focused:
                self.show_shortcuts()
        elif not s.folder:
            return
        elif e.ctrl and key == "F":
            await self.search_field.focus()
            return
        elif self.search_focused:
            if key == "Escape":
                self.search_field.value = ""
                s.set_search("")
                await self.focus_keys()
            elif key in ("Enter", "Arrow Down"):
                await self.focus_keys()
            else:
                return
        elif key == "Arrow Down":
            s.move(1)
        elif key == "Arrow Up":
            s.move(-1)
        elif key == "Home":
            s.first()
        elif key == "End":
            s.last()
        elif key == "1":
            s.toggle_tag(core.TAG_OUTTAKE)
        elif key == "2":
            s.toggle_tag(core.TAG_DELETE)
        elif key == "R":
            s.rotate(-90 if e.shift else 90)
        elif key == "C" and not e.ctrl:
            s.toggle_compare()
        elif key == "D":
            s.next_duplicate()
        elif key == "Enter":
            self.play_in_window()
        elif key in (" ", "Space"):
            await self.toggle_pause()
        elif key == "Arrow Left":
            await self.seek(-core.SEEK_STEP_SECONDS)
        elif key == "Arrow Right":
            await self.seek(core.SEEK_STEP_SECONDS)
        else:
            return
        self.refresh()

    async def on_window_event(self, e: ft.WindowEvent):
        w, win = self.session.window, self.page.window
        if e.type == ft.WindowEventType.CLOSE:
            w.maximized = bool(win.maximized)
            if not w.maximized and win.width and win.height:
                w.width, w.height = int(win.width), int(win.height)
                if win.left is not None and win.top is not None:
                    w.left, w.top = int(win.left), int(win.top)
            self.close_player()
            self.session.shutdown()
            if self.native is not None:
                native, self.native = self.native, None
                native.shutdown()
            await win.destroy()


def _clock(seconds: Optional[float]) -> str:
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class NativeVideo:
    """mpv players drawing into X child windows of the app window (see x11video): GPU output."""

    def __init__(self, display: "x11video.Display", parent: int):
        self.display = display
        self.parent = parent
        self.surfaces: Dict[str, x11video.Surface] = {}
        self.players: Dict[str, object] = {}
        self.loaded: Optional[str] = None   # the file in the workspace player, until stopped

    def player(self, key: str):
        if key not in self.players:
            surface = x11video.Surface(self.display, self.parent, background=int(PREVIEW_BG[1:], 16))
            options = dict(wid=str(surface.xid), keep_open="yes", input_default_bindings=False,
                           input_vo_keyboard=False, input_cursor=False, osc=False, hwdec="auto-safe")
            try:
                player = mpv.MPV(background=PREVIEW_BG, **options)
            except Exception:  # option name differs between mpv versions
                player = mpv.MPV(**options)
            self.surfaces[key] = surface
            self.players[key] = player
        return self.players[key]

    def place(self, rects: Dict[str, tuple]):
        for key, surface in self.surfaces.items():
            if key in rects:
                surface.place(*rects[key])
            else:
                surface.hide()

    def keep(self, path: str) -> bool:
        """Is `path` still loaded in the workspace player (not stopped meanwhile)?"""
        return self.loaded == path and "workspace" in self.players

    def stop(self, *keys: str):
        """Stop the players (all without keys) and release their files."""
        for key, player in self.players.items():
            if keys and key not in keys:
                continue
            if key == "workspace":
                self.loaded = None
            try:
                player.command("stop")
            except Exception:
                pass

    def shutdown(self):
        for player in self.players.values():
            try:
                player.terminate()
            except Exception:
                pass
        for surface in self.surfaces.values():
            surface.destroy()
        self.display.close()


class LibraryDialog:
    """Settings → Library…: library folder, index database, scanning."""

    def __init__(self, app: ImageToolApp):
        self.app = app
        s = app.session.lib_settings
        self.path = ft.TextField(label="Library folder (the source of truth)", value=s.path, expand=True,
                                 on_change=lambda e: self.refresh_and_update())
        self.status = ft.Text("")
        self.backend = ft.RadioGroup(value=s.backend, on_change=lambda e: self.refresh_and_update(), content=ft.Row([
            ft.Radio(value=library.BACKEND_SQLITE, label="Local file"),
            ft.Radio(value=library.BACKEND_POSTGRES, label="Server (PostgreSQL)")]))
        self.sqlite = ft.TextField(label="Index file (on this computer, not on a network share)",
                                   value=s.index_file)
        self.host = ft.TextField(label="Host", value=s.pg_host, expand=2)
        self.port = ft.TextField(label="Port", value=str(s.pg_port), expand=1)
        self.db = ft.TextField(label="Database", value=s.pg_db, expand=1)
        self.user = ft.TextField(label="User", value=s.pg_user, expand=1)
        self.password = ft.TextField(label="Password", password=True, can_reveal_password=True, expand=1)
        self.password_hint = ft.Text("", size=12, color=ft.Colors.ON_SURFACE_VARIANT)
        self.db_status = ft.Text("")
        self.count = ft.Text("")
        self.progress = ft.ProgressBar(value=0)
        self.scan_text = ft.Text("", size=12, color=ft.Colors.ON_SURFACE_VARIANT)
        self.cancel = ft.TextButton("Cancel scan", on_click=app.act(app.session.cancel_scan, refocus=False))
        self.rescan = ft.OutlinedButton("Rescan (new/changed files)", icon=ft.Icons.REFRESH,
                                        on_click=app.act(self.do_rescan, refocus=False))
        self.change = ft.OutlinedButton("Change path: forget index and rescan…", icon=ft.Icons.SYNC_ALT,
                                        on_click=app.act(self.do_change, refocus=False))
        self.hint = ft.Text("", size=12, color=ft.Colors.ON_SURFACE_VARIANT)
        self.server_fields = ft.Column([ft.Row([self.host, self.port]), ft.Row([self.db, self.user]),
                                        ft.Row([self.password, ft.Container(self.password_hint, expand=1)])])
        content = ft.Column([
            ft.Row([self.path, ft.IconButton(ft.Icons.FOLDER_OPEN, tooltip="Browse…",
                                             on_click=app.act(self.browse, refocus=False))]),
            ft.Row([ft.Text("Status:"), self.status,
                    ft.TextButton("Check again", on_click=app.act(self.check_again, refocus=False))]),
            ft.Divider(),
            ft.Text("Hash database (never stored on the library)", weight=ft.FontWeight.W_600),
            self.backend, self.sqlite, self.server_fields,
            ft.Row([ft.OutlinedButton("Test connection", on_click=app.act(self.check_again, refocus=False)),
                    ft.Container(self.db_status, expand=True)]),
            ft.Divider(),
            self.count, ft.Row([ft.Container(self.progress, expand=True), self.cancel]), self.scan_text,
            ft.Row([self.rescan, self.change], wrap=True), self.hint,
        ], tight=True, width=640, scroll=ft.ScrollMode.AUTO, spacing=10)
        self.dialog = ft.AlertDialog(title=ft.Text("Library settings"), content=content,
                                     actions=[ft.FilledButton("Close", on_click=app.act(self.close))])
        self.refresh()

    def _form(self) -> Optional[library.LibrarySettings]:
        import dataclasses
        s = self.app.session
        new = dataclasses.replace(s.lib_settings)
        new.backend = self.backend.value
        path = (self.sqlite.value or "").strip()
        new.sqlite_path = "" if not path or path == os.path.join(new.config_dir, "index.db") else path
        try:
            new.pg_port = int((self.port.value or "").strip() or 5432)
        except ValueError:
            s.log("Library settings: the port must be a number.", "error")
            return None
        new.pg_host = (self.host.value or "").strip()
        new.pg_db = (self.db.value or "").strip()
        new.pg_user = (self.user.value or "").strip()
        return new

    def apply(self) -> bool:
        new = self._form()
        if new is None:
            return False
        ok = self.app.session.apply_library_settings(new, self.password.value or "")
        if ok:
            self.password.value = ""
        return ok

    async def browse(self):
        start = self.path.value if os.path.isdir(self.path.value or "") else os.path.expanduser("~")
        folder = await self.app.file_picker.get_directory_path(dialog_title="Choose the library folder",
                                                               initial_directory=start)
        if folder:
            self.path.value = os.path.normpath(folder)
            self.refresh()

    def check_again(self):
        if self.apply():
            self.app.session.check_library(force_db=True)

    def do_rescan(self):
        if self.apply():
            self.app.session.start_scan(full=False)

    def do_change(self):
        if not self.apply():
            return
        s = self.app.session
        new_path = os.path.normpath((self.path.value or "").strip())
        page = self.app.page

        async def yes(e):
            page.pop_dialog()  # the question; the settings stay open below it
            s.change_library_path(new_path)
            self.app.refresh()
        page.show_dialog(ft.AlertDialog(
            title=ft.Text("Change library path"),
            content=ft.Text(f"Use this folder as the library?\n\n{new_path}\n\nThe current index "
                            f"({s.lib_state.count} files) is forgotten, and every file in the library is read "
                            "once to build the new one. On a network share this can take a long time."),
            actions=[ft.TextButton("Cancel", on_click=lambda e: page.pop_dialog()),
                     ft.FilledButton("Change path", on_click=yes)]))

    def close(self):
        if self.apply():
            self.app.page.pop_dialog()

    def _path_changed(self) -> bool:
        entered = (self.path.value or "").strip()
        saved = self.app.session.lib_settings.path
        return bool(entered) and (not saved or os.path.normpath(entered) != os.path.normpath(saved))

    def refresh_and_update(self):
        self.refresh()
        self.dialog.update()

    def refresh(self):
        s = self.app.session
        st, settings = s.lib_state, s.lib_settings
        if not settings.configured:
            self.status.value, self.status.color = "no library set", ft.Colors.ON_SURFACE_VARIANT
        elif s.lib_checking and st.library is None:
            self.status.value, self.status.color = "checking…", ft.Colors.ON_SURFACE_VARIANT
        elif st.library:
            self.status.value, self.status.color = "reachable", ft.Colors.GREEN
        else:
            self.status.value, self.status.color = "not reachable", ft.Colors.ERROR
        server = self.backend.value == library.BACKEND_POSTGRES
        self.sqlite.disabled = server
        self.server_fields.disabled = not server
        has_pw = bool(s.passwords.get(settings.pg_user, settings.pg_host)) if server and settings.pg_host else False
        self.password_hint.value = f"stored in {s.passwords.location}" if has_pw else ""
        if s.lib_checking:
            self.db_status.value, self.db_status.color = "checking…", ft.Colors.ON_SURFACE_VARIANT
        elif st.database:
            where = "" if settings.backend == library.BACKEND_SQLITE else f" to {settings.database_label()}"
            self.db_status.value, self.db_status.color = f"connected{where}", ft.Colors.GREEN
        elif st.db_message:
            self.db_status.value, self.db_status.color = f"not reachable: {st.db_message}", ft.Colors.ERROR
        else:
            self.db_status.value = ""
        count = f"{st.count:,}".replace(",", " ")
        self.count.value = (f"{count} files indexed   ·   Last scan: {st.last_scan or 'never'}"
                            if st.database else "Index: database not connected")
        scanning = s.scan_cancel is not None
        self.progress.value = s.scan_fraction if scanning else 0
        self.scan_text.value = s.scan_text
        self.cancel.disabled = not scanning
        changed = self._path_changed()
        idle = not scanning and not s.lib_checking
        self.rescan.disabled = not (settings.configured and not changed and st.library and st.database and idle)
        self.change.disabled = not (bool((self.path.value or "").strip()) and st.database and idle)
        if scanning:
            hint = "A scan is running – you can close this window and go on culling."
        elif changed:
            hint = "The path changed: use “Change path…” to index the new library."
        elif not st.database and not s.lib_checking:
            hint = "Rescan needs a connected database."
        elif settings.configured and not st.library and not s.lib_checking:
            hint = "Rescan needs a reachable library."
        else:
            hint = ""
        self.hint.value = hint


async def main(page: ft.Page):
    window_up = time.perf_counter()
    app = ImageToolApp(page)
    app.build()
    app.session.log(f"Window ready after {window_up - STARTED:.1f} s (starting the Flet window), "
                    f"interface built in {time.perf_counter() - window_up:.1f} s.", popup=False)
    app.refresh()


if __name__ == "__main__":
    ft.run(main, assets_dir=ASSETS_DIR)
