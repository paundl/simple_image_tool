"""File operations of the image tool, kept free of any UI code so they can be tested."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Tuple

Tags = Dict[str, List[str]]

TAG_OUTTAKE = "outtakes"
TAG_DELETE = "delete"
OUTTAKES_DIRNAME = "OUTTAKES"
DELETE_DIRNAME = "DELETE"
# Tags that move a file: tag -> sub folder it is moved into by "Move files".
# A file can carry only one of them.
TAG_FOLDERS = {TAG_OUTTAKE: OUTTAKES_DIRNAME, TAG_DELETE: DELETE_DIRNAME}
RAW_DIRNAME = "RAW"
RAW_EXTENSION = ".nef"


def file_hash(filepath: str) -> str:
    """SHA-1 of a file, or "" if it cannot be read."""
    sha1 = hashlib.sha1()
    try:
        with open(filepath, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b""):
                sha1.update(chunk)
        return sha1.hexdigest()
    except OSError:
        return ""


def open_in_file_browser(path: str):
    """Show a folder in the system file browser (raises OSError if that fails)."""
    if sys.platform == "win32":
        os.startfile(path)  # Explorer
        return
    command = ["open", path] if sys.platform == "darwin" else ["xdg-open", path]
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        # The PyInstaller executable points LD_LIBRARY_PATH at its bundled libraries,
        # which can break the system file manager: give it the original value back.
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            env.pop("LD_LIBRARY_PATH", None)
        else:
            env["LD_LIBRARY_PATH"] = original
    subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- tags ----------

def load_tags(path: str) -> Tuple[Tags, str]:
    """Read a tags file. Returns (tags, error); a missing file is not an error."""
    try:
        with open(path, 'r') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as e:
        return {}, f"Could not read {os.path.basename(path)}: {e}"
    if not isinstance(data, dict):
        return {}, f"Ignoring {os.path.basename(path)}: unexpected content"
    tags = {k: [t for t in v if isinstance(t, str)]
            for k, v in data.items() if isinstance(k, str) and isinstance(v, list)}
    return tags, ""


def save_tags(path: str, tags: Tags):
    """Write the tags file (raises OSError). Files without tags are left out."""
    with open(path, 'w') as f:
        json.dump({k: v for k, v in tags.items() if v}, f, indent=2)


def toggle_tag(tags: Tags, filenames: List[str], filename: str, tag: str,
               replaces: Iterable[str] = ()) -> List[str]:
    """Toggle `tag` on `filename` and on every file sharing its base name
    (so IMG_1.jpg and IMG_1.NEF are tagged together). When the tag is added,
    the tags in `replaces` are removed from the group.
    Returns the names of all files that belong to the group."""
    base = os.path.splitext(filename)[0]
    add = tag not in tags.get(filename, [])
    group = [f for f in filenames if os.path.splitext(f)[0] == base]
    for fname in group:
        file_tags = tags.setdefault(fname, [])
        if add:
            file_tags[:] = [t for t in file_tags if t not in replaces]
            if tag not in file_tags:
                file_tags.append(tag)
        elif tag in file_tags:
            file_tags.remove(tag)
        if not file_tags:
            del tags[fname]
    return group


# ---------- navigation ----------

def is_raw(filename: str) -> bool:
    return filename.lower().endswith(RAW_EXTENSION)


def viewable_index(filenames: List[str], idx: int, last_idx: int) -> int:
    """Where the selection should go when `idx` was selected coming from `last_idx`.
    RAW files have no preview, so they are skipped in the direction of the movement.
    If only RAW files lie in that direction, `last_idx` is returned (-1 = nothing shown yet)."""
    direction = 1 if idx > last_idx else -1
    while is_raw(filenames[idx]):
        idx += direction
        if not 0 <= idx < len(filenames):
            return last_idx
    return idx


# ---------- moving files ----------

@dataclass
class MoveReport:
    moved: List[str] = field(default_factory=list)      # moved successfully
    existing: List[str] = field(default_factory=list)   # skipped: name already taken in target dir
    mismatch: List[str] = field(default_factory=list)   # copy did not verify, original kept
    missing: List[str] = field(default_factory=list)    # source file no longer exists
    errors: List[Tuple[str, str]] = field(default_factory=list)  # (filename, message)

    @property
    def failed(self) -> List[str]:
        """Files that are still in the source folder."""
        return self.existing + self.mismatch + [name for name, _ in self.errors]


def move_verified(src: str, dst: str) -> bool:
    """Copy src to dst, compare SHA-1 hashes and only then delete src.
    On a mismatch the copy is removed again and False is returned.
    Never overwrites dst (raises FileExistsError)."""
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    before = file_hash(src)
    shutil.copy2(src, dst)
    if before and before == file_hash(dst):
        os.remove(src)
        return True
    try:
        os.remove(dst)
    except OSError:
        pass
    return False


def _untag(tags: Tags, name: str, tag: str):
    file_tags = tags.get(name, [])
    if tag in file_tags:
        file_tags.remove(tag)
    if not file_tags:
        tags.pop(name, None)


def tagged_files(tags: Tags, tag: str) -> List[str]:
    return sorted(f for f, t in tags.items() if tag in t)


def move_tagged(folder: str, tags: Tags, tag: str) -> MoveReport:
    """Move every file carrying `tag` into its folder from TAG_FOLDERS, verified by hash.
    Tags of moved and missing files are removed from `tags`; files that could
    not be moved keep their tag so they can be retried."""
    report = MoveReport()
    to_move = tagged_files(tags, tag)
    if not to_move:
        return report
    target = os.path.join(folder, TAG_FOLDERS[tag])
    os.makedirs(target, exist_ok=True)
    for name in to_move:
        src = os.path.join(folder, name)
        dst = os.path.join(target, name)
        if not os.path.isfile(src):
            report.missing.append(name)
            _untag(tags, name, tag)
            continue
        if os.path.lexists(dst):
            report.existing.append(name)
            continue
        try:
            if move_verified(src, dst):
                report.moved.append(name)
                _untag(tags, name, tag)
            else:
                report.mismatch.append(name)
        except OSError as e:
            report.errors.append((name, str(e)))
    return report


def move_outtakes(folder: str, tags: Tags) -> MoveReport:
    return move_tagged(folder, tags, TAG_OUTTAKE)


def raw_files(folder: str) -> List[str]:
    """NEF files directly inside `folder`, sorted."""
    return sorted((f for f in os.listdir(folder)
                   if f.lower().endswith(RAW_EXTENSION) and os.path.isfile(os.path.join(folder, f))),
                  key=str.casefold)


def move_raw_files(folder: str, names: List[str]) -> MoveReport:
    """Move the given files into folder/RAW, never overwriting a file there."""
    report = MoveReport()
    target = os.path.join(folder, RAW_DIRNAME)
    os.makedirs(target, exist_ok=True)
    for name in names:
        src = os.path.join(folder, name)
        dst = os.path.join(target, name)
        if not os.path.isfile(src):
            report.missing.append(name)
            continue
        if os.path.lexists(dst):
            report.existing.append(name)
            continue
        try:
            # same file system (sub folder), so this is a rename, not a copy
            shutil.move(src, dst)
            report.moved.append(name)
        except OSError as e:
            report.errors.append((name, str(e)))
    return report
