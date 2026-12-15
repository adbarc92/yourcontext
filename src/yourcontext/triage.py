"""Deterministic Stage 0 triage scanner: parallel SHA-256, safe zip inspection, and bucketing."""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import struct
import uuid
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from yourcontext.config import TriageConfig, load_config
from yourcontext.db import AdapterBucket, ManifestDB, ManifestEntry, TriageRun
from yourcontext.progress import ProgressCallback
from yourcontext.vault import resolve_vault_paths

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming buffer
MIN_ZIP_BOMB_BYTES = 10 * 1024 * 1024  # 10 MiB floor before ratio check applies

ANTHROPIC_EXPORT_FILENAMES: frozenset[str] = frozenset(
    {"conversations.json", "projects.json", "memories.json", "users.json"}
)

NON_ZIP_ARCHIVE_EXTS: frozenset[str] = frozenset(
    {".7z", ".rar", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".tar.gz", ".tar.bz2", ".tar.xz"}
)

DOCUMENT_EXTS: frozenset[str] = frozenset(
    {".pdf", ".docx", ".doc", ".rtf", ".html", ".htm", ".md", ".txt", ".org", ".rst"}
)

ARTIFACT_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".sql",
        ".sh",
        ".ps1",
        ".css",
        ".scss",
        ".xml",
        ".csv",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".rs",
        ".go",
        ".java",
        ".cs",
    }
)

TEXT_TOKEN_EXTS: frozenset[str] = (
    (DOCUMENT_EXTS - {".pdf", ".docx", ".doc"})
    | ARTIFACT_EXTS
    | {".log", ".ini", ".cfg", ".env"}
)


@dataclass(frozen=True)
class BucketStats:
    """Aggregate count and byte total for a bucket or extension."""

    count: int
    total_bytes: int
    unique_bytes: int


@dataclass(frozen=True)
class TriageSummary:
    """In-memory summary produced by `run_triage`."""

    run_id: str
    total_entries: int
    total_bytes: int
    unique_bytes: int
    duplicate_bytes: int
    duplicate_count: int
    warning_count: int
    estimated_text_tokens: int
    by_extension: dict[str, BucketStats]
    by_bucket: dict[str, BucketStats]
    non_zip_archives: list[str]
    noise_dir_bytes: int


@dataclass(frozen=True)
class _RawRecord:
    input_root: str
    relpath: str
    container_relpath: str | None
    is_zip_member: bool
    extension: str
    size_bytes: int
    sha256: str | None
    mtime_iso: str | None
    adapter_bucket: AdapterBucket
    is_noise_dir: bool
    token_estimate: int
    warning: str | None


def _extract_extension(name: str) -> str:
    lower = name.lower()
    for compound in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if lower.endswith(compound):
            return compound
    suffix = Path(lower).suffix
    return suffix if suffix else "(none)"


def _in_noise_dir(relpath_posix: str, noise_dirs_lower: frozenset[str]) -> bool:
    parts = PurePosixPath(relpath_posix).parts[:-1]
    return any(part.lower() in noise_dirs_lower for part in parts)


def _classify_path(
    relpath_posix: str,
    extension: str,
    *,
    is_zip_member: bool,
    zip_is_anthropic_export: bool,
    noise_dirs_lower: frozenset[str],
    input_root_name_lower: str = "",
) -> tuple[AdapterBucket, bool]:
    if _in_noise_dir(relpath_posix, noise_dirs_lower):
        return ("noise_dir", True)

    filename = PurePosixPath(relpath_posix).name
    filename_lower = filename.lower()
    parts_lower = [p.lower() for p in PurePosixPath(relpath_posix).parts]
    if input_root_name_lower:
        parts_lower = [input_root_name_lower, *parts_lower]

    if is_zip_member and extension == ".zip":
        return ("archive_unpacked_later", False)

    if extension in NON_ZIP_ARCHIVE_EXTS:
        return ("archive_unpacked_later", False)

    if filename_lower in ANTHROPIC_EXPORT_FILENAMES or (
        zip_is_anthropic_export and extension == ".json"
    ):
        return ("anthropic_export", False)

    if filename_lower == "claude.md" or (
        (".claude" in parts_lower or "memory" in parts_lower)
        and extension in {".md", ".jsonl"}
    ):
        return ("claude_code", False)

    if extension in DOCUMENT_EXTS:
        return ("document", False)

    if extension in ARTIFACT_EXTS:
        return ("artifact", False)

    return ("binary_asset", False)


def _estimate_tokens(extension: str, size_bytes: int, bucket: AdapterBucket) -> int:
    if bucket in {"noise_dir", "unreadable", "binary_asset", "archive_unpacked_later"}:
        return 0
    if extension in TEXT_TOKEN_EXTS and size_bytes > 0:
        return max(1, int(size_bytes / 3.5))
    return 0


def _mtime_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def _zip_date_to_iso(dt_tuple: tuple[int, int, int, int, int, int]) -> str | None:
    try:
        return datetime(*dt_tuple, tzinfo=UTC).isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def _hash_file_streaming(path: Path) -> tuple[str, int, str]:
    stat = path.stat()
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest(), stat.st_size, _mtime_to_iso(stat.st_mtime)


def _is_zip_slip(member_name: str) -> bool:
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        return True
    parts = PurePosixPath(normalized).parts
    return any(part == ".." for part in parts)


def _inspect_zip_file(
    path: Path,
    input_root: str,
    relpath_posix: str,
    config: TriageConfig,
    noise_dirs_lower: frozenset[str],
) -> list[_RawRecord]:
    try:
        stat = path.stat()
        mtime_iso = _mtime_to_iso(stat.st_mtime)
        size_bytes = stat.st_size
    except OSError:
        return [
            _RawRecord(
                input_root=input_root,
                relpath=relpath_posix,
                container_relpath=None,
                is_zip_member=False,
                extension=".zip",
                size_bytes=0,
                sha256=None,
                mtime_iso=None,
                adapter_bucket="unreadable",
                is_noise_dir=False,
                token_estimate=0,
                warning="unreadable_io",
            )
        ]

    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            if not infos:
                digest, actual_size, mtime_iso = _hash_file_streaming(path)
                return [
                    _RawRecord(
                        input_root=input_root,
                        relpath=relpath_posix,
                        container_relpath=None,
                        is_zip_member=False,
                        extension=".zip",
                        size_bytes=actual_size,
                        sha256=digest,
                        mtime_iso=mtime_iso,
                        adapter_bucket="binary_asset",
                        is_noise_dir=False,
                        token_estimate=0,
                        warning=None,
                    )
                ]
            if len(infos) > config.max_zip_members:
                return [
                    _RawRecord(
                        input_root=input_root,
                        relpath=relpath_posix,
                        container_relpath=None,
                        is_zip_member=False,
                        extension=".zip",
                        size_bytes=size_bytes,
                        sha256=None,
                        mtime_iso=mtime_iso,
                        adapter_bucket="unreadable",
                        is_noise_dir=False,
                        token_estimate=0,
                        warning="zip_bomb",
                    )
                ]

            total_uncompressed = sum(i.file_size for i in infos)
            total_compressed = sum(i.compress_size for i in infos)
            max_stream_ratio_bytes = max(
                MIN_ZIP_BOMB_BYTES,
                int(max(total_compressed, 1) * config.max_zip_ratio),
            )
            ratio_exceeded = total_uncompressed > MIN_ZIP_BOMB_BYTES and (
                (
                    total_compressed > 0
                    and (total_uncompressed / total_compressed) > config.max_zip_ratio
                )
                or total_compressed == 0
            )
            if total_uncompressed > config.max_zip_uncompressed_bytes or ratio_exceeded:
                return [
                    _RawRecord(
                        input_root=input_root,
                        relpath=relpath_posix,
                        container_relpath=None,
                        is_zip_member=False,
                        extension=".zip",
                        size_bytes=size_bytes,
                        sha256=None,
                        mtime_iso=mtime_iso,
                        adapter_bucket="unreadable",
                        is_noise_dir=False,
                        token_estimate=0,
                        warning="zip_bomb",
                    )
                ]

            member_names_lower = {
                PurePosixPath(i.filename.replace("\\", "/")).name.lower() for i in infos
            }
            zip_is_anthropic = bool(member_names_lower & ANTHROPIC_EXPORT_FILENAMES)

            records: list[_RawRecord] = []
            cumulative_read = 0
            for info in infos:
                member_posix = info.filename.replace("\\", "/")
                ext = _extract_extension(member_posix)
                if _is_zip_slip(member_posix):
                    records.append(
                        _RawRecord(
                            input_root=input_root,
                            relpath=member_posix,
                            container_relpath=relpath_posix,
                            is_zip_member=True,
                            extension=ext,
                            size_bytes=info.file_size,
                            sha256=None,
                            mtime_iso=_zip_date_to_iso(info.date_time),
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="zip_slip",
                        )
                    )
                    continue

                if info.flag_bits & 0x1:
                    records.append(
                        _RawRecord(
                            input_root=input_root,
                            relpath=member_posix,
                            container_relpath=relpath_posix,
                            is_zip_member=True,
                            extension=ext,
                            size_bytes=info.file_size,
                            sha256=None,
                            mtime_iso=_zip_date_to_iso(info.date_time),
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="password_zip",
                        )
                    )
                    continue

                try:
                    hasher = hashlib.sha256()
                    actual_size = 0
                    with zf.open(info, "r") as stream:
                        while chunk := stream.read(CHUNK_SIZE):
                            actual_size += len(chunk)
                            cumulative_read += len(chunk)
                            if (
                                cumulative_read > config.max_zip_uncompressed_bytes
                                or cumulative_read > max_stream_ratio_bytes
                            ):
                                raise OverflowError("zip_bomb")
                            hasher.update(chunk)
                    digest = hasher.hexdigest()
                except OverflowError:
                    return [
                        _RawRecord(
                            input_root=input_root,
                            relpath=relpath_posix,
                            container_relpath=None,
                            is_zip_member=False,
                            extension=".zip",
                            size_bytes=size_bytes,
                            sha256=None,
                            mtime_iso=mtime_iso,
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="zip_bomb",
                        )
                    ]
                except NotImplementedError:
                    records.append(
                        _RawRecord(
                            input_root=input_root,
                            relpath=member_posix,
                            container_relpath=relpath_posix,
                            is_zip_member=True,
                            extension=ext,
                            size_bytes=info.file_size,
                            sha256=None,
                            mtime_iso=_zip_date_to_iso(info.date_time),
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="other_warning",
                        )
                    )
                    continue
                except RuntimeError:
                    records.append(
                        _RawRecord(
                            input_root=input_root,
                            relpath=member_posix,
                            container_relpath=relpath_posix,
                            is_zip_member=True,
                            extension=ext,
                            size_bytes=info.file_size,
                            sha256=None,
                            mtime_iso=_zip_date_to_iso(info.date_time),
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="password_zip",
                        )
                    )
                    continue
                except (
                    zipfile.BadZipFile,
                    OSError,
                    zlib.error,
                    EOFError,
                    lzma.LZMAError,
                    struct.error,
                ):
                    records.append(
                        _RawRecord(
                            input_root=input_root,
                            relpath=member_posix,
                            container_relpath=relpath_posix,
                            is_zip_member=True,
                            extension=ext,
                            size_bytes=info.file_size,
                            sha256=None,
                            mtime_iso=_zip_date_to_iso(info.date_time),
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="corrupt_zip",
                        )
                    )
                    continue

                bucket, is_noise = _classify_path(
                    member_posix,
                    ext,
                    is_zip_member=True,
                    zip_is_anthropic_export=zip_is_anthropic,
                    noise_dirs_lower=noise_dirs_lower,
                    input_root_name_lower=Path(input_root).name.lower(),
                )
                records.append(
                    _RawRecord(
                        input_root=input_root,
                        relpath=member_posix,
                        container_relpath=relpath_posix,
                        is_zip_member=True,
                        extension=ext,
                        size_bytes=actual_size,
                        sha256=digest,
                        mtime_iso=_zip_date_to_iso(info.date_time),
                        adapter_bucket=bucket,
                        is_noise_dir=is_noise,
                        token_estimate=_estimate_tokens(ext, actual_size, bucket),
                        warning=None,
                    )
                )
            return records
    except (zipfile.BadZipFile, EOFError, struct.error, ValueError):
        return [
            _RawRecord(
                input_root=input_root,
                relpath=relpath_posix,
                container_relpath=None,
                is_zip_member=False,
                extension=".zip",
                size_bytes=size_bytes,
                sha256=None,
                mtime_iso=mtime_iso,
                adapter_bucket="unreadable",
                is_noise_dir=False,
                token_estimate=0,
                warning="corrupt_zip",
            )
        ]
    except OSError:
        return [
            _RawRecord(
                input_root=input_root,
                relpath=relpath_posix,
                container_relpath=None,
                is_zip_member=False,
                extension=".zip",
                size_bytes=size_bytes,
                sha256=None,
                mtime_iso=mtime_iso,
                adapter_bucket="unreadable",
                is_noise_dir=False,
                token_estimate=0,
                warning="unreadable_io",
            )
        ]


def _scan_single_file(
    file_path: Path,
    input_root: str,
    relpath_posix: str,
    config: TriageConfig,
    noise_dirs_lower: frozenset[str],
) -> list[_RawRecord]:
    ext = _extract_extension(relpath_posix)
    is_noise = _in_noise_dir(relpath_posix, noise_dirs_lower)

    if ext == ".zip" and not is_noise:
        return _inspect_zip_file(file_path, input_root, relpath_posix, config, noise_dirs_lower)

    try:
        digest, size_bytes, mtime_iso = _hash_file_streaming(file_path)
    except OSError:
        return [
            _RawRecord(
                input_root=input_root,
                relpath=relpath_posix,
                container_relpath=None,
                is_zip_member=False,
                extension=ext,
                size_bytes=0,
                sha256=None,
                mtime_iso=None,
                adapter_bucket="unreadable",
                is_noise_dir=is_noise,
                token_estimate=0,
                warning="unreadable_io",
            )
        ]

    bucket, is_noise_flag = _classify_path(
        relpath_posix,
        ext,
        is_zip_member=False,
        zip_is_anthropic_export=False,
        noise_dirs_lower=noise_dirs_lower,
        input_root_name_lower=Path(input_root).name.lower(),
    )
    return [
        _RawRecord(
            input_root=input_root,
            relpath=relpath_posix,
            container_relpath=None,
            is_zip_member=False,
            extension=ext,
            size_bytes=size_bytes,
            sha256=digest,
            mtime_iso=mtime_iso,
            adapter_bucket=bucket,
            is_noise_dir=is_noise_flag,
            token_estimate=_estimate_tokens(ext, size_bytes, bucket),
            warning=None,
        )
    ]


def run_triage(
    input_paths: Sequence[Path],
    vault_dir: Path,
    config: TriageConfig | None = None,
    *,
    workers: int | None = None,
    on_progress: ProgressCallback | None = None,
) -> TriageSummary:
    """Scan *input_paths* read-only, deduplicate by SHA-256, and populate `manifest.sqlite`.

    *on_progress* (if given) is called as `(completed, total, relpath)` after each discovered
    file finishes scanning, ending with `(total, total, ...)` whenever any files were found.
    """
    paths = resolve_vault_paths(vault_dir)
    effective_config = config
    if effective_config is None:
        if paths.config_path.is_file():
            effective_config = load_config(paths.config_path).triage
        else:
            effective_config = TriageConfig()

    noise_dirs_lower = frozenset(d.lower() for d in effective_config.noise_dirs)
    resolved_inputs: list[Path] = []
    for p in input_paths:
        try:
            rp = p.resolve()
        except (OSError, RuntimeError):
            rp = p.absolute()
        if not rp.exists():
            raise FileNotFoundError(f"Input path does not exist: {rp}")
        resolved_inputs.append(rp)

    # Discover candidate file tasks (strictly read-only, skipping symlinks & NTFS junctions)
    work_items: list[tuple[Path, str, str]] = []
    walk_warnings: list[_RawRecord] = []

    for root in resolved_inputs:
        root_str = str(root)
        if root.is_file():
            work_items.append((root, root_str, root.name))
            continue

        def _on_walk_error(err: OSError, _root: Path = root, _root_str: str = root_str) -> None:
            bad = getattr(err, "filename", None)
            rel = "(unreadable_dir)"
            if bad:
                try:
                    rel = Path(str(bad)).relative_to(_root).as_posix()
                except ValueError:
                    rel = "(unreadable_dir)"
            walk_warnings.append(
                _RawRecord(
                    input_root=_root_str,
                    relpath=rel,
                    container_relpath=None,
                    is_zip_member=False,
                    extension="(none)",
                    size_bytes=0,
                    sha256=None,
                    mtime_iso=None,
                    adapter_bucket="unreadable",
                    is_noise_dir=False,
                    token_estimate=0,
                    warning="unreadable_io",
                )
            )

        visited_dirs: set[tuple[int, int]] = set()
        for dirpath, dirnames, filenames in root.walk(
            on_error=_on_walk_error, follow_symlinks=False
        ):
            try:
                dir_stat = dirpath.stat()
                if dir_stat.st_dev and dir_stat.st_ino:
                    key = (dir_stat.st_dev, dir_stat.st_ino)
                    if key in visited_dirs:
                        dirnames.clear()
                        continue
                    visited_dirs.add(key)
            except OSError:
                pass

            safe_dirs: list[str] = []
            for dname in dirnames:
                dpath = dirpath / dname
                try:
                    if dpath.is_symlink() or dpath.is_junction():
                        continue
                except OSError:
                    try:
                        drel = dpath.relative_to(root).as_posix()
                    except ValueError:
                        drel = "(unreadable_dir)"
                    walk_warnings.append(
                        _RawRecord(
                            input_root=root_str,
                            relpath=drel,
                            container_relpath=None,
                            is_zip_member=False,
                            extension="(none)",
                            size_bytes=0,
                            sha256=None,
                            mtime_iso=None,
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="unreadable_io",
                        )
                    )
                    continue
                safe_dirs.append(dname)
            dirnames[:] = safe_dirs

            for fname in filenames:
                fpath = dirpath / fname
                try:
                    rel_posix = fpath.relative_to(root).as_posix()
                except ValueError:
                    rel_posix = fname
                try:
                    if fpath.is_symlink() or fpath.is_junction():
                        continue
                except OSError:
                    walk_warnings.append(
                        _RawRecord(
                            input_root=root_str,
                            relpath=rel_posix,
                            container_relpath=None,
                            is_zip_member=False,
                            extension=_extract_extension(rel_posix),
                            size_bytes=0,
                            sha256=None,
                            mtime_iso=None,
                            adapter_bucket="unreadable",
                            is_noise_dir=False,
                            token_estimate=0,
                            warning="unreadable_io",
                        )
                    )
                    continue
                work_items.append((fpath, root_str, rel_posix))

    max_workers = workers if workers is not None else min(16, max(1, os.cpu_count() or 4))
    raw_records: list[_RawRecord] = list(walk_warnings)
    if work_items:
        total_items = len(work_items)
        completed_items = 0
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_labels: dict[Future[list[_RawRecord]], str] = {
                pool.submit(
                    _scan_single_file,
                    fpath,
                    root_str,
                    rel_posix,
                    effective_config,
                    noise_dirs_lower,
                ): rel_posix
                for fpath, root_str, rel_posix in work_items
            }
            # Records are re-sorted deterministically below, so completion order is irrelevant.
            # as_completed yields every future exactly once, so the last call is (total, total).
            for fut in as_completed(future_labels):
                raw_records.extend(fut.result())
                completed_items += 1
                if on_progress is not None:
                    on_progress(completed_items, total_items, future_labels[fut])

    # Deterministic ordering: prefer non-noise copies as canonical unique entries
    raw_records.sort(
        key=lambda r: (r.is_noise_dir, r.input_root, r.container_relpath or "", r.relpath)
    )

    db = ManifestDB(paths.manifest_db_path)
    try:
        db.init_schema()
        run_id = db.start_run([str(p) for p in resolved_inputs])
        started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        seen_hashes: set[str] = set()
        entries: list[ManifestEntry] = []

        ext_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        bucket_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        non_zip_archives: list[str] = []

        total_bytes = 0
        duplicate_bytes = 0
        duplicate_count = 0
        warning_count = 0
        estimated_tokens = 0
        noise_dir_bytes = 0

        for rec in raw_records:
            is_dup = False
            dup_of: str | None = None
            if rec.sha256 is not None:
                if rec.sha256 in seen_hashes:
                    is_dup = True
                    dup_of = rec.sha256
                else:
                    seen_hashes.add(rec.sha256)

            entry = ManifestEntry(
                entry_id=f"ent_{uuid.uuid4().hex[:12]}",
                run_id=run_id,
                input_root=rec.input_root,
                relpath=rec.relpath,
                container_relpath=rec.container_relpath,
                is_zip_member=rec.is_zip_member,
                extension=rec.extension,
                size_bytes=rec.size_bytes,
                sha256=rec.sha256,
                mtime_iso=rec.mtime_iso,
                adapter_bucket=rec.adapter_bucket,
                is_noise_dir=rec.is_noise_dir,
                is_duplicate=is_dup,
                duplicate_of_sha256=dup_of,
                token_estimate=rec.token_estimate,
                warning=rec.warning,
            )
            entries.append(entry)

            total_bytes += entry.size_bytes
            if is_dup:
                duplicate_bytes += entry.size_bytes
                duplicate_count += 1
            else:
                estimated_tokens += entry.token_estimate

            if entry.warning is not None:
                warning_count += 1
            if entry.is_noise_dir:
                noise_dir_bytes += entry.size_bytes
            if entry.adapter_bucket == "archive_unpacked_later":
                label = (
                    f"{entry.container_relpath}::{entry.relpath}"
                    if entry.container_relpath
                    else entry.relpath
                )
                non_zip_archives.append(label)

            ext_agg = ext_counts[entry.extension]
            ext_agg[0] += 1
            ext_agg[1] += entry.size_bytes
            if not is_dup:
                ext_agg[2] += entry.size_bytes

            bkt_agg = bucket_counts[entry.adapter_bucket]
            bkt_agg[0] += 1
            bkt_agg[1] += entry.size_bytes
            if not is_dup:
                bkt_agg[2] += entry.size_bytes

        unique_bytes = total_bytes - duplicate_bytes
        db.insert_entries(entries)
        db.finish_run(
            TriageRun(
                run_id=run_id,
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                input_roots_json=json.dumps([str(p) for p in resolved_inputs]),
                total_entries=len(entries),
                total_bytes=total_bytes,
                unique_bytes=unique_bytes,
                duplicate_bytes=duplicate_bytes,
                warning_count=warning_count,
            )
        )
    finally:
        db.close()

    return TriageSummary(
        run_id=run_id,
        total_entries=len(entries),
        total_bytes=total_bytes,
        unique_bytes=unique_bytes,
        duplicate_bytes=duplicate_bytes,
        duplicate_count=duplicate_count,
        warning_count=warning_count,
        estimated_text_tokens=estimated_tokens,
        by_extension={
            k: BucketStats(count=v[0], total_bytes=v[1], unique_bytes=v[2])
            for k, v in sorted(ext_counts.items(), key=lambda kv: kv[1][1], reverse=True)
        },
        by_bucket={
            k: BucketStats(count=v[0], total_bytes=v[1], unique_bytes=v[2])
            for k, v in sorted(bucket_counts.items(), key=lambda kv: kv[1][1], reverse=True)
        },
        non_zip_archives=non_zip_archives,
        noise_dir_bytes=noise_dir_bytes,
    )
