import ctypes.util
import glob
import os
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import tkinter.font as tkfont
from PIL import Image, ImageTk, ImageOps
import json
import queue
import threading
import webbrowser
from pathlib import Path
from typing import List, Dict
import time

import fileops
import library
import report_html

# In the Linux executable, make python-mpv load the libmpv bundled with it. Otherwise
# find_library picks the system libmpv, whose dependencies clash with the bundled libs.
if getattr(sys, 'frozen', False) and sys.platform.startswith('linux'):
    _bundled_mpv = sorted(glob.glob(os.path.join(sys._MEIPASS, 'libmpv.so*')))
    if _bundled_mpv:
        _find_library = ctypes.util.find_library
        ctypes.util.find_library = (
            lambda name: _bundled_mpv[0] if name == 'mpv' else _find_library(name))

try:
    import mpv  # python-mpv, needs libmpv installed on the system
    MPV_IMPORT_ERROR = None
except (ImportError, OSError) as e:  # OSError if libmpv itself is missing
    mpv = None
    MPV_IMPORT_ERROR = e


def format_time(seconds) -> str:
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def config_dir() -> str:
    base = os.environ.get("APPDATA") if os.name == "nt" else None
    base = base or os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "simple_image_tool")


class WorkspaceStore:
    """Remembered workspace folders, most recently opened first."""

    def __init__(self, path: str = ""):
        self.path = path or os.path.join(config_dir(), "workspaces.json")
        self.folders: List[str] = []
        self.load()

    def load(self):
        try:
            with open(self.path, 'r') as f:
                data = json.load(f)
            self.folders = [p for p in data.get("workspaces", []) if isinstance(p, str)]
        except FileNotFoundError:
            self.folders = []
        except (OSError, ValueError) as e:
            print(f"Error loading workspaces: {e}")
            self.folders = []

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, 'w') as f:
                json.dump({"workspaces": self.folders}, f, indent=2)
        except OSError as e:
            messagebox.showerror("Error", f"Could not save workspace list: {e}")

    def touch(self, folder: str):
        """Add a folder (or move it) to the top of the list."""
        folder = os.path.normpath(folder)
        if folder in self.folders:
            self.folders.remove(folder)
        self.folders.insert(0, folder)
        self.save()

    def remove(self, folder: str):
        if folder in self.folders:
            self.folders.remove(folder)
            self.save()


class FileList(ttk.Treeview):
    """Single-column list of file names. Unlike tk.Listbox it can give single
    rows their own font, which is how tagged files are shown in bold."""

    def __init__(self, master, width_chars: int = 30, **kw):
        super().__init__(master, show="tree", selectmode="browse", style="FileList.Treeview", **kw)
        self.font = tkfont.nametofont("TkDefaultFont")
        # copy the configured options: Font.copy() takes the already scaled size,
        # which Tk then scales again on HiDPI screens (double-size text)
        self.bold_font = tkfont.Font(**{**self.font.configure(), "weight": "bold"})
        row_height = max(self.font.metrics("linespace"), self.bold_font.metrics("linespace")) + 4
        ttk.Style(master).configure("FileList.Treeview", rowheight=row_height)
        self.column("#0", width=self.font.measure("0") * width_chars, stretch=True)

    def set_rows(self, rows: List[str]):
        self.delete(*self.get_children())
        for i, text in enumerate(rows):
            self.insert("", tk.END, iid=str(i), text=text)

    def set_row(self, index: int, text: str, tags=()):
        self.item(str(index), text=text, tags=tags)

    def row_text(self, index: int) -> str:
        return self.item(str(index), "text")

    def row_tags(self, index: int) -> tuple:
        return tuple(self.item(str(index), "tags"))

    def size(self) -> int:
        return len(self.get_children())

    def selected_index(self) -> int:
        """Index of the selected row, -1 if none."""
        sel = self.selection()
        return int(sel[0]) if sel else -1

    def select(self, index: int):
        """Select a row, make it the keyboard cursor and scroll it into view."""
        iid = str(index)
        self.selection_set(iid)
        self.focus(iid)
        self.see(iid)

    def clear_selection(self):
        self.selection_remove(*self.selection())


class ImageBrowserApp:
    IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.nef')
    VIDEO_EXTENSIONS = ('.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.mts', '.m2ts',
                        '.mpg', '.mpeg', '.wmv', '.3gp')
    MEDIA_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS
    SEEK_STEP_SECONDS = 5
    TAG_OUTTAKE = fileops.TAG_OUTTAKE
    TAG_DELETE = fileops.TAG_DELETE
    TAG_COLORS = {fileops.TAG_OUTTAKE: "blue", fileops.TAG_DELETE: "red3"}
    TAG_ICONS = {fileops.TAG_OUTTAKE: "😞", fileops.TAG_DELETE: "🗑"}
    TAGS_FILENAME = ".image_tags.json"

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Image Browser")
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        win_w, win_h = int(screen_w * 0.75), int(screen_h * 0.75)
        pos_x, pos_y = (screen_w - win_w) // 2, (screen_h - win_h) // 2
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

        self.current_folder = ""
        self.tags: Dict[str, List[str]] = {}
        self.filenames: List[str] = []  # real file names, same order as the listbox
        self.tags_file = ""
        self.last_idx = -1
        self.player = None          # created lazily on the first video
        self.video_active = False   # True while the video panel is shown
        self.seek_dragging = False
        self.workspaces = WorkspaceStore()
        self.settings = library.Settings(os.path.join(config_dir(), "settings.json"))
        self.library = library.LibraryIndex(os.path.join(config_dir(), "library_index.db"))
        self.busy = False           # one background job (library scan / report) at a time
        self._setup_ui()
        self._setup_workspace_screen()
        # Bind specifically to the listbox so it catches the event first
        self.file_list.bind('1', lambda e: self.toggle_tag(self.TAG_OUTTAKE))
        self.file_list.bind('2', lambda e: self.toggle_tag(self.TAG_DELETE))
        self.file_list.bind('<space>', self.toggle_pause)
        self.file_list.bind('<Left>', lambda e: self.seek_relative(-self.SEEK_STEP_SECONDS))
        self.file_list.bind('<Right>', lambda e: self.seek_relative(self.SEEK_STEP_SECONDS))
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._poll_video()
        self.show_workspace_screen()

    def _setup_ui(self):
        self._create_menu()

        # Not packed yet: the workspace screen is shown first
        self.browser_frame = tk.Frame(self.root)
        self.paned_window = tk.PanedWindow(self.browser_frame, orient=tk.HORIZONTAL, sashrelief=tk.RAISED)

        # Left Column - Listbox
        self.left_frame = tk.Frame(self.paned_window)
        # width in characters (Tk default 20); the pane starts at this size
        self.file_list = FileList(self.left_frame, width_chars=30)
        # tagged files: bold, in the colour of their tag
        self.file_list.tag_configure("tagged", font=self.file_list.bold_font)
        for tag, color in self.TAG_COLORS.items():
            self.file_list.tag_configure(tag, foreground=color)
        # the scrollbar sits next to the list; packed inside it, it shrank the list to its own size
        scrollbar = tk.Scrollbar(self.left_frame, command=self.file_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.file_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.file_list.config(yscrollcommand=scrollbar.set)
        self.file_list.bind('<<TreeviewSelect>>', self.on_image_select)

        # Legend
        legend_text = ("how to use\n * select folder with images/videos\n * navigate with arrow keys\n"
                       " * tag with [1] 😞 outtake, [2] 🗑 delete\n * Actions -> Move files moves them\n   to OUTTAKES / DELETE\n"
                       "videos\n * [space] play / pause\n * [←] / [→] seek 5 s")
        bottom_bar = tk.Frame(self.browser_frame, bd=1, relief=tk.SUNKEN)
        bottom_bar.pack(side=tk.BOTTOM, fill=tk.X)
        self.legend_label = tk.Label(bottom_bar, text=legend_text, justify=tk.LEFT,
                                     anchor="nw", font=("TkDefaultFont", 8, "italic"),
                                     padx=5, pady=5)
        self.legend_label.pack(side=tk.LEFT, fill=tk.Y)

        # Console - output of actions
        console_frame = tk.Frame(bottom_bar)
        console_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        console_scroll = tk.Scrollbar(console_frame)
        console_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.console = tk.Text(console_frame, height=8, wrap=tk.WORD, state=tk.DISABLED,
                               takefocus=0, bg="black", fg="gray85",
                               font=("TkFixedFont", 9), yscrollcommand=console_scroll.set)
        self.console.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        console_scroll.config(command=self.console.yview)
        self.console.tag_configure("warning", foreground="orange")
        self.console.tag_configure("error", foreground="tomato")
        self.console.tag_configure("time", foreground="gray50")

        self.paned_window.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # Right Column - Preview
        self.right_frame = tk.Frame(self.paned_window, bg="gray")
        self.preview_label = tk.Label(self.right_frame, text="Select an image or video to preview", bg="gray", fg="white")
        self.preview_label.pack(fill=tk.BOTH, expand=True)

        # Video panel (shown instead of preview_label while a video is selected)
        self.video_panel = tk.Frame(self.right_frame, bg="black")
        self.video_frame = tk.Frame(self.video_panel, bg="black")
        self.video_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        controls = tk.Frame(self.video_panel)
        controls.pack(side=tk.BOTTOM, fill=tk.X)
        self.play_button = tk.Button(controls, text="Pause", width=6, takefocus=0,
                                     command=self._on_play_button)
        self.play_button.pack(side=tk.LEFT, padx=4, pady=2)
        self.time_label = tk.Label(controls, text="--:-- / --:--", width=16)
        self.time_label.pack(side=tk.RIGHT, padx=4)
        self.seek_scale = tk.Scale(controls, orient=tk.HORIZONTAL, showvalue=0,
                                   from_=0, to=1, resolution=0.1, takefocus=0)
        self.seek_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        self.seek_scale.bind('<ButtonPress-1>', self._on_seek_press)
        self.seek_scale.bind('<ButtonRelease-1>', self._on_seek_release)

        self.paned_window.add(self.left_frame, stretch="never")
        self.paned_window.add(self.right_frame, stretch="always")

    def _create_menu(self):
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)
        file_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="File", menu=file_menu)
        file_menu.add_command(label="Workspaces…", command=self.show_workspace_screen)
        file_menu.add_command(label="Open Folder…", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.quit)

        action_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Actions", menu=action_menu)
        action_menu.add_command(label="Move files (outtakes and delete)", command=self.move_files)
        action_menu.add_command(label="Move to OUTTAKES", command=self.move_outtakes)
        action_menu.add_command(label="Move all raw images to dir RAW", command=self.move_all_nef_to_raw_dir)
        action_menu.add_separator()
        action_menu.add_command(label="Remove all tags", command=self.remove_all_tags)

        library_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Library", menu=library_menu)
        library_menu.add_command(label="Set library folder…", command=self.set_library_folder)
        library_menu.add_command(label="Rescan library", command=self.rescan_library)
        library_menu.add_separator()
        library_menu.add_command(label="Compare folder with library…", command=self.compare_folder_with_library)

        # top level item: shows the current folder in the system file browser
        menubar.add_command(label="Open folder", command=self.show_in_file_browser)

    # ---------- workspace screen ----------

    def _setup_workspace_screen(self):
        self.workspace_screen = tk.Frame(self.root, padx=30, pady=20)
        tk.Label(self.workspace_screen, text="Choose a workspace",
                 font=("TkDefaultFont", 14, "bold"), anchor="w").pack(fill=tk.X)
        tk.Label(self.workspace_screen, anchor="w", fg="gray30",
                 text="Double-click or press Enter to open.   ✔ folder exists   ✘ folder not found"
                 ).pack(fill=tk.X, pady=(0, 8))

        buttons = tk.Frame(self.workspace_screen)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        self.ws_open_button = tk.Button(buttons, text="Open", width=10, command=self.open_selected_workspace)
        self.ws_open_button.pack(side=tk.RIGHT)
        tk.Button(buttons, text="Add folder…", command=self.open_folder).pack(side=tk.LEFT)
        self.ws_remove_button = tk.Button(buttons, text="Remove from list", command=self.remove_selected_workspace)
        self.ws_remove_button.pack(side=tk.LEFT, padx=8)

        list_frame = tk.Frame(self.workspace_screen)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.ws_listbox = tk.Listbox(list_frame, font=("TkDefaultFont", 11), activestyle="none",
                                     exportselection=False)
        ws_scroll = tk.Scrollbar(list_frame, command=self.ws_listbox.yview)
        ws_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.ws_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.ws_listbox.config(yscrollcommand=ws_scroll.set)
        self.ws_listbox.bind('<Double-Button-1>', lambda e: self.open_selected_workspace())
        self.ws_listbox.bind('<Return>', lambda e: self.open_selected_workspace())
        self.ws_listbox.bind('<Delete>', lambda e: self.remove_selected_workspace())
        self.ws_listbox.bind('<<ListboxSelect>>', lambda e: self._update_workspace_buttons())

    def show_workspace_screen(self):
        self.show_placeholder()  # stops a playing video
        self.browser_frame.pack_forget()
        self.root.title("Image Browser - Workspaces")
        self._refresh_workspace_list()
        self.workspace_screen.pack(fill=tk.BOTH, expand=True)
        self.ws_listbox.focus_set()

    def _refresh_workspace_list(self, select: int = 0):
        self.ws_listbox.delete(0, tk.END)
        if not self.workspaces.folders:
            self.ws_listbox.insert(tk.END, "  No workspaces yet – click “Add folder…” to choose one.")
            self.ws_listbox.itemconfig(0, fg="gray50", selectbackground="white", selectforeground="gray50")
        for i, folder in enumerate(self.workspaces.folders):
            exists = os.path.isdir(folder)
            self.ws_listbox.insert(tk.END, f"  {'✔' if exists else '✘'}  {folder}")
            self.ws_listbox.itemconfig(i, fg="dark green" if exists else "firebrick")
        if self.workspaces.folders:
            select = min(select, len(self.workspaces.folders) - 1)
            self.ws_listbox.selection_set(select)
            self.ws_listbox.activate(select)
            self.ws_listbox.see(select)
        self._update_workspace_buttons()

    def _selected_workspace(self) -> str:
        sel = self.ws_listbox.curselection()
        if not sel or sel[0] >= len(self.workspaces.folders):
            return ""
        return self.workspaces.folders[sel[0]]

    def _update_workspace_buttons(self):
        folder = self._selected_workspace()
        self.ws_remove_button.config(state=tk.NORMAL if folder else tk.DISABLED)
        self.ws_open_button.config(state=tk.NORMAL if folder and os.path.isdir(folder) else tk.DISABLED)

    def open_selected_workspace(self):
        folder = self._selected_workspace()
        if not folder:
            return
        if not os.path.isdir(folder):
            messagebox.showwarning("Folder not found",
                                   f"The folder no longer exists:\n{folder}\n\n"
                                   "Remove it from the list or reconnect the drive.")
            return
        self.open_workspace(folder)

    def remove_selected_workspace(self):
        sel = self.ws_listbox.curselection()
        folder = self._selected_workspace()
        if folder:
            self.workspaces.remove(folder)  # only forgets it, the folder itself is untouched
            self._refresh_workspace_list(select=sel[0])

    def open_folder(self):
        folder_path = filedialog.askdirectory()
        if folder_path:
            self.open_workspace(folder_path)

    def open_workspace(self, folder_path: str):
        folder_path = os.path.normpath(folder_path)
        self.workspaces.touch(folder_path)
        self.workspace_screen.pack_forget()
        self.browser_frame.pack(fill=tk.BOTH, expand=True)
        self.show_placeholder()
        self.last_idx = -1
        self.current_folder = folder_path
        self.root.title(f"Image Browser - {self.current_folder}")
        self.tags_file = os.path.join(folder_path, self.TAGS_FILENAME)
        self.load_tags()
        self.load_images()
        if self.file_list.size():
            # select the first item (skips RAW files like arrow navigation does)
            self.file_list.select(0)
            self.on_image_select(None)
        self.file_list.focus_set()

    def load_tags(self):
        self.tags, error = fileops.load_tags(self.tags_file)
        if error:
            self.log(error, "error")

    def save_tags(self):
        try:
            fileops.save_tags(self.tags_file, self.tags)
        except OSError as e:
            self.log(f"Could not save tags: {e}", "error")

    def load_images(self):
        self.file_list.set_rows([])
        self.filenames = []
        try:
            files = [f for f in os.listdir(self.current_folder)
                     if f.lower().endswith(self.MEDIA_EXTENSIONS)
                     and os.path.isfile(os.path.join(self.current_folder, f))]
        except OSError as e:
            self.log(f"Could not load images: {e}", "error")
            return
        files.sort(key=str.casefold)
        if not files:
            self.log("No supported image or video files found.", "warning")
            return
        self.filenames = files
        self.file_list.set_rows(files)
        for i, file in enumerate(files):
            self._render_row(i, file)

    def _icon_prefixes(self) -> Dict[str, str]:
        """Icon + padding per tag ("" key = no tag), all the same pixel width,
        so the file names line up. Tagged rows are bold, so their padding is
        measured in the bold font."""
        if not hasattr(self, "_prefixes"):
            normal, bold = self.file_list.font, self.file_list.bold_font
            column = max(f.measure(icon) for icon in self.TAG_ICONS.values() for f in (normal, bold))
            column += normal.measure(" ")
            self._prefixes = {tag: icon + self._padding(bold, column - bold.measure(icon))
                              for tag, icon in self.TAG_ICONS.items()}
            self._prefixes[""] = self._padding(normal, column)
        return self._prefixes

    @staticmethod
    def _padding(font: tkfont.Font, pixels: int) -> str:
        """Spaces filling `pixels`: normal, thin and hair spaces, widest first."""
        pad = ""
        for space in (" ", "\u2009", "\u200a"):
            width = font.measure(space)
            if width > 0:
                count = max(pixels - font.measure(pad), 0) // width
                pad += space * count
        return pad

    def get_display_name(self, filename: str) -> str:
        file_tags = self.tags.get(filename, [])
        prefixes = self._icon_prefixes()
        icon_tag = next((t for t in file_tags if t in prefixes), "")
        other = [t for t in file_tags if t not in self.TAG_ICONS]  # tags without an icon
        suffix = f" [{', '.join(other)}]" if other else ""
        return prefixes[icon_tag] + filename + suffix

    def _render_row(self, index: int, filename: str):
        """Show a file's icon, name and style (bold + colour when tagged)."""
        file_tags = self.tags.get(filename, [])
        row_tags = (["tagged"] if file_tags else []) + [t for t in file_tags if t in self.TAG_COLORS]
        self.file_list.set_row(index, self.get_display_name(filename), row_tags)

    def toggle_tag(self, tag: str):
        original_idx = self.file_list.selected_index()
        if original_idx < 0:
            return "break"
        filename = self.filenames[original_idx]

        # Tag/untag the whole group sharing the base name (e.g. JPG + NEF)
        # A file can only go to one folder, so a move tag replaces the others
        others = [t for t in fileops.TAG_FOLDERS if t != tag]
        group = fileops.toggle_tag(self.tags, self.filenames, filename, tag, replaces=others)
        self.save_tags()

        # Update the rows of all affected sister files (the selection stays put)
        for i, fname in enumerate(self.filenames):
            if fname in group:
                self._render_row(i, fname)
        return "break"

    def on_image_select(self, event):
        # Note: the Treeview also reports selections made by the code itself
        # (later, as an event); they end at the idx == last_idx check.
        idx = self.file_list.selected_index()
        if idx < 0:
            return

        # If we didn't actually move, do nothing
        if idx == self.last_idx:
            return

        # RAW files have no preview: skip them in the direction we were moving
        target = fileops.viewable_index(self.filenames, idx, self.last_idx)
        if target != idx:
            if target >= 0:
                self.file_list.select(target)
            else:
                self.file_list.clear_selection()
                self.show_placeholder("Only RAW files here – no preview.")
            if target == self.last_idx:
                return  # nothing viewable that way, stay where we were
            idx = target

        filename = self.filenames[idx]
        self.last_idx = idx
        filepath = os.path.join(self.current_folder, filename)
        if filename.lower().endswith(self.VIDEO_EXTENSIONS):
            self.show_video(filepath)
        else:
            self.show_preview(filepath)

    # ---------- preview area ----------

    def show_placeholder(self, text: str = "Select an image or video to preview"):
        self._hide_video()
        self.preview_label.config(image='', text=text)

    def show_preview(self, filepath: str):
        self._hide_video()
        try:
            self.root.update_idletasks()  # Ensure dimensions are updated
            width = max(self.right_frame.winfo_width() - 20, 100)
            height = max(self.right_frame.winfo_height() - 20, 100)
            
            img = Image.open(filepath)
            # Auto-rotate based on EXIF data
            img = ImageOps.exif_transpose(img)
            
            img.thumbnail((width, height))
            self.tk_img = ImageTk.PhotoImage(img)
            self.preview_label.config(image=self.tk_img, text="")
        except Exception as e:
            self.preview_label.config(image='', text=f"Error: {e}")

    # ---------- video playback ----------

    def _ensure_player(self) -> bool:
        if self.player is not None:
            return True
        if mpv is None:
            return False
        self.root.update_idletasks()  # the frame needs a real X window id first
        self.player = mpv.MPV(
            wid=str(self.video_frame.winfo_id()),
            keep_open='yes',              # stay on the last frame instead of going black
            input_default_bindings=False,  # keyboard stays with the Tk app
            input_vo_keyboard=False,
            osc=False,
            hwdec='auto-safe',
        )
        return True

    def show_video(self, filepath: str):
        if not self._ensure_player():
            self.show_placeholder(
                f"Cannot play videos: {MPV_IMPORT_ERROR}\n\n"
                "Install libmpv (e.g. 'sudo apt install libmpv2') and 'pip install mpv'.")
            return
        self.preview_label.pack_forget()
        self.video_panel.pack(fill=tk.BOTH, expand=True)
        self.video_active = True
        self.seek_scale.set(0)
        self.player.play(filepath)
        self.player.pause = False
        self.file_list.focus_set()

    def stop_video(self):
        """Stop playback and release the file (needed before moving it)."""
        if self.player is not None:
            self.player.command('stop')

    def _hide_video(self):
        if self.video_active:
            self.stop_video()
            self.video_panel.pack_forget()
            self.preview_label.pack(fill=tk.BOTH, expand=True)
            self.video_active = False

    def toggle_pause(self, event=None):
        if self.video_active and self.player is not None:
            self.player.pause = not self.player.pause
        return "break"

    def _on_play_button(self):
        self.toggle_pause()
        self.file_list.focus_set()

    def seek_relative(self, seconds: float):
        if not (self.video_active and self.player is not None):
            return None  # keep the listbox's default behaviour for images
        try:
            self.player.seek(seconds, reference='relative')
        except Exception:
            pass  # e.g. nothing loaded yet
        return "break"

    def _on_seek_press(self, event):
        self.seek_dragging = True

    def _on_seek_release(self, event):
        self.seek_dragging = False
        if self.video_active and self.player is not None:
            try:
                self.player.seek(self.seek_scale.get(), reference='absolute')
            except Exception:
                pass
        self.file_list.focus_set()

    def _poll_video(self):
        """Refresh the seek bar and time label from the Tk thread (mpv callbacks run on another thread)."""
        if self.video_active and self.player is not None:
            pos = self.player.time_pos
            dur = self.player.duration
            if dur:
                self.seek_scale.config(to=dur)
            if pos is not None and not self.seek_dragging:
                self.seek_scale.set(pos)
            self.time_label.config(text=f"{format_time(pos)} / {format_time(dur)}")
            self.play_button.config(text="Play" if self.player.pause else "Pause")
        self.root.after(200, self._poll_video)

    def log(self, message: str, level: str = "info"):
        """Append a line to the console panel (level: info, warning, error)."""
        self.console.config(state=tk.NORMAL)
        self.console.insert(tk.END, time.strftime("%H:%M:%S "), "time")
        self.console.insert(tk.END, message.rstrip() + "\n", level)
        self.console.config(state=tk.DISABLED)
        self.console.see(tk.END)

    # ---------- library ----------

    def _run_background(self, title: str, work, on_done):
        """Run work(progress) in a thread; the log and on_done stay on the Tk thread."""
        if self.busy:
            self.log(f"{title}: another job is still running, please wait.", "warning")
            return
        self.busy = True
        messages: "queue.Queue" = queue.Queue()

        def runner():
            try:
                messages.put(("done", work(lambda done, total: messages.put(("progress", done, total)))))
            except Exception as e:  # reported in the console, never crashes the tool
                messages.put(("error", e))

        threading.Thread(target=runner, daemon=True).start()
        state = {"last": 0.0}

        def poll():
            finished = False
            while True:
                try:
                    msg = messages.get_nowait()
                except queue.Empty:
                    break
                if msg[0] == "progress":
                    if time.time() - state["last"] > 2 and msg[2]:
                        state["last"] = time.time()
                        self.log(f"{title}: {msg[1]} / {msg[2]} files…")
                elif msg[0] == "error":
                    finished = True
                    self.busy = False
                    self.log(f"{title} failed: {msg[1]}", "error")
                else:
                    finished = True
                    self.busy = False
                    on_done(msg[1])
            if not finished:
                self.root.after(150, poll)

        self.root.after(150, poll)

    def set_library_folder(self):
        folder = filedialog.askdirectory(title="Select the image library (source of truth)",
                                         initialdir=self.settings.library_path or None)
        if not folder:
            return
        folder = os.path.normpath(folder)
        if self.settings.library_path and self.settings.library_path != folder:
            if not messagebox.askyesno("Change library folder",
                                       "The old index is forgotten and the new folder is scanned from "
                                       "scratch. This reads every file once.\n\nContinue?"):
                return
        self.settings.library_path = folder
        try:
            self.settings.save()
        except OSError as e:
            self.log(f"Could not save the settings: {e}", "error")
        self.rescan_library()

    def rescan_library(self):
        path = self.settings.library_path
        if not path:
            self.log("Library: set the library folder first (Library -> Set library folder…).", "warning")
            return
        if not os.path.isdir(path):
            self.log(f"Library: folder not reachable: {path}", "warning")
            return
        self.log(f"Library: scanning {path} (only new or changed files are read)…")

        def done(result):
            self.log(f"Library: {result.total} files, {result.added} added, {result.updated} changed, "
                     f"{result.removed} removed" + (f", {len(result.unreadable)} unreadable"
                                                     if result.unreadable else "") + ".",
                     "warning" if result.unreadable else "info")

        self._run_background("Library scan", lambda progress: self.library.scan(path, progress), done)

    def compare_folder_with_library(self):
        path = self.settings.library_path
        if not path:
            self.log("Library: set the library folder first (Library -> Set library folder…).", "warning")
            return
        info = self.library.info()
        if not info["files"]:
            self.log("Library: the index is empty, run Library -> Rescan library first.", "warning")
            return
        folder = filedialog.askdirectory(title="Folder to compare with the library",
                                         initialdir=self.current_folder or None)
        if not folder:
            return
        self.log(f"Report: comparing {folder} with the library ({info['files']} indexed files)…")
        snapshot = self.library.snapshot()

        def work(progress):
            return library.analyze_folder(folder, snapshot, path, progress)

        def done(report):
            try:
                out_dir = os.path.join(config_dir(), "reports")
                os.makedirs(out_dir, exist_ok=True)
                out = os.path.join(out_dir, time.strftime("library_report_%Y%m%d_%H%M%S.html"))
                with open(out, "w", encoding="utf-8") as f:
                    f.write(report_html.render(report))
            except OSError as e:
                self.log(f"Report: could not write the report: {e}", "error")
                return
            self.log(f"Report: {report.verdict}. {report.new} new, {report.in_library} in library, "
                     f"{report.copies} extra copies. Saved to {out}")
            try:
                webbrowser.open(Path(out).as_uri())
            except Exception as e:
                self.log(f"Report: could not open the browser: {e}", "warning")

        self._run_background("Report", work, done)

    def quit(self):
        if self.player is not None:
            self.player.terminate()
            self.player = None
        self.root.quit()

    def show_in_file_browser(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return
        try:
            fileops.open_in_file_browser(self.current_folder)
        except OSError as e:
            self.log(f"Could not open the file browser: {e}", "error")

    def _refresh_after_move(self):
        self.load_images()
        self.last_idx = -1
        self.show_placeholder()

    def _log_move_problems(self, action: str, report: fileops.MoveReport, target_dir: str):
        if report.existing:
            self.log(f"{action}: {len(report.existing)} file(s) skipped, a file with the same name is "
                     f"already in {target_dir}: {', '.join(report.existing)}", "warning")
        if report.mismatch:
            self.log(f"{action}: {len(report.mismatch)} file(s) failed the SHA-1 check, the originals "
                     f"were NOT deleted: {', '.join(report.mismatch)}", "warning")
        if report.missing:
            self.log(f"{action}: {len(report.missing)} file(s) no longer exist: "
                     f"{', '.join(report.missing)}", "warning")
        for name, error in report.errors:
            self.log(f"{action}: {name}: {error}", "error")

    def move_outtakes(self):
        self._move_tagged_files("Move to OUTTAKES", [self.TAG_OUTTAKE])

    def move_files(self):
        """Move every tagged file into the folder of its tag (OUTTAKES, DELETE)."""
        self._move_tagged_files("Move files", list(fileops.TAG_FOLDERS))

    def _move_tagged_files(self, action: str, tag_list: List[str]):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        pending = [t for t in tag_list if fileops.tagged_files(self.tags, t)]
        if not pending:
            self.log(f"{action}: no files are currently tagged as {' or '.join(tag_list)}.")
            return

        self.show_placeholder()  # releases a video that may be playing
        try:
            for tag in pending:
                target_dir = fileops.TAG_FOLDERS[tag]
                step = f"Move to {target_dir}"
                try:
                    report = fileops.move_tagged(self.current_folder, self.tags, tag)
                except OSError as e:
                    self.log(f"{step} failed: {e}", "error")
                    continue
                self.log(f"{step}: {len(report.moved)} file(s) moved and verified (SHA-1).")
                self._log_move_problems(step, report, target_dir)
                if report.failed:
                    self.log(f"{len(report.failed)} file(s) stay tagged as {tag}, "
                             f"fix the problem and run again.", "warning")
        finally:
            self.save_tags()  # tags of moved files are gone, failed ones keep theirs
            self._refresh_after_move()

    def move_all_nef_to_raw_dir(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        try:
            nef_files = fileops.raw_files(self.current_folder)
        except OSError as e:
            self.log(f"Could not scan folder: {e}", "error")
            return

        if not nef_files:
            self.log("Move RAW: no NEF files found in this folder.")
            return

        raw_dir = os.path.join(self.current_folder, fileops.RAW_DIRNAME)
        confirm = messagebox.askyesno(
            "Confirm move",
            f"This will move {len(nef_files)} NEF file(s) into:\n{raw_dir}\n\n"
            f"Do you want to continue?"
        )
        if not confirm:
            return

        self.show_placeholder()
        try:
            report = fileops.move_raw_files(self.current_folder, nef_files)
        except OSError as e:
            self.log(f"Move RAW failed: {e}", "error")
            return
        finally:
            self._refresh_after_move()

        self.log(f"Move RAW: moved {len(report.moved)} NEF file(s) to {raw_dir}.")
        self._log_move_problems("Move RAW", report, fileops.RAW_DIRNAME)

    def remove_all_tags(self):
        if not self.current_folder:
            self.log("Please open a folder first.", "warning")
            return

        if not self.tags:
            self.log("Remove all tags: there are no tags to remove.")
            return

        confirm = messagebox.askyesno(
            "Remove all tags",
            f"This will remove all tags for {len(self.tags)} file(s).\n\nDo you want to continue?"
        )
        if not confirm:
            return

        count = len(self.tags)
        self.tags = {}
        self.save_tags()
        self._refresh_after_move()
        self.log(f"Remove all tags: removed tags from {count} file(s).")

if __name__ == "__main__":
    if os.name == "posix":
        # Tk crashes on startup ("X connection to :0 broken") when the ibus XIM bridge
        # misbehaves. The app has no text input that needs an input method, so turn XIM off.
        os.environ["XMODIFIERS"] = "@im=none"
    root = tk.Tk()
    # Window/taskbar icon; in the executable the assets folder is unpacked to sys._MEIPASS
    base_dir = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    try:
        root.iconphoto(True, tk.PhotoImage(file=os.path.join(base_dir, 'assets', 'icon.png')))
    except tk.TclError:
        pass  # missing icon is not worth failing over
    app = ImageBrowserApp(root)
    root.mainloop()
