import os
import tkinter as tk
from tkinter import filedialog, messagebox
from PIL import Image, ImageTk, ImageOps
import json
from typing import List, Dict
import time

import fileops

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


class ImageBrowserApp:
    IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.nef')
    VIDEO_EXTENSIONS = ('.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.mts', '.m2ts',
                        '.mpg', '.mpeg', '.wmv', '.3gp')
    MEDIA_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS
    SEEK_STEP_SECONDS = 5
    TAG_OUTTAKE = fileops.TAG_OUTTAKE
    TAG_DELETE = fileops.TAG_DELETE
    TAG_COLORS = {fileops.TAG_OUTTAKE: "dark orange", fileops.TAG_DELETE: "red3"}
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
        self.programmatic_selection = False
        self.last_idx = -1
        self.player = None          # created lazily on the first video
        self.video_active = False   # True while the video panel is shown
        self.seek_dragging = False
        self.workspaces = WorkspaceStore()
        self._setup_ui()
        self._setup_workspace_screen()
        # Bind specifically to the listbox so it catches the event first
        self.image_listbox.bind('1', lambda e: self.toggle_tag(self.TAG_OUTTAKE))
        self.image_listbox.bind('2', lambda e: self.toggle_tag(self.TAG_DELETE))
        self.image_listbox.bind('<space>', self.toggle_pause)
        self.image_listbox.bind('<Left>', lambda e: self.seek_relative(-self.SEEK_STEP_SECONDS))
        self.image_listbox.bind('<Right>', lambda e: self.seek_relative(self.SEEK_STEP_SECONDS))
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._poll_video()
        self.show_workspace_screen()

    def _setup_ui(self):
        self._create_menu()

        # Not packed yet: the workspace screen is shown first
        self.browser_frame = tk.Frame(self.root)
        self.paned_window = tk.PanedWindow(self.browser_frame, orient=tk.HORIZONTAL, sashrelief=tk.RAISED)

        # Left Column - Listbox
        self.left_frame = tk.Frame(self.paned_window, width=300)
        self.image_listbox = tk.Listbox(self.left_frame)
        self.image_listbox.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        scrollbar = tk.Scrollbar(self.image_listbox, command=self.image_listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.image_listbox.config(yscrollcommand=scrollbar.set)
        self.image_listbox.bind('<<ListboxSelect>>', self.on_image_select)

        # Legend
        legend_text = ("how to use\n * select folder with images/videos\n * navigate with arrow keys\n"
                       " * tag with [1] outtake, [2] delete\n * Actions -> Run tags moves them\n   to OUTTAKES / DELETE\n"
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
        action_menu.add_command(label="Run tags", command=self.run_tags)
        action_menu.add_command(label="Move to OUTTAKES", command=self.move_outtakes)
        action_menu.add_command(label="Move all raw images to dir RAW", command=self.move_all_nef_to_raw_dir)
        action_menu.add_separator()
        action_menu.add_command(label="Remove all tags", command=self.remove_all_tags)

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
        if self.image_listbox.size():
            # select the first item (skips RAW files like arrow navigation does)
            self.image_listbox.selection_set(0)
            self.image_listbox.activate(0)
            self.on_image_select(None)
        self.image_listbox.focus_set()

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
        self.image_listbox.delete(0, tk.END)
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
        for i, file in enumerate(files):
            self.image_listbox.insert(tk.END, self.get_display_name(file))
            self._color_item(i, file)

    def get_display_name(self, filename: str) -> str:
        if filename in self.tags and self.tags[filename]:
            return f"{filename} [{', '.join(self.tags[filename])}]"
        return filename

    def _color_item(self, index: int, filename: str):
        color = next((self.TAG_COLORS[t] for t in self.tags.get(filename, []) if t in self.TAG_COLORS), "")
        self.image_listbox.itemconfig(index, fg=color)

    def toggle_tag(self, tag: str):
        selection = self.image_listbox.curselection()
        if not selection:
            return "break"

        original_idx = selection[0]  # restore focus here afterwards
        filename = self.filenames[original_idx]

        # Tag/untag the whole group sharing the base name (e.g. JPG + NEF)
        # A file can only go to one folder, so a move tag replaces the others
        others = [t for t in fileops.TAG_FOLDERS if t != tag]
        group = fileops.toggle_tag(self.tags, self.filenames, filename, tag, replaces=others)
        self.save_tags()

        # Update the UI for all affected sister files
        for i, fname in enumerate(self.filenames):
            if fname in group:
                self._update_listbox_item(i, fname)
            
        # Explicitly restore selection and focus to the original image file
        self.programmatic_selection = True
        self.image_listbox.selection_clear(0, tk.END)
        self.image_listbox.selection_set(original_idx)
        self.image_listbox.activate(original_idx)
        self.image_listbox.see(original_idx)
        self.last_idx = original_idx
        self.programmatic_selection = False

        return "break"

    def _update_listbox_item(self, index: int, filename: str):
        self.programmatic_selection = True
        try:
            self.image_listbox.delete(index)
            self.image_listbox.insert(index, self.get_display_name(filename))
            self._color_item(index, filename)
            
            # Resync everything: Selection, Active Cursor, and the Anchor
            self.image_listbox.selection_set(index)
            self.image_listbox.activate(index)
            self.image_listbox.selection_anchor(index)
            self.image_listbox.see(index)
        finally:
            self.programmatic_selection = False

    def on_image_select(self, event):
        if self.programmatic_selection:
            return
            
        selection = self.image_listbox.curselection()
        if not selection:
            return

        idx = selection[0]
        
        # If we didn't actually move, do nothing
        if idx == self.last_idx:
            return

        # RAW files have no preview: skip them in the direction we were moving
        target = fileops.viewable_index(self.filenames, idx, self.last_idx)
        if target != idx:
            self.programmatic_selection = True
            self.image_listbox.selection_clear(0, tk.END)
            if target >= 0:
                self.image_listbox.selection_set(target)
                self.image_listbox.activate(target)
                self.image_listbox.see(target)
            self.programmatic_selection = False
            if target < 0:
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
        self.image_listbox.focus_set()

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
        self.image_listbox.focus_set()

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
        self.image_listbox.focus_set()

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

    def run_tags(self):
        """Move every tagged file into the folder of its tag (OUTTAKES, DELETE)."""
        self._move_tagged_files("Run tags", list(fileops.TAG_FOLDERS))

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
    app = ImageBrowserApp(root)
    root.mainloop()
