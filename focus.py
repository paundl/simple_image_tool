"""Trace a subfolder inside a big folder: do its photos occur anywhere else in the big folder?

Purely local, independent of the library, and read-only. The optional collect step copies files
into a new folder; nothing is ever moved, changed or deleted in the source folders.
"""
import json
import os
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import fileops
from library import Cancel, Cancelled, FileEntry, Progress, iter_media, keep_rank

ONLY_HERE, SHARED, ECHO, OTHER = "only", "shared", "echo", "other"
MANIFEST = "collection_sources.json"


@dataclass
class FocusFile:
    path: str                                            # relative to the big folder
    size: int
    copies: List[str] = field(default_factory=list)      # identical files outside the focus folder
    inside: List[str] = field(default_factory=list)      # identical files elsewhere inside the focus folder


@dataclass
class FocusReport:
    folder: str
    focus: str                                           # relative path of the subfolder
    focus_files: List[FocusFile] = field(default_factory=list)
    files: List[FileEntry] = field(default_factory=list)  # every file of the big folder, for the treemap
    unreadable: List[str] = field(default_factory=list)
    mixed_folders: List[str] = field(default_factory=list)   # unused here, the treemap code expects it
    total: int = 0

    @property
    def with_copies(self) -> List[FocusFile]:
        return [f for f in self.focus_files if f.copies]

    @property
    def only_here(self) -> int:
        return len(self.focus_files) - len(self.with_copies)

    @property
    def copy_files(self) -> int:
        """Files outside the subfolder that are copies of its photos."""
        return len({c for f in self.focus_files for c in f.copies})

    @property
    def internal_duplicates(self) -> int:
        return sum(1 for f in self.focus_files if f.inside)

    @property
    def folders(self) -> List[Tuple[str, int]]:
        """Folders outside the subfolder that hold copies, with the number of subfolder photos found there."""
        count: Counter = Counter()
        for f in self.focus_files:
            for d in {os.path.dirname(c) or "." for c in f.copies}:
                count[d] += 1
        return sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))

    @property
    def verdict(self) -> str:
        n = len(self.focus_files)
        if n == 0:
            return "The subfolder holds no photos or videos."
        if not self.with_copies:
            return f"Unique: none of the {n} files of '{self.focus}' occurs anywhere else in this folder"
        return (f"{len(self.with_copies)} of {n} files of '{self.focus}' also exist elsewhere "
                f"({self.copy_files} copies in {len(self.folders)} folder(s))")


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


def trace_subfolder(folder: str, focus: str, progress: Optional[Progress] = None,
                    cancel: Optional[Cancel] = None) -> FocusReport:
    """Find the copies of every photo of `focus` (a subfolder of `folder`) in the rest of `folder`."""
    folder, focus = os.path.normpath(folder), os.path.normpath(focus)
    if not _inside(focus, folder) or focus == folder:
        raise ValueError("The subfolder must be inside the big folder.")
    report = FocusReport(folder=folder, focus=os.path.relpath(focus, folder))
    sizes: Dict[str, int] = {}
    for p in iter_media(folder):
        try:
            sizes[p] = os.stat(p).st_size
        except OSError:
            report.unreadable.append(os.path.relpath(p, folder))
    focus_paths = [p for p in sizes if _inside(p, focus)]
    focus_sizes = {sizes[p] for p in focus_paths}
    todo = [p for p in sizes if sizes[p] in focus_sizes]      # a hash only matters for these sizes
    hashes: Dict[str, str] = {}
    for i, p in enumerate(todo):
        if cancel and cancel():
            raise Cancelled()
        if progress:
            progress(i, len(todo))
        digest = fileops.file_hash(p)
        if digest:
            hashes[p] = digest
        else:
            report.unreadable.append(os.path.relpath(p, folder))
    if progress:
        progress(len(todo), len(todo))

    outside: Dict[Tuple[int, str], List[str]] = defaultdict(list)
    inside: Dict[Tuple[int, str], List[str]] = defaultdict(list)
    for p, digest in hashes.items():
        (inside if _inside(p, focus) else outside)[(sizes[p], digest)].append(p)

    rel = lambda p: os.path.relpath(p, folder)
    echoes: Set[str] = set()
    shared: Set[str] = set()
    for p in sorted(focus_paths, key=rel):
        entry = FocusFile(rel(p), sizes[p])
        if p in hashes:
            key = (sizes[p], hashes[p])
            entry.copies = sorted(rel(c) for c in outside.get(key, []))
            entry.inside = sorted(rel(c) for c in inside[key] if c != p)
            echoes.update(outside.get(key, []))
            if entry.copies:
                shared.add(p)
        report.focus_files.append(entry)
    for p, size in sizes.items():
        status = ONLY_HERE if _inside(p, focus) else OTHER
        if p in shared:
            status = SHARED
        elif p in echoes:
            status = ECHO
        report.files.append(FileEntry(rel(p), size, status))
    report.files.sort(key=lambda f: f.path)
    report.total = len(sizes)
    return report


@dataclass
class CollectReport:
    target: str
    copied: List[str] = field(default_factory=list)       # names in the target folder
    skipped_duplicates: int = 0
    errors: List[Tuple[str, str]] = field(default_factory=list)


def collect_sources(report: FocusReport, whole_folders: bool = True) -> List[str]:
    """Absolute paths that a collection would look at: the subfolder (recursive) plus, for every folder
    that holds a copy, its media files (only the copies themselves if whole_folders is False)."""
    root = report.folder
    paths = {os.path.join(root, f.path) for f in report.focus_files}
    for d, _ in report.folders:
        abs_dir = os.path.join(root, d)
        if whole_folders:
            paths.update(p for p in iter_media(abs_dir) if os.path.dirname(p) == os.path.normpath(abs_dir))
    if not whole_folders:
        paths.update(os.path.join(root, c) for f in report.focus_files for c in f.copies)
    return sorted(paths)


def collect_unique(report: FocusReport, target: str, whole_folders: bool = True,
                   progress: Optional[Progress] = None, cancel: Optional[Cancel] = None) -> CollectReport:
    """Copy the files of collect_sources() into `target`, one copy per identical content.
    Originals stay untouched, nothing is overwritten, every copy is verified by its hash, and a
    collection_sources.json in the target says where each file came from."""
    root, target = os.path.normpath(report.folder), os.path.normpath(target)
    if _inside(target, root) or _inside(root, target):
        raise ValueError("The target folder must be outside the folder that is searched.")
    if os.path.isdir(target) and os.listdir(target):
        raise ValueError("The target folder must be empty.")
    sources = collect_sources(report, whole_folders)
    sizes = {}
    for p in sources:
        try:
            sizes[p] = os.stat(p).st_size
        except OSError:
            pass
    size_count = Counter(sizes.values())
    result = CollectReport(target)
    seen: Set[Tuple[int, str]] = set()
    os.makedirs(target, exist_ok=True)
    used: Set[str] = set()
    manifest: Dict[str, str] = {}
    ordered = sorted(sizes, key=lambda p: keep_rank(os.path.relpath(p, root)))
    for i, p in enumerate(ordered):
        if cancel and cancel():
            raise Cancelled()
        if progress:
            progress(i, len(ordered))
        before = fileops.file_hash(p)
        if not before:
            result.errors.append((os.path.relpath(p, root), "unreadable"))
            continue
        key = (sizes[p], before)
        if key in seen:
            result.skipped_duplicates += 1
            continue
        name = os.path.basename(p)
        stem, ext = os.path.splitext(name)
        n = 1
        while name.lower() in used or os.path.lexists(os.path.join(target, name)):
            n += 1
            name = f"{stem}_{n}{ext}"
        dst = os.path.join(target, name)
        try:
            shutil.copy2(p, dst)
            if fileops.file_hash(dst) != before:
                os.remove(dst)
                result.errors.append((os.path.relpath(p, root), "copy did not verify"))
                continue
        except OSError as e:
            result.errors.append((os.path.relpath(p, root), str(e)))
            continue
        seen.add(key)
        used.add(name.lower())
        manifest[name] = os.path.relpath(p, root)
        result.copied.append(name)
    if progress:
        progress(len(ordered), len(ordered))
    with open(os.path.join(target, MANIFEST), "w", encoding="utf-8") as f:
        json.dump({"source_folder": root, "files": manifest}, f, indent=1, ensure_ascii=False)
    return result
