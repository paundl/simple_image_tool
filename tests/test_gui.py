"""Drive the real Tk app on a temporary folder.

Needs a display. In CI they run under `xvfb-run`; without a usable display they are skipped.
"""
import os
import subprocess
import sys
import tkinter as tk

import pytest
from PIL import Image

import main
from fileops import TAG_DELETE, TAG_OUTTAKE

# Same as main.py's __main__: the ibus XIM bridge can crash Tk on startup.
os.environ["XMODIFIERS"] = "@im=none"


def _display_works() -> bool:
    # Probe in a subprocess: a broken X connection kills the process instead of raising.
    probe = subprocess.run([sys.executable, "-c", "import tkinter; tkinter.Tk().destroy()"],
                           capture_output=True, timeout=30)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _display_works(), reason="no usable display for Tk")


def make_image(path, color="red"):
    Image.new("RGB", (40, 30), color).save(path)


@pytest.fixture
def folder(tmp_path):
    ws = tmp_path / "photos"
    ws.mkdir()
    for name in ["IMG_1.jpg", "IMG_2.jpg", "IMG_3.jpg", "photo [edit].jpg"]:
        make_image(ws / name)
    for name in ["IMG_1.NEF", "IMG_2.NEF"]:
        (ws / name).write_bytes(b"raw")
    return ws


@pytest.fixture
def app(tmp_path, monkeypatch):
    # keep the real workspace list untouched
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setattr(main.messagebox, "askyesno", lambda *a, **k: True)
    root = tk.Tk()
    application = main.ImageBrowserApp(root)
    yield application
    application.quit()
    root.destroy()


def select(app, idx):
    """Select an entry like a click or arrow key does."""
    app.image_listbox.selection_clear(0, tk.END)
    app.image_listbox.selection_set(idx)
    app.on_image_select(None)


def selected(app):
    sel = app.image_listbox.curselection()
    return app.filenames[sel[0]] if sel else None


def console(app):
    return app.console.get("1.0", tk.END)


# ---------- opening a workspace ----------

def test_open_workspace_lists_files_and_remembers_folder(app, folder):
    app.open_workspace(str(folder))
    assert app.filenames == ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg", "IMG_2.NEF",
                             "IMG_3.jpg", "photo [edit].jpg"]
    assert list(app.image_listbox.get(0, tk.END)) == app.filenames
    assert selected(app) == "IMG_1.jpg"
    assert app.workspaces.folders == [str(folder)]
    assert main.WorkspaceStore().folders == [str(folder)]


def test_folder_with_only_raw_files(app, tmp_path):
    (tmp_path / "a.nef").write_bytes(b"raw")
    app.open_workspace(str(tmp_path))
    assert selected(app) is None
    assert "Only RAW files" in app.preview_label.cget("text")


def test_corrupt_tags_file_is_reported(app, folder):
    (folder / ".image_tags.json").write_text("{broken")
    app.open_workspace(str(folder))
    assert "Could not read .image_tags.json" in console(app)


# ---------- navigation ----------

def test_arrow_down_and_up_skip_raw_files(app, folder):
    app.open_workspace(str(folder))
    select(app, 1)                         # down from IMG_1.jpg onto IMG_1.NEF
    assert selected(app) == "IMG_2.jpg"
    select(app, 3)                         # down onto IMG_2.NEF
    assert selected(app) == "IMG_3.jpg"
    select(app, 3)                         # up onto IMG_2.NEF
    assert selected(app) == "IMG_2.jpg"
    assert app.preview_label.cget("image")  # a preview is shown


# ---------- tagging ----------

def test_tagging_marks_jpg_and_raw_and_keeps_selection(app, folder):
    app.open_workspace(str(folder))
    select(app, 2)                         # IMG_2.jpg
    app.toggle_tag(TAG_OUTTAKE)

    assert app.tags == {"IMG_2.jpg": [TAG_OUTTAKE], "IMG_2.NEF": [TAG_OUTTAKE]}
    assert app.image_listbox.get(2) == "IMG_2.jpg [outtakes]"
    assert app.image_listbox.get(3) == "IMG_2.NEF [outtakes]"
    assert app.filenames[2] == "IMG_2.jpg"  # display text does not leak into names
    assert selected(app) == "IMG_2.jpg"

    app.toggle_tag(TAG_OUTTAKE)                   # pressing [1] again removes the tag
    assert app.tags == {}
    assert app.image_listbox.get(2) == "IMG_2.jpg"


def test_tags_survive_reopening_the_folder(app, folder):
    app.open_workspace(str(folder))
    select(app, 5)                         # photo [edit].jpg
    app.toggle_tag(TAG_OUTTAKE)
    app.open_workspace(str(folder))
    assert app.image_listbox.get(5) == "photo [edit].jpg [outtakes]"


# ---------- actions ----------

def test_move_outtakes_moves_files_and_refreshes_list(app, folder):
    (folder / "OUTTAKES").mkdir()
    make_image(folder / "OUTTAKES" / "IMG_3.jpg", "blue")  # name clash
    app.open_workspace(str(folder))
    for name in ["IMG_1.jpg", "IMG_3.jpg", "photo [edit].jpg"]:
        select(app, app.filenames.index(name))
        app.toggle_tag(TAG_OUTTAKE)

    app.move_outtakes()

    assert app.filenames == ["IMG_2.jpg", "IMG_2.NEF", "IMG_3.jpg"]
    assert sorted(os.listdir(folder / "OUTTAKES")) == ["IMG_1.NEF", "IMG_1.jpg", "IMG_3.jpg",
                                                       "photo [edit].jpg"]
    with Image.open(folder / "OUTTAKES" / "IMG_3.jpg") as kept:
        r, g, b = kept.getpixel((0, 0))
        assert b > 200 and r < 50  # still the blue earlier outtake, not overwritten (JPEG is lossy)
    assert app.tags == {"IMG_3.jpg": [TAG_OUTTAKE]}
    assert app.image_listbox.get(2) == "IMG_3.jpg [outtakes]"
    text = console(app)
    assert "3 file(s) moved" in text and "skipped" in text and "IMG_3.jpg" in text


def test_move_outtakes_without_tags(app, folder):
    app.open_workspace(str(folder))
    app.move_outtakes()
    assert "no files are currently tagged" in console(app)
    assert not (folder / "OUTTAKES").exists()


def test_move_raw_files(app, folder):
    app.open_workspace(str(folder))
    app.move_all_nef_to_raw_dir()
    assert sorted(os.listdir(folder / "RAW")) == ["IMG_1.NEF", "IMG_2.NEF"]
    assert app.filenames == ["IMG_1.jpg", "IMG_2.jpg", "IMG_3.jpg", "photo [edit].jpg"]
    assert "moved 2 NEF file(s)" in console(app)


def test_remove_all_tags(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_OUTTAKE)
    app.remove_all_tags()
    assert app.tags == {}
    assert not any("[outtakes]" in e for e in app.image_listbox.get(0, tk.END))
    assert "removed tags from 2 file(s)" in console(app)


def test_actions_need_an_open_folder(app):
    app.move_outtakes()
    app.move_all_nef_to_raw_dir()
    app.remove_all_tags()
    assert console(app).count("Please open a folder first.") == 3


# ---------- delete tag and "Run tags" ----------

def press(app, key):
    """Send a key press to the file list, like the user does."""
    app.image_listbox.focus_force()
    app.image_listbox.update()
    app.image_listbox.event_generate(f"<KeyPress-{key}>")
    app.image_listbox.update()


def test_keys_1_and_2_tag_outtake_and_delete(app, folder):
    app.open_workspace(str(folder))
    select(app, 2)                         # IMG_2.jpg
    press(app, "2")
    assert app.tags == {"IMG_2.jpg": [TAG_DELETE], "IMG_2.NEF": [TAG_DELETE]}
    assert app.image_listbox.get(3) == "IMG_2.NEF [delete]"
    assert app.image_listbox.itemcget(2, "fg") == app.TAG_COLORS[TAG_DELETE]

    press(app, "1")                        # switching to outtake replaces delete
    assert app.tags == {"IMG_2.jpg": [TAG_OUTTAKE], "IMG_2.NEF": [TAG_OUTTAKE]}
    assert app.image_listbox.itemcget(2, "fg") == app.TAG_COLORS[TAG_OUTTAKE]

    press(app, "1")                        # and pressing it again removes it
    assert app.tags == {}
    assert app.image_listbox.itemcget(2, "fg") == ""
    assert selected(app) == "IMG_2.jpg"


def test_run_tags_moves_outtakes_and_deletes(app, folder):
    app.open_workspace(str(folder))
    select(app, 0)                         # IMG_1.jpg (+ NEF)
    app.toggle_tag(TAG_DELETE)
    select(app, 4)                         # IMG_3.jpg
    app.toggle_tag(TAG_OUTTAKE)

    app.run_tags()

    assert sorted(os.listdir(folder / "DELETE")) == ["IMG_1.NEF", "IMG_1.jpg"]
    assert sorted(os.listdir(folder / "OUTTAKES")) == ["IMG_3.jpg"]
    assert app.filenames == ["IMG_2.jpg", "IMG_2.NEF", "photo [edit].jpg"]
    assert app.tags == {}
    text = console(app)
    assert "Move to DELETE: 2 file(s) moved" in text
    assert "Move to OUTTAKES: 1 file(s) moved" in text


def test_move_outtakes_leaves_delete_tags_alone(app, folder):
    app.open_workspace(str(folder))
    app.toggle_tag(TAG_DELETE)             # IMG_1.jpg (+ NEF)
    app.move_outtakes()
    assert not (folder / "DELETE").exists()
    assert app.tags == {"IMG_1.jpg": [TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}


def test_run_tags_without_tags(app, folder):
    app.open_workspace(str(folder))
    app.run_tags()
    assert "Run tags: no files are currently tagged" in console(app)



# ---------- "Open folder" menu ----------

def test_open_folder_menu_opens_current_folder(app, folder, monkeypatch):
    opened = []
    monkeypatch.setattr(main.fileops, "open_in_file_browser", opened.append)
    menubar = app.root.nametowidget(app.root.cget("menu"))
    labels = [menubar.entrycget(i, "label") if menubar.type(i) != "tearoff" else None
              for i in range(menubar.index("end") + 1)]
    assert "Open folder" in labels

    menubar.invoke(labels.index("Open folder"))
    assert opened == [] and "Please open a folder first." in console(app)

    app.open_workspace(str(folder))
    menubar.invoke(labels.index("Open folder"))
    assert opened == [str(folder)]


def test_open_folder_reports_errors(app, folder, monkeypatch):
    def fail(path):
        raise FileNotFoundError("xdg-open not found")
    monkeypatch.setattr(main.fileops, "open_in_file_browser", fail)
    app.open_workspace(str(folder))
    app.show_in_file_browser()
    assert "Could not open the file browser: xdg-open not found" in console(app)
