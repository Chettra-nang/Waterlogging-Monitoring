# app_core/utils/media.py
"""
Helpers for organizing artifacts under MEDIA_ROOT and building per-field paths.
"""

from __future__ import annotations
import shutil
from pathlib import Path
from typing import Iterable, List

from django.conf import settings

REMOTE_PREFIXES = ("http://", "https://")


def media_root_path() -> Path:
    """Return MEDIA_ROOT as a Path, ensuring the directory exists."""
    root = Path(getattr(settings, "MEDIA_ROOT", "media"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def media_url_base() -> str:
    """Return MEDIA_URL without a trailing slash."""
    return getattr(settings, "MEDIA_URL", "/media/").rstrip("/")


def field_media_dir(field_id: int) -> Path:
    """Base folder for storing artifacts produced for a specific field."""
    return media_root_path() / "fields" / f"field_{field_id}"


def ensure_field_media_subdir(field_id: int, subdir: str) -> Path:
    """Return (and create) the per-field subdirectory for a given artifact type."""
    path = field_media_dir(field_id) / subdir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _clean_media_relative(path_or_url: str) -> str:
    """Strip MEDIA_URL or /media prefixes so we can resolve to MEDIA_ROOT."""
    rel = str(path_or_url or "")
    if not rel or rel.startswith(REMOTE_PREFIXES):
        return ""

    media_url = getattr(settings, "MEDIA_URL", "/media/")
    if rel.startswith(media_url):
        rel = rel[len(media_url):]

    rel = rel.lstrip("/").replace("\\", "/")
    while rel.startswith("media/"):
        rel = rel[6:]
    return rel


def resolve_media_path(path_or_url: str | Path) -> Path | None:
    """
    Convert a path, relative reference, or /media/... URL to an absolute Path.
    Returns None for remote (http/https) targets.
    """
    if not path_or_url:
        return None

    if isinstance(path_or_url, Path):
        return path_or_url if path_or_url.is_absolute() else (media_root_path() / path_or_url)

    ref = str(path_or_url)
    if ref.startswith(REMOTE_PREFIXES):
        return None

    rel = _clean_media_relative(ref)
    if rel:
        return media_root_path() / rel

    candidate = Path(ref)
    if candidate.is_absolute():
        return candidate

    return media_root_path() / ref.lstrip("/")


def media_url_from_path(path: Path | str) -> str:
    """Build a /media/... URL for an absolute or relative filesystem path."""
    if not path:
        return ""

    p = Path(path)
    try:
        rel = p.resolve().relative_to(media_root_path().resolve())
        rel_str = rel.as_posix()
    except Exception:
        rel_str = p.name

    return f"{media_url_base()}/{rel_str}".replace("//", "/")


def _dedupe_path(path: Path) -> Path:
    """If a file already exists, append a counter before the suffix."""
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    idx = 1
    while True:
        candidate = path.with_name(f"{stem}_{idx}{suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def move_to_field_subdir(field_id: int, src_path: Path | str, subdir: str) -> Path | None:
    """Move an existing file into fields/<id>/<subdir>/, returning the new Path."""
    src = resolve_media_path(src_path)
    if not src or not src.exists():
        return None

    dest_dir = ensure_field_media_subdir(field_id, subdir)
    dest = _dedupe_path(dest_dir / src.name)

    try:
        if src.resolve() == dest.resolve():
            return dest
    except Exception:
        pass

    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return dest


def copy_to_field_subdir(field_id: int, src_path: Path | str, subdir: str) -> Path | None:
    """Copy a file into the per-field folder, keeping the original intact."""
    src = resolve_media_path(src_path)
    if not src or not src.exists():
        return None

    dest_dir = ensure_field_media_subdir(field_id, subdir)
    dest = _dedupe_path(dest_dir / src.name)

    try:
        if src.resolve() == dest.resolve():
            return dest
    except Exception:
        pass

    shutil.copy2(str(src), str(dest))
    return dest


def candidate_media_paths(path_or_url: str | Path) -> List[Path]:
    """
    Generate likely filesystem paths for a stored artifact reference.
    Useful when job results may contain legacy relative strings.
    """
    if not path_or_url:
        return []

    if isinstance(path_or_url, Path):
        refs: Iterable[str | Path] = (path_or_url,)
    else:
        refs = (
            path_or_url,
            _clean_media_relative(path_or_url),
            str(path_or_url).lstrip("/"),
        )

    candidates: List[Path] = []
    for ref in refs:
        if not ref or isinstance(ref, str) and ref.startswith(REMOTE_PREFIXES):
            continue
        p = Path(ref)
        if p.is_absolute():
            if p not in candidates:
                candidates.append(p)
            continue
        candidate = media_root_path() / p
        if candidate not in candidates:
            candidates.append(candidate)

    return candidates


__all__ = [
    "media_root_path",
    "media_url_from_path",
    "field_media_dir",
    "ensure_field_media_subdir",
    "resolve_media_path",
    "move_to_field_subdir",
    "copy_to_field_subdir",
    "candidate_media_paths",
]
