import os

import pytest

import fileops
from fileops import TAG_DELETE, TAG_OUTTAKE


def write(path, content=b"data"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def read(path):
    with open(path, "rb") as f:
        return f.read()


# ---------- tags ----------

def test_load_tags_missing_file_is_not_an_error(tmp_path):
    assert fileops.load_tags(str(tmp_path / "nope.json")) == ({}, "")


def test_load_tags_reports_corrupt_file(tmp_path):
    path = tmp_path / ".image_tags.json"
    path.write_text("{not json")
    tags, error = fileops.load_tags(str(path))
    assert tags == {}
    assert ".image_tags.json" in error


def test_load_tags_rejects_wrong_structure(tmp_path):
    path = tmp_path / "t.json"
    path.write_text("[1, 2]")
    tags, error = fileops.load_tags(str(path))
    assert tags == {} and error


def test_save_and_load_roundtrip_drops_empty(tmp_path):
    path = str(tmp_path / "t.json")
    fileops.save_tags(path, {"a.jpg": [TAG_OUTTAKE], "b.jpg": []})
    assert fileops.load_tags(path) == ({"a.jpg": [TAG_OUTTAKE]}, "")


def test_toggle_tag_tags_jpg_and_raw_together():
    tags = {}
    files = ["IMG_1.jpg", "IMG_1.NEF", "IMG_2.jpg"]
    group = fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_OUTTAKE)
    assert group == ["IMG_1.jpg", "IMG_1.NEF"]
    assert tags == {"IMG_1.jpg": [TAG_OUTTAKE], "IMG_1.NEF": [TAG_OUTTAKE]}

    fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_OUTTAKE)
    assert tags == {}


def test_toggle_tag_handles_brackets_in_names():
    tags = {}
    files = ["photo [edit].jpg", "photo.jpg"]
    fileops.toggle_tag(tags, files, "photo [edit].jpg", TAG_OUTTAKE)
    assert tags == {"photo [edit].jpg": [TAG_OUTTAKE]}


# ---------- move_verified ----------

def test_move_verified_moves_and_keeps_content(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "out" / "a.jpg"
    write(str(src), b"pixels")
    os.makedirs(dst.parent)
    assert fileops.move_verified(str(src), str(dst)) is True
    assert not src.exists() and read(dst) == b"pixels"


def test_move_verified_never_overwrites(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    write(str(src), b"new")
    write(str(dst), b"old")
    with pytest.raises(FileExistsError):
        fileops.move_verified(str(src), str(dst))
    assert read(src) == b"new" and read(dst) == b"old"


def test_move_verified_keeps_original_on_hash_mismatch(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    write(str(src), b"pixels")
    hashes = iter(["aaa", "bbb"])
    monkeypatch.setattr(fileops, "file_hash", lambda p: next(hashes))
    assert fileops.move_verified(str(src), str(dst)) is False
    assert src.exists() and not dst.exists()


# ---------- move_outtakes ----------

def test_move_outtakes_moves_tagged_only(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "bad.jpg"), b"bad")
    write(os.path.join(folder, "good.jpg"), b"good")
    tags = {"bad.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.moved == ["bad.jpg"] and not report.failed
    assert read(os.path.join(folder, "OUTTAKES", "bad.jpg")) == b"bad"
    assert os.path.exists(os.path.join(folder, "good.jpg"))
    assert tags == {}


def test_move_outtakes_does_not_overwrite_existing_outtake(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "OUTTAKES", "IMG_1.jpg"), b"earlier outtake")
    write(os.path.join(folder, "IMG_1.jpg"), b"new photo")
    tags = {"IMG_1.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.existing == ["IMG_1.jpg"] and report.moved == []
    assert read(os.path.join(folder, "OUTTAKES", "IMG_1.jpg")) == b"earlier outtake"
    assert read(os.path.join(folder, "IMG_1.jpg")) == b"new photo"
    assert tags == {"IMG_1.jpg": [TAG_OUTTAKE]}  # still tagged for a retry


def test_move_outtakes_keeps_tag_on_mismatch(tmp_path, monkeypatch):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    monkeypatch.setattr(fileops, "move_verified", lambda src, dst: False)
    tags = {"a.jpg": [TAG_OUTTAKE]}

    report = fileops.move_outtakes(folder, tags)

    assert report.mismatch == ["a.jpg"]
    assert tags == {"a.jpg": [TAG_OUTTAKE]}


def test_move_outtakes_drops_tags_of_missing_files(tmp_path):
    tags = {"gone.jpg": [TAG_OUTTAKE]}
    report = fileops.move_outtakes(str(tmp_path), tags)
    assert report.missing == ["gone.jpg"] and tags == {}


def test_move_outtakes_nothing_tagged_creates_no_folder(tmp_path):
    report = fileops.move_outtakes(str(tmp_path), {})
    assert report.moved == [] and not (tmp_path / "OUTTAKES").exists()


# ---------- RAW ----------

def test_raw_files_lists_only_nef_files(tmp_path):
    for name in ["a.NEF", "b.nef", "c.jpg"]:
        write(str(tmp_path / name))
    os.makedirs(tmp_path / "dir.nef")
    assert fileops.raw_files(str(tmp_path)) == ["a.NEF", "b.nef"]


def test_move_raw_files_does_not_overwrite(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "RAW", "a.nef"), b"old")
    write(os.path.join(folder, "a.nef"), b"new")
    write(os.path.join(folder, "b.nef"), b"b")

    report = fileops.move_raw_files(folder, ["a.nef", "b.nef"])

    assert report.moved == ["b.nef"] and report.existing == ["a.nef"]
    assert read(os.path.join(folder, "RAW", "a.nef")) == b"old"
    assert read(os.path.join(folder, "a.nef")) == b"new"
    assert read(os.path.join(folder, "RAW", "b.nef")) == b"b"


# ---------- navigation ----------

FILES = ["a.jpg", "a.NEF", "b.nef", "c.jpg", "d.nef"]


@pytest.mark.parametrize("idx, last_idx, expected", [
    (0, -1, 0),   # first file is viewable
    (3, 0, 3),    # click on a viewable file
    (1, 0, 3),    # arrow down onto RAW: skip all RAW files below
    (2, 3, 0),    # arrow up onto RAW: skip all RAW files above
    (4, 3, 3),    # arrow down onto the last RAW: stay where we were
])
def test_viewable_index(idx, last_idx, expected):
    assert fileops.viewable_index(FILES, idx, last_idx) == expected


def test_viewable_index_only_raw_files():
    assert fileops.viewable_index(["a.nef", "b.NEF"], 0, -1) == -1


def test_viewable_index_raw_at_start():
    assert fileops.viewable_index(["a.nef", "a.jpg"], 0, -1) == 1



# ---------- delete tag ----------

def test_toggle_tag_replaces_other_move_tag():
    tags = {"IMG_1.jpg": [TAG_OUTTAKE, "keep"], "IMG_1.NEF": [TAG_OUTTAKE]}
    files = ["IMG_1.jpg", "IMG_1.NEF"]
    fileops.toggle_tag(tags, files, "IMG_1.jpg", TAG_DELETE, replaces=[TAG_OUTTAKE])
    assert tags == {"IMG_1.jpg": ["keep", TAG_DELETE], "IMG_1.NEF": [TAG_DELETE]}


def test_move_tagged_delete_goes_to_delete_folder(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    write(os.path.join(folder, "b.jpg"))
    tags = {"a.jpg": [TAG_DELETE], "b.jpg": [TAG_OUTTAKE]}

    report = fileops.move_tagged(folder, tags, TAG_DELETE)

    assert report.moved == ["a.jpg"]
    assert os.listdir(os.path.join(folder, "DELETE")) == ["a.jpg"]
    assert tags == {"b.jpg": [TAG_OUTTAKE]}
    assert not os.path.exists(os.path.join(folder, "OUTTAKES"))


def test_move_tagged_removes_only_its_own_tag(tmp_path):
    folder = str(tmp_path)
    write(os.path.join(folder, "a.jpg"))
    tags = {"a.jpg": [TAG_DELETE, "other"]}
    fileops.move_tagged(folder, tags, TAG_DELETE)
    assert tags == {"a.jpg": ["other"]}



# ---------- file browser ----------

@pytest.fixture
def popen_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(fileops.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    return calls


def test_open_in_file_browser_linux(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "linux")
    fileops.open_in_file_browser("/photos")
    assert popen_calls[0][0] == ["xdg-open", "/photos"]


def test_open_in_file_browser_macos(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "darwin")
    fileops.open_in_file_browser("/photos")
    assert popen_calls[0][0] == ["open", "/photos"]


def test_open_in_file_browser_restores_library_path_when_frozen(monkeypatch, popen_calls):
    monkeypatch.setattr(fileops.sys, "platform", "linux")
    monkeypatch.setattr(fileops.sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIxyz")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    fileops.open_in_file_browser("/photos")
    env = popen_calls[0][1]["env"]
    assert env["LD_LIBRARY_PATH"] == "/usr/local/lib" and "LD_LIBRARY_PATH_ORIG" not in env
