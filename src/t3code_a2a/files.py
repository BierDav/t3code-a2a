"""Task folders: incoming files in <task>/in, deliverables in <task>/out."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path

_EXTRA_TYPES = {
    ".wasm": "application/wasm",
    ".md": "text/markdown",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".ts": "text/x-typescript",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".py": "text/x-python",
    ".sh": "application/x-sh",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".gz": "application/gzip",
    ".tgz": "application/gzip",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def media_type_for(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _EXTRA_TYPES:
        return _EXTRA_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def safe_component(value: str, *, fallback: str = "file") -> str:
    """A single path component that cannot escape its folder."""
    name = _SAFE.sub("_", os.path.basename(value or "")).strip("._")
    return name[:120] or fallback


def task_dir_name(task_id: str) -> str:
    safe = safe_component(task_id, fallback="task")
    if safe != task_id:
        safe = f"{safe[:60]}-{hashlib.sha256(task_id.encode()).hexdigest()[:12]}"
    return safe


@dataclass
class SavedFile:
    path: Path
    media_type: str
    size: int


class TaskFolder:
    def __init__(self, root: Path, task_id: str) -> None:
        self.root = root / task_dir_name(task_id)
        self.input = self.root / "in"
        self.output = self.root / "out"

    def create(self) -> None:
        self.input.mkdir(parents=True, exist_ok=True)
        self.output.mkdir(parents=True, exist_ok=True)

    def save_input(self, filename: str | None, data: bytes, media_type: str | None) -> SavedFile:
        self.create()
        name = safe_component(filename or "", fallback="input")
        if "." not in name and media_type:
            ext = mimetypes.guess_extension(media_type) or ""
            name += ext
        target = self.input / name
        stem, suffix = os.path.splitext(name)
        n = 1
        while target.exists():
            n += 1
            target = self.input / f"{stem}-{n}{suffix}"
        target.write_bytes(data)
        return SavedFile(target, media_type or media_type_for(target), len(data))

    def outputs(self, max_bytes: int) -> tuple[list[SavedFile], list[str]]:
        """Regular files under out/ (no symlinks), and notes about files left out."""
        files: list[SavedFile] = []
        skipped: list[str] = []
        if not self.output.is_dir():
            return files, skipped
        base = self.output.resolve()
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames.sort()
            for fname in sorted(filenames):
                p = Path(dirpath) / fname
                rel = p.relative_to(base).as_posix()
                if p.is_symlink() or not p.is_file():
                    skipped.append(f"{rel}: not a regular file")
                    continue
                size = p.stat().st_size
                if size > max_bytes:
                    skipped.append(f"{rel}: {size} bytes is over the {max_bytes}-byte limit")
                    continue
                files.append(SavedFile(p, media_type_for(p), size))
        return files, skipped
