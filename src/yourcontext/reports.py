"""Full local and strictly redacted share-safe Stage 0 triage reports."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from yourcontext.config import DEFAULT_NOISE_DIRS
from yourcontext.db import ManifestDB, ManifestEntry
from yourcontext.triage import TriageSummary
from yourcontext.vault import resolve_vault_paths

ALLOWED_SAFE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".json",
        ".jsonl",
        ".md",
        ".txt",
        ".html",
        ".htm",
        ".pdf",
        ".docx",
        ".doc",
        ".rtf",
        ".org",
        ".rst",
        ".zip",
        ".7z",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".tar.gz",
        ".tar.bz2",
        ".tar.xz",
        ".rar",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".svg",
        ".bmp",
        ".ico",
        ".mp3",
        ".wav",
        ".m4a",
        ".ogg",
        ".mp4",
        ".mov",
        ".mkv",
        ".webm",
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".tsv",
        ".xml",
        ".sql",
        ".sh",
        ".ps1",
        ".bat",
        ".css",
        ".scss",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".rs",
        ".go",
        ".java",
        ".cs",
        ".log",
        ".sqlite",
        ".db",
        ".parquet",
        ".xlsx",
        ".pptx",
        "(none)",
    }
)

ALLOWED_WARNING_CODES: frozenset[str] = frozenset(
    {"corrupt_zip", "zip_slip", "zip_bomb", "password_zip", "unreadable_io", "other_warning"}
)

ALLOWED_SAFE_NOISE_DIRS: frozenset[str] = frozenset(d.lower() for d in DEFAULT_NOISE_DIRS)

SIZE_BUCKETS: tuple[tuple[str, int], ...] = (
    ("< 10 KB", 10 * 1024),
    ("10 KB - 100 KB", 100 * 1024),
    ("100 KB - 1 MB", 1024 * 1024),
    ("1 MB - 10 MB", 10 * 1024 * 1024),
    ("10 MB - 100 MB", 100 * 1024 * 1024),
)


def _fmt_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _size_bucket_label(size_bytes: int) -> str:
    for label, limit in SIZE_BUCKETS:
        if size_bytes < limit:
            return label
    return ">= 100 MB"


def _sanitize_extension(ext: str) -> str:
    lowered = ext.lower()
    return lowered if lowered in ALLOWED_SAFE_EXTENSIONS else "(other)"


def _sanitize_warning(warning: str | None) -> str:
    if warning in ALLOWED_WARNING_CODES:
        return warning
    return "other_warning"


def _noise_category(entry: ManifestEntry) -> str:
    parts = [p.lower() for p in PurePosixPath(entry.relpath).parts[:-1]]
    for part in parts:
        if part in ALLOWED_SAFE_NOISE_DIRS:
            return part
    return "other_noise"


def _dup_pct(summary: TriageSummary) -> float:
    return (summary.duplicate_bytes / summary.total_bytes * 100.0) if summary.total_bytes else 0.0


def _render_full_report(entries: list[ManifestEntry], summary: TriageSummary) -> str:
    dup_pct = _dup_pct(summary)
    dup_summary = (
        f"{_fmt_bytes(summary.duplicate_bytes)} "
        f"({dup_pct:.1f}%, {summary.duplicate_count:,} entries)"
    )
    lines: list[str] = [
        "# Stage 0 Triage Report (LOCAL ONLY — contains file paths)",
        "",
        f"> **Run ID:** `{summary.run_id}`  ",
        "> **Warning:** This report contains local relative paths and filenames. "
        "Do **not** paste it into cloud chats; share `triage-stats-safe.md` instead.",
        "",
        "## Aggregate Totals",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total entries | {summary.total_entries:,} |",
        f"| Total size | {_fmt_bytes(summary.total_bytes)} |",
        f"| Unique size | {_fmt_bytes(summary.unique_bytes)} |",
        f"| Duplicate savings | {dup_summary} |",
        f"| Noise directory bytes | {_fmt_bytes(summary.noise_dir_bytes)} |",
        f"| Estimated unique text tokens | {summary.estimated_text_tokens:,} |",
        f"| Warnings / unreadable | {summary.warning_count:,} |",
        "",
        "## Breakdown by Adapter Bucket",
        "",
        "| Adapter Bucket | Entries | Total Size | Unique Size |",
        "|---|---:|---:|---:|",
    ]
    for bucket, stats in summary.by_bucket.items():
        tot = _fmt_bytes(stats.total_bytes)
        uniq = _fmt_bytes(stats.unique_bytes)
        lines.append(f"| `{bucket}` | {stats.count:,} | {tot} | {uniq} |")

    lines.extend(
        [
            "",
            "## Breakdown by Extension (Top 40)",
            "",
            "| Extension | Entries | Total Size | Unique Size |",
            "|---|---:|---:|---:|",
        ]
    )
    for ext, stats in list(summary.by_extension.items())[:40]:
        tot = _fmt_bytes(stats.total_bytes)
        uniq = _fmt_bytes(stats.unique_bytes)
        lines.append(f"| `{ext}` | {stats.count:,} | {tot} | {uniq} |")

    lines.extend(["", "## Top Largest Files", ""])
    largest = sorted(entries, key=lambda e: e.size_bytes, reverse=True)[:30]
    if largest:
        lines.extend(
            [
                "| Size | Bucket | Duplicate | Path |",
                "|---:|---|---|---|",
            ]
        )
        for e in largest:
            display = f"{e.container_relpath}::{e.relpath}" if e.container_relpath else e.relpath
            safe_display = display.replace("|", "\\|")
            dup_flag = "yes" if e.is_duplicate else "no"
            sz = _fmt_bytes(e.size_bytes)
            lines.append(f"| {sz} | `{e.adapter_bucket}` | {dup_flag} | `{safe_display}` |")
    else:
        lines.append("_No files found._")

    if summary.non_zip_archives:
        lines.extend(["", "## Non-Zip & Nested Archives (Unpacked Later)", ""])
        for item in summary.non_zip_archives[:50]:
            lines.append(f"- `{item}`")

    warnings = [e for e in entries if e.warning is not None]
    if warnings:
        lines.extend(["", "## Warnings & Unreadable Entries", ""])
        lines.extend(["| Warning | Size | Path |", "|---|---:|---|"])
        for w in warnings[:100]:
            display = f"{w.container_relpath}::{w.relpath}" if w.container_relpath else w.relpath
            safe_display = display.replace("|", "\\|")
            lines.append(f"| `{w.warning}` | {_fmt_bytes(w.size_bytes)} | `{safe_display}` |")

    lines.append("")
    return "\n".join(lines)


def _render_safe_report(entries: list[ManifestEntry], summary: TriageSummary) -> str:
    dup_pct = _dup_pct(summary)
    dup_summary = (
        f"{_fmt_bytes(summary.duplicate_bytes)} "
        f"({dup_pct:.1f}%, {summary.duplicate_count:,} entries)"
    )
    lines: list[str] = [
        "# Stage 0 Triage Stats (REDACTED — Safe to Share)",
        "",
        "> Strictly aggregate counts and allowlisted format categories only. "
        "Contains **zero** file paths, filenames, folder names, or file contents.",
        "",
        "## Aggregate Totals",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total entries | {summary.total_entries:,} |",
        f"| Total size | {_fmt_bytes(summary.total_bytes)} |",
        f"| Unique size | {_fmt_bytes(summary.unique_bytes)} |",
        f"| Duplicate savings | {dup_summary} |",
        f"| Noise directory bytes | {_fmt_bytes(summary.noise_dir_bytes)} |",
        f"| Estimated unique text tokens | {summary.estimated_text_tokens:,} |",
        f"| Non-zip / nested archives count | {len(summary.non_zip_archives):,} |",
        f"| Warnings / unreadable count | {summary.warning_count:,} |",
        "",
        "## Breakdown by Adapter Bucket",
        "",
        "| Adapter Bucket | Entries | Total Size | Unique Size |",
        "|---|---:|---:|---:|",
    ]
    for bucket, stats in summary.by_bucket.items():
        tot = _fmt_bytes(stats.total_bytes)
        uniq = _fmt_bytes(stats.unique_bytes)
        lines.append(f"| `{bucket}` | {stats.count:,} | {tot} | {uniq} |")

    # Aggregate extensions strictly through allowlist
    safe_ext_agg: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for e in entries:
        key = _sanitize_extension(e.extension)
        safe_ext_agg[key][0] += 1
        safe_ext_agg[key][1] += e.size_bytes
        if not e.is_duplicate:
            safe_ext_agg[key][2] += e.size_bytes

    lines.extend(
        [
            "",
            "## Breakdown by Extension",
            "",
            "| Extension | Entries | Total Size | Unique Size |",
            "|---|---:|---:|---:|",
        ]
    )
    for ext, vals in sorted(safe_ext_agg.items(), key=lambda kv: kv[1][1], reverse=True):
        lines.append(
            f"| `{ext}` | {vals[0]:,} | {_fmt_bytes(vals[1])} | {_fmt_bytes(vals[2])} |"
        )

    # Size distribution histogram
    size_hist: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for e in entries:
        label = _size_bucket_label(e.size_bytes)
        size_hist[label][0] += 1
        size_hist[label][1] += e.size_bytes

    ordered_labels = [label for label, _ in SIZE_BUCKETS] + [">= 100 MB"]
    lines.extend(
        [
            "",
            "## Size Distribution",
            "",
            "| Size Bucket | Entries | Total Size |",
            "|---|---:|---:|",
        ]
    )
    for label in ordered_labels:
        count, total = size_hist[label]
        lines.append(f"| {label} | {count:,} | {_fmt_bytes(total)} |")

    # Noise directory category totals (allowlisted names only)
    noise_agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for e in entries:
        if e.is_noise_dir:
            cat = _noise_category(e)
            noise_agg[cat][0] += 1
            noise_agg[cat][1] += e.size_bytes
    if noise_agg:
        lines.extend(
            [
                "",
                "## Noise Directory Totals",
                "",
                "| Category | Entries | Total Size |",
                "|---|---:|---:|",
            ]
        )
        for cat, vals in sorted(noise_agg.items(), key=lambda kv: kv[1][1], reverse=True):
            lines.append(f"| `{cat}` | {vals[0]:,} | {_fmt_bytes(vals[1])} |")

    # Warning code counts (strictly fixed warning codes)
    warn_counts: Counter[str] = Counter()
    for e in entries:
        if e.warning is not None:
            warn_counts[_sanitize_warning(e.warning)] += 1
    if warn_counts:
        lines.extend(
            [
                "",
                "## Warning Counts",
                "",
                "| Warning Code | Count |",
                "|---|---:|",
            ]
        )
        for code, count in warn_counts.most_common():
            lines.append(f"| `{code}` | {count:,} |")

    lines.append("")
    return "\n".join(lines)


def write_triage_reports(
    db: ManifestDB,
    vault_dir: Path,
    summary: TriageSummary,
) -> tuple[Path, Path]:
    """Write `90_review/triage-report.md` (full local) and `90_review/triage-stats-safe.md`."""
    paths = resolve_vault_paths(vault_dir)
    paths.review_dir.mkdir(parents=True, exist_ok=True)

    entries = db.iter_entries(summary.run_id)
    full_path = paths.review_dir / "triage-report.md"
    safe_path = paths.review_dir / "triage-stats-safe.md"

    full_path.write_text(_render_full_report(entries, summary), encoding="utf-8")
    safe_path.write_text(_render_safe_report(entries, summary), encoding="utf-8")
    return full_path, safe_path
