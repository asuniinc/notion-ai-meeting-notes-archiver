#!/usr/bin/env python3
"""
Archive Notion AI Meeting Notes recordings from Notion's local Electron store.

The local recording payloads observed in the Notion desktop app are raw PCM:
32-bit float, little endian, mono, 16 kHz. This tool wraps those bytes in a WAV
header, stores them in a page-aware local archive, and can upload the resulting
WAV back to Notion using the official File Upload API.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import getpass
import hashlib
import json
import math
import mimetypes
import os
import plistlib
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Iterable


DEFAULT_NOTION_ROOT = (
    "~/Library/Application Support/Notion/Partitions/notion"
)
DEFAULT_NOTION_DB = "~/Library/Application Support/Notion/notion.db"
DEFAULT_ARCHIVE_DIR = (
    "~/Library/Application Support/Notion AI Meeting Notes Archiver/Archive"
)
DEFAULT_APP_DIR = "~/Library/Application Support/Notion AI Meeting Notes Archiver"
DEFAULT_CONFIG_PATH = (
    "~/Library/Application Support/Notion AI Meeting Notes Archiver/config.json"
)
DEFAULT_LOG_DIR = "~/Library/Logs/Notion AI Meeting Notes Archiver"
DEFAULT_NOTION_VERSION = "2026-03-11"
DEFAULT_KEYCHAIN_SERVICE = "notion-ai-meeting-notes-archiver"
DEFAULT_WATCH_INTERVAL_SECONDS = 300
LAUNCH_AGENT_LABEL = "com.local.notion-ai-meeting-notes-archiver"
RAW_SAMPLE_RATE = 16_000
RAW_CHANNELS = 1
RAW_BYTES_PER_SAMPLE = 4
RAW_FORMAT_TAG_IEEE_FLOAT = 3
WAV_HEADER_BYTES = 44
SINGLE_UPLOAD_LIMIT = 20 * 1024 * 1024
MULTIPART_CHUNK_BYTES = 10 * 1024 * 1024
RAW_MIN_DURATION_SECONDS = 60
RAW_MIN_TRANSCRIPTION_START_MATCH_SECONDS = 60
DEFAULT_MIN_STABLE_SECONDS = 600
TRANSCRIPTION_MATCH_WINDOW_SECONDS = 45
TRANSCRIPTION_AMBIGUITY_MARGIN_SECONDS = 15
TRANSCRIPTION_EXACT_END_SECONDS = 1
TRANSCRIPTION_READY_SECONDS = 600
ARCHIVE_MARKER_PREFIX = "Notion AI Meeting Notes Archive ID:"
# Notion stores AI Meeting Notes in two shapes, and both can exist side by side:
# an inline `transcription` block inside a regular page, and a full-page
# `meeting_note_page` whose recording history lives in its `format` column.
MEETING_NOTE_PAGE_TYPE = "meeting_note_page"
PAGE_BLOCK_TYPES = ("page", MEETING_NOTE_PAGE_TYPE)
MEETING_NOTE_RECORDING_STATE = "transcribing"
FULL_PAGE_MEETING_NOTE_ERROR = "full-page meeting notes"

AUDIO_NAME_RE = re.compile(
    rb"Audio Recording (?P<date>\d{4}-\d{2}-\d{2}) at "
    rb"(?P<hour>\d{1,2})\.(?P<minute>\d{2})\.(?P<second>\d{2}) "
    rb"(?P<ampm>AM|PM)\.wav"
)
UUID_RE = re.compile(
    rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    rb"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TEXT_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}"
)


def expand(path: str | Path) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(path)))).resolve()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat()


def local_datetime_from_ts(ts: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts, tz=dt.datetime.now().astimezone().tzinfo)


def local_datetime_from_notion_ms(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    try:
        timestamp = float(value) / 1000
    except (TypeError, ValueError):
        return None
    return local_datetime_from_ts(timestamp).replace(microsecond=0)


def parse_local_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed


def parse_audio_recording_name(name: str) -> dt.datetime | None:
    match = re.search(
        r"Audio Recording (?P<date>\d{4}-\d{2}-\d{2}) at "
        r"(?P<hour>\d{1,2})\.(?P<minute>\d{2})\.(?P<second>\d{2}) "
        r"(?P<ampm>AM|PM)\.wav",
        name,
    )
    if not match:
        return None
    hour = int(match.group("hour"))
    if match.group("ampm") == "PM" and hour != 12:
        hour += 12
    if match.group("ampm") == "AM" and hour == 12:
        hour = 0
    date = dt.date.fromisoformat(match.group("date"))
    return dt.datetime(
        date.year,
        date.month,
        date.day,
        hour,
        int(match.group("minute")),
        int(match.group("second")),
        tzinfo=dt.datetime.now().astimezone().tzinfo,
    )


def audio_recording_name_from_dt(value: dt.datetime) -> str:
    local_value = value.astimezone()
    hour = local_value.hour
    ampm = "AM" if hour < 12 else "PM"
    display_hour = hour % 12
    if display_hour == 0:
        display_hour = 12
    return (
        f"Audio Recording {local_value:%Y-%m-%d} at "
        f"{display_hour}.{local_value:%M}.{local_value:%S} {ampm}.wav"
    )


def safe_segment(value: str, fallback: str = "untitled") -> str:
    cleaned = re.sub(r"[/:\\\0]", " - ", value).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip(". ")
    return cleaned[:120] or fallback


def normalize_uuid(value: str) -> str | None:
    compact = value.replace("-", "").lower()
    if len(compact) != 32:
        return None
    try:
        return str(uuid.UUID(compact))
    except ValueError:
        return None


def extract_notion_id(value: str | None) -> str | None:
    if not value:
        return None
    normalized = normalize_uuid(value)
    if normalized:
        return normalized
    matches = TEXT_UUID_RE.findall(value)
    if not matches:
        return None
    return normalize_uuid(matches[-1])


def sha256_file(path: Path, chunk_size: int = 2 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def raw_duration_seconds(size: int) -> float:
    return size / (RAW_SAMPLE_RATE * RAW_CHANNELS * RAW_BYTES_PER_SAMPLE)


def wav_header(data_size: int) -> bytes:
    byte_rate = RAW_SAMPLE_RATE * RAW_CHANNELS * RAW_BYTES_PER_SAMPLE
    block_align = RAW_CHANNELS * RAW_BYTES_PER_SAMPLE
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        RAW_FORMAT_TAG_IEEE_FLOAT,
        RAW_CHANNELS,
        RAW_SAMPLE_RATE,
        byte_rate,
        block_align,
        RAW_BYTES_PER_SAMPLE * 8,
        b"data",
        data_size,
    )


def content_type_for_filename(filename: str) -> str:
    if filename.lower().endswith(".wav"):
        return "audio/wav"
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def parse_json_object(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def archive_marker(raw_sha256: str) -> str:
    return f"{ARCHIVE_MARKER_PREFIX} {raw_sha256}"


def notion_rich_text_plain(value: Any) -> str:
    """Extract plain text from Notion's local nested rich-text arrays."""
    pieces: list[str] = []
    if not isinstance(value, list):
        return ""
    for segment in value:
        if not isinstance(segment, list) or not segment:
            continue
        head = segment[0]
        if isinstance(head, str) and head != "‣":
            pieces.append(head)
            continue
        if head == "‣" and len(segment) > 1 and isinstance(segment[1], list):
            for mention in segment[1]:
                if not isinstance(mention, list) or not mention:
                    continue
                if mention[0] == "d" and len(mention) > 1 and isinstance(mention[1], dict):
                    date = mention[1]
                    start_date = date.get("start_date")
                    start_time = date.get("start_time")
                    if start_date and start_time:
                        pieces.append(f"{start_date} {start_time}")
                    elif start_date:
                        pieces.append(str(start_date))
    return "".join(pieces).strip()


def block_title_from_properties(properties: str | None) -> str | None:
    parsed = parse_json_object(properties)
    title = notion_rich_text_plain(parsed.get("title"))
    if title:
        return title
    for value in parsed.values():
        text = notion_rich_text_plain(value)
        if text:
            return text
    return None


def meeting_note_recording_segments(
    format_json: str | None,
) -> tuple[list[tuple[int, int]], int | None, bool]:
    """Read recording segments from a meeting_note_page's state history.

    A segment starts when the state becomes "transcribing" and ends at the next
    state change. Returns (segments in Notion ms, last change ms, still recording).
    """
    history = parse_json_object(format_json).get("transcription_state_history")
    if not isinstance(history, list):
        return [], None, False
    entries = sorted(
        (
            entry
            for entry in history
            if isinstance(entry, dict) and isinstance(entry.get("timestamp"), (int, float))
        ),
        key=lambda entry: entry["timestamp"],
    )
    segments: list[tuple[int, int]] = []
    started_ms: int | None = None
    for entry in entries:
        timestamp = int(entry["timestamp"])
        if entry.get("state") == MEETING_NOTE_RECORDING_STATE:
            if started_ms is None:
                started_ms = timestamp
            continue
        if started_ms is not None:
            segments.append((started_ms, timestamp))
            started_ms = None
    last_change_ms = int(entries[-1]["timestamp"]) if entries else None
    return segments, last_change_ms, started_ms is not None


def convert_raw_to_wav(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    data_size = src.stat().st_size
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with src.open("rb") as fin, tmp.open("wb") as fout:
        fout.write(wav_header(data_size))
        shutil.copyfileobj(fin, fout, length=1024 * 1024)
    tmp.replace(dst)


def seconds_to_raw_bytes(seconds: float) -> int:
    samples = max(0, round(seconds * RAW_SAMPLE_RATE))
    return samples * RAW_CHANNELS * RAW_BYTES_PER_SAMPLE


def candidate_ended_at(candidate: RawCandidate) -> dt.datetime:
    try:
        return local_datetime_from_ts(candidate.raw_path.stat().st_mtime)
    except OSError:
        return candidate.mtime


def candidate_started_at(candidate: RawCandidate) -> dt.datetime:
    return candidate_ended_at(candidate) - dt.timedelta(seconds=candidate.duration_seconds)


def write_zero_bytes(handle: Any, size: int) -> None:
    chunk = b"\0" * min(1024 * 1024, size)
    remaining = size
    while remaining > 0:
        current = chunk if remaining >= len(chunk) else b"\0" * remaining
        handle.write(current)
        remaining -= len(current)


def update_digest_with_zero_bytes(digest: Any, size: int) -> None:
    chunk = b"\0" * min(1024 * 1024, size)
    remaining = size
    while remaining > 0:
        current = chunk if remaining >= len(chunk) else b"\0" * remaining
        digest.update(current)
        remaining -= len(current)


def copy_raw_range(
    src: Path,
    dst: Any | None,
    *,
    offset: int = 0,
    length: int | None = None,
    digest: Any | None = None,
) -> None:
    with src.open("rb") as fin:
        if offset:
            fin.seek(offset)
        remaining = length
        while remaining is None or remaining > 0:
            read_size = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
            chunk = fin.read(read_size)
            if not chunk:
                break
            if digest:
                digest.update(chunk)
            if dst:
                dst.write(chunk)
            if remaining is not None:
                remaining -= len(chunk)


def archive_parts_for_candidates(candidates: list[RawCandidate]) -> list[ArchivePart]:
    ordered = sorted(
        candidates,
        key=lambda item: (candidate_started_at(item), item.mtime, item.raw_path.name),
    )
    parts: list[ArchivePart] = []
    timeline_end: dt.datetime | None = None
    for candidate in ordered:
        started_at = candidate_started_at(candidate)
        ended_at = candidate_ended_at(candidate)
        if timeline_end is None:
            parts.append(ArchivePart(candidate))
            timeline_end = ended_at
            continue
        gap_seconds = (started_at - timeline_end).total_seconds()
        if gap_seconds > 0:
            parts.append(
                ArchivePart(
                    candidate,
                    silence_before_bytes=seconds_to_raw_bytes(gap_seconds),
                )
            )
            timeline_end = ended_at
            continue
        if ended_at <= timeline_end:
            continue
        offset_bytes = seconds_to_raw_bytes(-gap_seconds)
        if offset_bytes >= candidate.size:
            continue
        parts.append(ArchivePart(candidate, offset_bytes=offset_bytes))
        timeline_end = ended_at
    return parts


def archive_candidate_from_raws(candidates: list[RawCandidate]) -> ArchiveCandidate | None:
    parts = archive_parts_for_candidates(candidates)
    if not parts:
        return None
    return ArchiveCandidate(
        candidates=sorted(candidates, key=lambda item: candidate_ended_at(item)),
        parts=parts,
    )


def archive_candidate_sha256(candidate: ArchiveCandidate) -> str:
    digest = hashlib.sha256()
    for part in candidate.parts:
        if part.silence_before_bytes:
            update_digest_with_zero_bytes(digest, part.silence_before_bytes)
        copy_raw_range(
            part.candidate.raw_path,
            None,
            offset=part.offset_bytes,
            length=part.included_bytes,
            digest=digest,
        )
    return digest.hexdigest()


def convert_archive_candidate_to_wav(candidate: ArchiveCandidate, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with tmp.open("wb") as fout:
        fout.write(wav_header(candidate.size))
        for part in candidate.parts:
            if part.silence_before_bytes:
                write_zero_bytes(fout, part.silence_before_bytes)
            copy_raw_range(
                part.candidate.raw_path,
                fout,
                offset=part.offset_bytes,
                length=part.included_bytes,
            )
    tmp.replace(dst)


def raw_pcm_sample_stats(path: Path, *, max_bytes: int = 256 * 1024) -> dict[str, float]:
    sample = bytearray()
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size <= max_bytes:
                sample.extend(fh.read(max_bytes))
            else:
                chunk = max_bytes // 3
                chunk -= chunk % RAW_BYTES_PER_SAMPLE
                for offset in (0, max(0, size // 2 - chunk // 2), max(0, size - chunk)):
                    fh.seek(offset - (offset % RAW_BYTES_PER_SAMPLE))
                    sample.extend(fh.read(chunk))
    except OSError:
        return {
            "samples": 0.0,
            "finite_ratio": 0.0,
            "in_range_ratio": 0.0,
            "rms": 0.0,
            "peak": 0.0,
        }
    usable = len(sample) - (len(sample) % RAW_BYTES_PER_SAMPLE)
    if usable <= 0:
        return {
            "samples": 0.0,
            "finite_ratio": 0.0,
            "in_range_ratio": 0.0,
            "rms": 0.0,
            "peak": 0.0,
        }
    values = struct.unpack(f"<{usable // RAW_BYTES_PER_SAMPLE}f", sample[:usable])
    finite = 0
    in_range = 0
    squared_sum = 0.0
    peak = 0.0
    for value in values:
        if not math.isfinite(value):
            continue
        finite += 1
        absolute = abs(value)
        peak = max(peak, absolute)
        if absolute <= 1.25:
            in_range += 1
            squared_sum += value * value
    samples = len(values)
    rms = math.sqrt(squared_sum / in_range) if in_range else 0.0
    return {
        "samples": float(samples),
        "finite_ratio": finite / samples,
        "in_range_ratio": in_range / samples,
        "rms": rms,
        "peak": peak,
    }


def has_plausible_raw_pcm_samples(path: Path) -> bool:
    stats = raw_pcm_sample_stats(path)
    if stats["samples"] <= 0:
        return False
    if stats["finite_ratio"] < 0.999:
        return False
    if stats["in_range_ratio"] < 0.995:
        return False
    if stats["peak"] > 1.5:
        return False
    return True


def path_is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def prune_empty_archive_dirs(start: Path, archive_dir: Path) -> None:
    current = start
    root = archive_dir.resolve()
    while current.resolve() != root and path_is_inside(current, archive_dir):
        try:
            entries = list(current.iterdir())
        except OSError:
            return
        removable = [entry for entry in entries if entry.name == ".DS_Store"]
        remaining = [entry for entry in entries if entry.name != ".DS_Store"]
        if remaining:
            return
        for entry in removable:
            try:
                entry.unlink()
            except OSError:
                return
        parent = current.parent
        try:
            current.rmdir()
        except OSError:
            return
        current = parent


def delete_local_archive_files(
    wav_path: Path,
    metadata_path: Path | None,
    archive_dir: Path,
) -> int:
    deleted = 0
    for path in [wav_path, metadata_path]:
        if not path:
            continue
        if not path_is_inside(path, archive_dir):
            continue
        if path.name == ".notion_meeting_notes_manifest.sqlite3":
            continue
        try:
            if path.exists():
                path.unlink()
                deleted += 1
        except OSError:
            continue
    prune_empty_archive_dirs(wav_path.parent, archive_dir)
    return deleted


@contextlib.contextmanager
def archive_process_lock(archive_dir: Path, enabled: bool = True) -> Iterable[None]:
    if not enabled:
        yield
        return
    archive_dir.mkdir(parents=True, exist_ok=True)
    lock_path = archive_dir / ".notion_meeting_notes_archiver.lock"
    with lock_path.open("w") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"another archiver process is already running: {lock_path}"
            ) from exc
        lock_file.write(f"pid={os.getpid()} acquired_at={now_iso()}\n")
        lock_file.flush()
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def is_plausible_raw_pcm(path: Path, min_size: int) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size < min_size or stat.st_size % RAW_BYTES_PER_SAMPLE != 0:
        return False
    duration = raw_duration_seconds(stat.st_size)
    if duration < RAW_MIN_DURATION_SECONDS or duration > 8 * 60 * 60:
        return False
    if not has_plausible_raw_pcm_samples(path):
        return False
    return True


@dataclasses.dataclass
class RecordingEvent:
    filename: str
    recorded_at: dt.datetime
    source_path: str
    byte_offset: int
    ids: list[str]
    page_id: str | None = None
    page_title: str | None = None
    page_path: str | None = None
    page_url: str | None = None
    source_block_id: str | None = None


@dataclasses.dataclass
class RawCandidate:
    raw_path: Path
    size: int
    mtime: dt.datetime
    duration_seconds: float
    expected_filename: str
    event: RecordingEvent | None = None
    page_id: str | None = None
    page_title: str | None = None
    page_path: str | None = None
    page_url: str | None = None
    source_block_id: str | None = None

    def key_time(self) -> str:
        return self.mtime.replace(microsecond=0).isoformat()


@dataclasses.dataclass
class ArchivePart:
    candidate: RawCandidate
    offset_bytes: int = 0
    silence_before_bytes: int = 0

    @property
    def included_bytes(self) -> int:
        return max(0, self.candidate.size - self.offset_bytes)


@dataclasses.dataclass
class ArchiveCandidate:
    candidates: list[RawCandidate]
    parts: list[ArchivePart]

    @property
    def primary(self) -> RawCandidate:
        return max(self.candidates, key=lambda item: (candidate_ended_at(item), item.size))

    @property
    def mtime(self) -> dt.datetime:
        return max(candidate_ended_at(part.candidate) for part in self.parts)

    @property
    def size(self) -> int:
        return sum(part.silence_before_bytes + part.included_bytes for part in self.parts)

    @property
    def duration_seconds(self) -> float:
        return raw_duration_seconds(self.size)

    @property
    def expected_filename(self) -> str:
        return self.primary.expected_filename

    @property
    def page_id(self) -> str | None:
        return self.primary.page_id

    @property
    def page_title(self) -> str | None:
        return self.primary.page_title

    @property
    def page_path(self) -> str | None:
        return self.primary.page_path

    @property
    def page_url(self) -> str | None:
        return self.primary.page_url

    @property
    def source_block_id(self) -> str | None:
        return self.primary.source_block_id

    @property
    def event(self) -> RecordingEvent | None:
        return self.primary.event

    @property
    def raw_paths(self) -> list[Path]:
        return [candidate.raw_path for candidate in self.candidates]

    def display_source(self) -> str:
        if len(self.raw_paths) == 1:
            return str(self.raw_paths[0])
        return " + ".join(str(path) for path in self.raw_paths)


@dataclasses.dataclass
class TranscriptionContext:
    block_id: str
    title: str | None
    started_at: dt.datetime
    ended_at: dt.datetime | None
    page_id: str | None = None
    page_title: str | None = None
    page_path: str | None = None
    page_url: str | None = None
    # When the context stopped changing. Readiness is judged from this instead of
    # ended_at when set (full-page meeting notes keep one context per recording
    # segment, but the page as a whole must be idle before any segment is used).
    ready_at: dt.datetime | None = None


class Manifest:
    def __init__(self, archive_dir: Path) -> None:
        archive_dir.mkdir(parents=True, exist_ok=True)
        self.path = archive_dir / ".notion_meeting_notes_manifest.sqlite3"
        self.conn = sqlite3.connect(self.path)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recordings (
              raw_path TEXT,
              raw_size INTEGER,
              raw_mtime REAL,
              raw_sha256 TEXT PRIMARY KEY,
              wav_path TEXT,
              metadata_path TEXT,
              recorded_at TEXT,
              duration_seconds REAL,
              expected_filename TEXT,
              page_id TEXT,
              page_title TEXT,
              page_path TEXT,
              page_url TEXT,
              file_upload_id TEXT,
              uploaded_block_id TEXT,
              uploaded_at TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def get(self, raw_sha256: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM recordings WHERE raw_sha256 = ?", (raw_sha256,)
        ).fetchone()
        if not row:
            return None
        columns = [info[1] for info in self.conn.execute("PRAGMA table_info(recordings)")]
        return dict(zip(columns, row))

    def uploaded_records(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT *
            FROM recordings
            WHERE uploaded_at IS NOT NULL
            ORDER BY recorded_at
            """
        ).fetchall()
        columns = [info[1] for info in self.conn.execute("PRAGMA table_info(recordings)")]
        return [dict(zip(columns, row)) for row in rows]

    def upsert(self, metadata: dict[str, Any]) -> None:
        now = now_iso()
        metadata = dict(metadata)
        metadata.setdefault("created_at", now)
        metadata["updated_at"] = now
        columns = [
            "raw_path",
            "raw_size",
            "raw_mtime",
            "raw_sha256",
            "wav_path",
            "metadata_path",
            "recorded_at",
            "duration_seconds",
            "expected_filename",
            "page_id",
            "page_title",
            "page_path",
            "page_url",
            "file_upload_id",
            "uploaded_block_id",
            "uploaded_at",
            "created_at",
            "updated_at",
        ]
        values = [metadata.get(column) for column in columns]
        placeholders = ", ".join(["?"] * len(columns))
        update = ", ".join(
            f"{column} = excluded.{column}"
            for column in columns
            if column not in {"raw_sha256", "created_at"}
        )
        self.conn.execute(
            f"""
            INSERT INTO recordings ({", ".join(columns)})
            VALUES ({placeholders})
            ON CONFLICT(raw_sha256) DO UPDATE SET {update}
            """,
            values,
        )
        self.conn.commit()


class NotionApiError(RuntimeError):
    pass


class NotionClient:
    def __init__(
        self,
        token: str,
        version: str = DEFAULT_NOTION_VERSION,
        base_url: str = "https://api.notion.com/v1",
    ) -> None:
        self.token = token
        self.version = version
        self.base_url = base_url.rstrip("/")

    def _headers(self, content_type: str | None = "application/json") -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": self.version,
            "User-Agent": "notion-ai-meeting-notes-archiver/0.1",
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def request_json(
        self,
        method: str,
        path_or_url: str,
        body: dict[str, Any] | None = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith("https://")
            else f"{self.base_url}{path_or_url}"
        )
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers=self._headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = response.read()
                if response.status not in expected:
                    raise NotionApiError(
                        f"{method} {url} returned {response.status}: {payload[:500]!r}"
                    )
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise NotionApiError(f"{method} {url} returned {exc.code}: {payload}") from exc
        except urllib.error.URLError as exc:
            raise NotionApiError(f"{method} {url} failed: {exc.reason}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise NotionApiError(f"{method} {url} timed out: {exc}") from exc
        if not payload:
            return {}
        return json.loads(payload.decode("utf-8"))

    def multipart_upload_part(
        self,
        upload_id: str,
        file_path: Path,
        *,
        filename: str,
        content_type: str,
        part_number: int | None = None,
        offset: int = 0,
        length: int | None = None,
    ) -> dict[str, Any]:
        boundary = f"----notion-meeting-{uuid.uuid4().hex}"
        body_chunks: list[bytes] = []
        if part_number is not None:
            body_chunks.extend(
                [
                    f"--{boundary}\r\n".encode(),
                    b'Content-Disposition: form-data; name="part_number"\r\n\r\n',
                    str(part_number).encode(),
                    b"\r\n",
                ]
            )
        body_chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                (
                    'Content-Disposition: form-data; name="file"; '
                    f'filename="{filename}"\r\n'
                ).encode(),
                f"Content-Type: {content_type}\r\n\r\n".encode(),
            ]
        )
        with file_path.open("rb") as fh:
            fh.seek(offset)
            file_bytes = fh.read(length) if length is not None else fh.read()
        body_chunks.append(file_bytes)
        body_chunks.extend([b"\r\n", f"--{boundary}--\r\n".encode()])
        data = b"".join(body_chunks)
        request = urllib.request.Request(
            f"{self.base_url}/file_uploads/{upload_id}/send",
            data=data,
            method="POST",
            headers={
                **self._headers(content_type=None),
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(data)),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise NotionApiError(
                f"POST /file_uploads/{upload_id}/send returned {exc.code}: {payload}"
            ) from exc
        except urllib.error.URLError as exc:
            raise NotionApiError(
                f"POST /file_uploads/{upload_id}/send failed: {exc.reason}"
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise NotionApiError(
                f"POST /file_uploads/{upload_id}/send timed out: {exc}"
            ) from exc
        return json.loads(payload.decode("utf-8"))

    def get_block(self, block_id: str) -> dict[str, Any] | None:
        try:
            return self.request_json("GET", f"/blocks/{block_id}")
        except NotionApiError:
            return None

    def get_page(self, page_id: str) -> dict[str, Any] | None:
        try:
            return self.request_json("GET", f"/pages/{page_id}")
        except NotionApiError:
            return None

    def can_append_children(self, page_or_block_id: str) -> bool:
        try:
            self.request_json("GET", f"/blocks/{page_or_block_id}")
            return True
        except NotionApiError:
            return self.get_page(page_or_block_id) is not None

    def list_block_children(self, block_id: str) -> list[dict[str, Any]]:
        children: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            query = {"page_size": "100"}
            if cursor:
                query["start_cursor"] = cursor
            response = self.request_json(
                "GET",
                f"/blocks/{block_id}/children?{urllib.parse.urlencode(query)}",
            )
            children.extend(response.get("results", []))
            if not response.get("has_more"):
                return children
            cursor = response.get("next_cursor")
            if not cursor:
                return children

    def find_archived_audio_block(
        self,
        page_or_block_id: str,
        raw_sha256: str,
        title: str,
    ) -> dict[str, str | None] | None:
        marker = archive_marker(raw_sha256)
        legacy_title = f"Archived audio: {title}"
        children = self.list_block_children(page_or_block_id)
        for index, block in enumerate(children):
            text = block_plain_text(block)
            if marker not in text and text.strip() != legacy_title:
                continue
            audio_block_id = None
            for next_block in children[index + 1 : index + 3]:
                if next_block.get("type") == "audio":
                    audio_block_id = next_block.get("id")
                    break
            return {
                "marker_block_id": block.get("id"),
                "uploaded_block_id": audio_block_id,
            }
        return None

    def list_comments(self, block_id: str) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            query = {"block_id": block_id, "page_size": "100"}
            if cursor:
                query["start_cursor"] = cursor
            response = self.request_json(
                "GET",
                f"/comments?{urllib.parse.urlencode(query)}",
            )
            comments.extend(response.get("results", []))
            if not response.get("has_more"):
                return comments
            cursor = response.get("next_cursor")
            if not cursor:
                return comments

    def find_archived_audio_comment(
        self,
        page_id: str,
        raw_sha256: str,
    ) -> dict[str, str | None] | None:
        marker = archive_marker(raw_sha256)
        for comment in self.list_comments(page_id):
            text = "".join(
                part.get("plain_text", "") for part in comment.get("rich_text", [])
            )
            if marker in text:
                return {"marker_block_id": None, "uploaded_block_id": comment.get("id")}
        return None

    def find_archived_audio(
        self,
        page_id: str,
        raw_sha256: str,
        title: str,
    ) -> dict[str, str | None] | None:
        """Look for an earlier upload in the page body, then in page comments."""
        body_error: NotionApiError | None = None
        try:
            found = self.find_archived_audio_block(page_id, raw_sha256, title)
            if found:
                return found
        except NotionApiError as exc:
            body_error = exc
        try:
            return self.find_archived_audio_comment(page_id, raw_sha256)
        except NotionApiError:
            if body_error:
                raise body_error
            raise

    def append_paragraph_block(self, page_or_block_id: str, text: str) -> dict[str, Any]:
        return self.request_json(
            "PATCH",
            f"/blocks/{page_or_block_id}/children",
            {
                "children": [
                    {
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [
                                {
                                    "type": "text",
                                    "text": {"content": text},
                                }
                            ]
                        },
                    }
                ]
            },
        )

    def archive_block(self, block_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/blocks/{block_id}")

    def create_file_upload(self, path: Path, filename: str) -> dict[str, Any]:
        size = path.stat().st_size
        content_type = content_type_for_filename(filename)
        if size <= SINGLE_UPLOAD_LIMIT:
            body = {
                "mode": "single_part",
                "filename": filename,
                "content_type": content_type,
            }
        else:
            body = {
                "mode": "multi_part",
                "filename": filename,
                "content_type": content_type,
                "number_of_parts": math.ceil(size / MULTIPART_CHUNK_BYTES),
            }
        return self.request_json("POST", "/file_uploads", body)

    def upload_file(self, path: Path, filename: str) -> dict[str, Any]:
        created = self.create_file_upload(path, filename)
        upload_id = created["id"]
        size = path.stat().st_size
        content_type = content_type_for_filename(filename)
        if size <= SINGLE_UPLOAD_LIMIT:
            sent = self.multipart_upload_part(
                upload_id,
                path,
                filename=filename,
                content_type=content_type,
            )
            return sent
        parts = math.ceil(size / MULTIPART_CHUNK_BYTES)
        for part_number in range(1, parts + 1):
            offset = (part_number - 1) * MULTIPART_CHUNK_BYTES
            length = min(MULTIPART_CHUNK_BYTES, size - offset)
            self.multipart_upload_part(
                upload_id,
                path,
                filename=filename,
                content_type=content_type,
                part_number=part_number,
                offset=offset,
                length=length,
            )
        return self.request_json("POST", f"/file_uploads/{upload_id}/complete", {})

    def append_audio_block(
        self,
        page_or_block_id: str,
        file_upload_id: str,
        title: str,
        raw_sha256: str,
    ) -> dict[str, Any]:
        children = [
            {
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": (
                                    f"Archived audio: {title}\n"
                                    f"{archive_marker(raw_sha256)}"
                                )
                            },
                        }
                    ]
                },
            },
            {
                "type": "audio",
                "audio": {
                    "type": "file_upload",
                    "file_upload": {"id": file_upload_id},
                },
            },
        ]
        return self.request_json(
            "PATCH",
            f"/blocks/{page_or_block_id}/children",
            {"children": children},
        )

    def create_audio_comment(
        self,
        page_id: str,
        file_upload_id: str,
        title: str,
        raw_sha256: str,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/comments",
            {
                "parent": {"page_id": page_id},
                "rich_text": [
                    {
                        "type": "text",
                        "text": {
                            "content": (
                                f"Archived audio: {title}\n{archive_marker(raw_sha256)}"
                            )
                        },
                    }
                ],
                "attachments": [{"file_upload_id": file_upload_id}],
            },
        )

    def attach_audio(
        self,
        page_id: str,
        file_upload_id: str,
        title: str,
        raw_sha256: str,
    ) -> tuple[str | None, str]:
        """Attach an uploaded file to the page; returns (block or comment id, method).

        Regular pages get an audio block in the body. Full-page meeting notes
        refuse new children, so the file goes into a page comment instead.
        """
        try:
            attach = self.append_audio_block(page_id, file_upload_id, title, raw_sha256)
        except NotionApiError as exc:
            if FULL_PAGE_MEETING_NOTE_ERROR not in str(exc):
                raise
            comment = self.create_audio_comment(page_id, file_upload_id, title, raw_sha256)
            return comment.get("id"), "comment"
        uploaded_block_id = None
        if attach.get("results"):
            uploaded_block_id = attach["results"][-1].get("id")
        return uploaded_block_id, "block"


def block_plain_text(block: dict[str, Any]) -> str:
    block_type = block.get("type")
    if not block_type:
        return ""
    body = block.get(block_type, {})
    rich_text = body.get("rich_text", [])
    if not isinstance(rich_text, list):
        return ""
    return "".join(part.get("plain_text", "") for part in rich_text)


def page_title(page: dict[str, Any]) -> str | None:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return "".join(part.get("plain_text", "") for part in prop.get("title", []))
    return None


def resolve_page_for_ids(
    client: NotionClient,
    ids: Iterable[str],
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    seen: set[str] = set()
    for raw_id in ids:
        block_or_page_id = normalize_uuid(raw_id)
        if not block_or_page_id or block_or_page_id in seen:
            continue
        seen.add(block_or_page_id)
        page = client.get_page(block_or_page_id)
        if page:
            title, path = resolve_page_path(client, block_or_page_id)
            return block_or_page_id, title, path, page.get("url"), None
        block = client.get_block(block_or_page_id)
        if not block:
            continue
        page_id = page_id_from_block_parent(client, block)
        if page_id:
            title, path = resolve_page_path(client, page_id)
            page = client.get_page(page_id) or {}
            return page_id, title, path, page.get("url"), block_or_page_id
    return None, None, None, None, None


def page_id_from_block_parent(
    client: NotionClient,
    block: dict[str, Any],
    max_depth: int = 20,
) -> str | None:
    current = block
    for _ in range(max_depth):
        parent = current.get("parent", {})
        parent_type = parent.get("type")
        if parent_type == "page_id":
            return normalize_uuid(parent.get("page_id", ""))
        if parent_type != "block_id":
            return None
        parent_id = normalize_uuid(parent.get("block_id", ""))
        if not parent_id:
            return None
        current = client.get_block(parent_id) or {}
        if not current:
            return None
    return None


def resolve_page_path(client: NotionClient, page_id: str, max_depth: int = 20) -> tuple[str | None, str | None]:
    titles: list[str] = []
    current_id = page_id
    for _ in range(max_depth):
        page = client.get_page(current_id)
        if not page:
            break
        title = page_title(page) or current_id
        titles.append(title)
        parent = page.get("parent", {})
        if parent.get("type") != "page_id":
            break
        parent_id = normalize_uuid(parent.get("page_id", ""))
        if not parent_id:
            break
        current_id = parent_id
    if not titles:
        return None, None
    titles.reverse()
    return titles[-1], " / ".join(titles)


class LocalNotionDb:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        uri = f"{db_path.as_uri()}?mode=ro"
        try:
            self.conn = sqlite3.connect(uri, uri=True, timeout=5)
            self.conn.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error:
            raise
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _copy_sqlite_snapshot(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        source_uri = f"{src.as_uri()}?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=5)
        target = sqlite3.connect(dst)
        try:
            source.execute("PRAGMA busy_timeout = 5000")
            source.backup(target)
        finally:
            target.close()
            source.close()

    def get_block(self, block_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM block
            WHERE id = ?
            ORDER BY alive DESC, version DESC, meta_last_access_timestamp DESC
            LIMIT 1
            """,
            (block_id,),
        ).fetchone()

    def resolve_block_context(self, block_id: str) -> dict[str, str | None]:
        chain: list[sqlite3.Row] = []
        seen: set[str] = set()
        current = self.get_block(block_id)
        while current and current["id"] not in seen and len(chain) < 30:
            seen.add(current["id"])
            chain.append(current)
            if current["parent_table"] != "block":
                break
            current = self.get_block(current["parent_id"])

        page_rows = [row for row in chain if row["type"] in PAGE_BLOCK_TYPES]
        if not page_rows:
            return {
                "page_id": None,
                "page_title": None,
                "page_path": None,
                "page_url": None,
                "source_block_id": block_id,
            }

        closest_page = page_rows[0]
        page_title_value = block_title_from_properties(closest_page["properties"])
        page_titles = [
            block_title_from_properties(row["properties"]) or row["id"]
            for row in reversed(page_rows)
        ]
        return {
            "page_id": closest_page["id"],
            "page_title": page_title_value or closest_page["id"],
            "page_path": " / ".join(page_titles),
            "page_url": f"https://www.notion.so/{closest_page['id'].replace('-', '')}",
            "source_block_id": block_id,
        }

    def audio_recording_events(self, since_days: int | None = None) -> list[RecordingEvent]:
        params: tuple[Any, ...] = ()
        cutoff_clause = ""
        if since_days is not None:
            cutoff_ms = (time.time() - since_days * 24 * 60 * 60) * 1000
            cutoff_clause = "AND (created_time >= ? OR last_edited_time >= ?)"
            params = (cutoff_ms, cutoff_ms)
        rows = self.conn.execute(
            f"""
            SELECT id, properties, created_time, last_edited_time
            FROM block
            WHERE type = 'audio'
              AND properties LIKE '%Audio Recording%'
              AND alive = 1
              {cutoff_clause}
            ORDER BY created_time
            """,
            params,
        ).fetchall()
        events: list[RecordingEvent] = []
        for row in rows:
            properties = parse_json_object(row["properties"])
            filename = notion_rich_text_plain(properties.get("title"))
            if not filename:
                continue
            recorded_at = parse_audio_recording_name(filename)
            if not recorded_at:
                continue
            context = self.resolve_block_context(row["id"])
            ids = [row["id"]]
            if context.get("page_id"):
                ids.append(str(context["page_id"]))
            events.append(
                RecordingEvent(
                    filename=filename,
                    recorded_at=recorded_at,
                    source_path=f"{self.db_path}:block:{row['id']}",
                    byte_offset=-1,
                    ids=ids,
                    page_id=context.get("page_id"),
                    page_title=context.get("page_title"),
                    page_path=context.get("page_path"),
                    page_url=context.get("page_url"),
                    source_block_id=context.get("source_block_id"),
                )
            )
        return events

    def transcription_contexts(self, since_days: int | None = None) -> list[TranscriptionContext]:
        params: tuple[Any, ...] = ()
        cutoff_clause = ""
        if since_days is not None:
            cutoff_ms = (time.time() - since_days * 24 * 60 * 60) * 1000
            cutoff_clause = "AND (created_time >= ? OR last_edited_time >= ?)"
            params = (cutoff_ms, cutoff_ms)
        rows = self.conn.execute(
            f"""
            SELECT id, properties, created_time, last_edited_time
            FROM block
            WHERE type = 'transcription'
              AND alive = 1
              AND created_time IS NOT NULL
              {cutoff_clause}
            ORDER BY created_time
            """,
            params,
        ).fetchall()
        contexts: list[TranscriptionContext] = []
        for row in rows:
            started_at = local_datetime_from_notion_ms(row["created_time"])
            if not started_at:
                continue
            context = self.resolve_block_context(row["id"])
            title = block_title_from_properties(row["properties"])
            contexts.append(
                TranscriptionContext(
                    block_id=row["id"],
                    title=title,
                    started_at=started_at,
                    ended_at=local_datetime_from_notion_ms(row["last_edited_time"]),
                    page_id=context.get("page_id"),
                    page_title=context.get("page_title"),
                    page_path=context.get("page_path"),
                    page_url=context.get("page_url"),
                )
            )
        contexts.extend(self.meeting_note_page_contexts(since_days=since_days))
        contexts.sort(key=lambda item: item.started_at)
        return contexts

    def has_column(self, table: str, column: str) -> bool:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(row["name"] == column for row in rows)

    def meeting_note_page_contexts(
        self,
        since_days: int | None = None,
    ) -> list[TranscriptionContext]:
        """One context per recording segment of each full-page meeting note.

        The page itself is the upload target, so every segment of a page shares
        block_id == page id; split raw chunks of one meeting are then merged by
        group_candidates_for_archive().
        """
        if not self.has_column("block", "format"):
            return []
        params: tuple[Any, ...] = (MEETING_NOTE_PAGE_TYPE,)
        cutoff_clause = ""
        if since_days is not None:
            cutoff_ms = (time.time() - since_days * 24 * 60 * 60) * 1000
            cutoff_clause = "AND (created_time >= ? OR last_edited_time >= ?)"
            params = (MEETING_NOTE_PAGE_TYPE, cutoff_ms, cutoff_ms)
        rows = self.conn.execute(
            f"""
            SELECT id, properties, format, created_time, last_edited_time
            FROM block
            WHERE type = ?
              AND alive = 1
              AND format LIKE '%transcription_state_history%'
              {cutoff_clause}
            ORDER BY created_time
            """,
            params,
        ).fetchall()
        contexts: list[TranscriptionContext] = []
        for row in rows:
            segments, last_change_ms, still_recording = meeting_note_recording_segments(
                row["format"]
            )
            if still_recording or not segments:
                continue
            ready_ms = max(last_change_ms or 0, row["last_edited_time"] or 0)
            context = self.resolve_block_context(row["id"])
            title = block_title_from_properties(row["properties"])
            for started_ms, ended_ms in segments:
                started_at = local_datetime_from_notion_ms(started_ms)
                if not started_at:
                    continue
                contexts.append(
                    TranscriptionContext(
                        block_id=row["id"],
                        title=title,
                        started_at=started_at,
                        ended_at=local_datetime_from_notion_ms(ended_ms),
                        page_id=context.get("page_id"),
                        page_title=context.get("page_title"),
                        page_path=context.get("page_path"),
                        page_url=context.get("page_url"),
                        ready_at=local_datetime_from_notion_ms(ready_ms),
                    )
                )
        return contexts


def extract_db_audio_events(
    notion_db: Path,
    since_days: int | None = None,
) -> list[RecordingEvent]:
    if not notion_db.exists():
        return []
    try:
        db = LocalNotionDb(notion_db)
    except (OSError, sqlite3.Error):
        return []
    try:
        return db.audio_recording_events(since_days=since_days)
    except sqlite3.Error:
        return []
    finally:
        db.close()


def extract_db_transcription_contexts(
    notion_db: Path,
    since_days: int | None = None,
) -> list[TranscriptionContext]:
    if not notion_db.exists():
        return []
    try:
        db = LocalNotionDb(notion_db)
    except (OSError, sqlite3.Error):
        return []
    try:
        return db.transcription_contexts(since_days=since_days)
    except sqlite3.Error:
        return []
    finally:
        db.close()


def iter_files(root: Path) -> Iterable[Path]:
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        yield Path(entry.path)
        except (OSError, PermissionError):
            continue


def recording_store_roots(notion_root: Path) -> list[Path]:
    file_system = notion_root / "File System"
    if not file_system.exists():
        return []
    roots: list[Path] = []
    try:
        children = sorted(file_system.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    for child in children:
        root = child / "t"
        if root.is_dir():
            roots.append(root)
    return roots


def extract_events(notion_root: Path, since_days: int) -> list[RecordingEvent]:
    roots = [
        notion_root / "IndexedDB",
        notion_root / "Service Worker" / "CacheStorage",
    ]
    roots.extend(root / "Paths" for root in recording_store_roots(notion_root))
    cutoff = time.time() - since_days * 24 * 60 * 60
    events_by_key: dict[tuple[str, int], RecordingEvent] = {}
    for root in roots:
        if not root.exists():
            continue
        for path in iter_files(root):
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_mtime < cutoff or stat.st_size > 64 * 1024 * 1024:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            for match in AUDIO_NAME_RE.finditer(data):
                filename = match.group(0).decode("utf-8", errors="replace")
                recorded_at = parse_audio_recording_name(filename)
                if not recorded_at:
                    continue
                window = data[max(0, match.start() - 4096) : match.end() + 4096]
                ids = []
                for found in UUID_RE.findall(window):
                    normalized = normalize_uuid(found.decode("ascii", errors="ignore"))
                    if normalized and normalized not in ids:
                        ids.append(normalized)
                key = (filename, int(recorded_at.timestamp()))
                events_by_key[key] = RecordingEvent(
                    filename=filename,
                    recorded_at=recorded_at,
                    source_path=str(path),
                    byte_offset=match.start(),
                    ids=ids,
                )
    return sorted(events_by_key.values(), key=lambda item: item.recorded_at)


def scan_raw_candidates(
    notion_root: Path,
    *,
    min_size: int,
    since_days: int,
    ignore_before: dt.datetime | None = None,
    min_stable_seconds: int = DEFAULT_MIN_STABLE_SECONDS,
) -> list[RawCandidate]:
    raw_roots = recording_store_roots(notion_root)
    now_ts = time.time()
    cutoff = time.time() - since_days * 24 * 60 * 60
    if ignore_before:
        cutoff = max(cutoff, ignore_before.timestamp())
    candidates: list[RawCandidate] = []
    if not raw_roots:
        return candidates
    for raw_root in raw_roots:
        for path in iter_files(raw_root):
            try:
                stat = path.stat()
            except OSError:
                continue
            relative_parts = path.relative_to(raw_root).parts
            if path.name.startswith(".") or "Paths" in relative_parts:
                continue
            if stat.st_mtime < cutoff:
                continue
            if min_stable_seconds > 0 and now_ts - stat.st_mtime < min_stable_seconds:
                continue
            if not is_plausible_raw_pcm(path, min_size=min_size):
                continue
            mtime = local_datetime_from_ts(stat.st_mtime).replace(microsecond=0)
            candidates.append(
                RawCandidate(
                    raw_path=path,
                    size=stat.st_size,
                    mtime=mtime,
                    duration_seconds=raw_duration_seconds(stat.st_size),
                    expected_filename=audio_recording_name_from_dt(mtime),
                )
            )
    return sorted(candidates, key=lambda item: item.mtime)


def match_events(candidates: list[RawCandidate], events: list[RecordingEvent]) -> None:
    for candidate in candidates:
        exact = [event for event in events if event.filename == candidate.expected_filename]
        closest: RecordingEvent | None
        closest_delta: float
        if exact:
            closest = next((event for event in exact if event.page_id), exact[0])
            closest_delta = 0
        else:
            closest = None
            closest_delta = 999_999
            for event in events:
                delta = abs((event.recorded_at - candidate.mtime).total_seconds())
                if delta < closest_delta:
                    closest = event
                    closest_delta = delta
        if closest and closest_delta <= 2:
            candidate.event = closest
            candidate.page_id = candidate.page_id or closest.page_id
            candidate.page_title = candidate.page_title or closest.page_title
            candidate.page_path = candidate.page_path or closest.page_path
            candidate.page_url = candidate.page_url or closest.page_url
            candidate.source_block_id = candidate.source_block_id or closest.source_block_id


def match_transcription_contexts(
    candidates: list[RawCandidate],
    contexts: list[TranscriptionContext],
    notion_db: Path,
    *,
    now: dt.datetime | None = None,
    min_ready_seconds: int = TRANSCRIPTION_READY_SECONDS,
) -> None:
    now = now or dt.datetime.now().astimezone()
    for candidate in candidates:
        if candidate.event:
            continue
        candidate_started_at = candidate.mtime - dt.timedelta(
            seconds=candidate.duration_seconds
        )
        matches: list[tuple[float, str, TranscriptionContext]] = []
        for context in contexts:
            if not context.page_id:
                continue
            if not context.ended_at:
                continue
            ready_at = context.ready_at or context.ended_at
            if (now - ready_at).total_seconds() < min_ready_seconds:
                continue
            start_delta = abs(
                (context.started_at - candidate_started_at).total_seconds()
            )
            end_delta = 999_999.0
            if context.ended_at:
                end_delta = abs((context.ended_at - candidate.mtime).total_seconds())
            if (
                start_delta > TRANSCRIPTION_MATCH_WINDOW_SECONDS
                and end_delta > TRANSCRIPTION_MATCH_WINDOW_SECONDS
            ):
                continue
            if start_delta <= end_delta:
                score = start_delta
                reason = f"start_delta={start_delta:.1f}s"
            else:
                score = end_delta
                reason = f"end_delta={end_delta:.1f}s"
            if reason.startswith("start_delta=") and (
                candidate.duration_seconds < RAW_MIN_TRANSCRIPTION_START_MATCH_SECONDS
            ):
                continue
            matches.append((score, reason, context))
        if not matches:
            continue
        matches.sort(key=lambda item: item[0])
        best = matches[0]
        if (
            len(matches) > 1
            and matches[1][0] - best[0] < TRANSCRIPTION_AMBIGUITY_MARGIN_SECONDS
        ):
            exact_end_match = (
                best[1].startswith("end_delta=")
                and best[0] <= TRANSCRIPTION_EXACT_END_SECONDS
                and matches[1][0] > TRANSCRIPTION_EXACT_END_SECONDS
            )
            if not exact_end_match:
                continue
        _, reason, context = best
        ids = [context.block_id]
        if context.page_id:
            ids.append(context.page_id)
        candidate.event = RecordingEvent(
            filename=candidate.expected_filename,
            recorded_at=candidate.mtime,
            source_path=f"{notion_db}:transcription:{context.block_id}:{reason}",
            byte_offset=-1,
            ids=ids,
            page_id=context.page_id,
            page_title=context.page_title,
            page_path=context.page_path,
            page_url=context.page_url,
            source_block_id=context.block_id,
        )
        candidate.page_id = candidate.page_id or context.page_id
        candidate.page_title = candidate.page_title or context.page_title
        candidate.page_path = candidate.page_path or context.page_path
        candidate.page_url = candidate.page_url or context.page_url
        candidate.source_block_id = candidate.source_block_id or context.block_id


def transcription_group_key(candidate: RawCandidate) -> str | None:
    source = candidate.event.source_path if candidate.event else ""
    if ":transcription:" not in source:
        return None
    return candidate.source_block_id


def group_candidates_for_archive(
    candidates: list[RawCandidate],
) -> list[ArchiveCandidate]:
    selected: list[ArchiveCandidate] = []
    by_transcription: dict[str, list[RawCandidate]] = {}
    for candidate in candidates:
        key = transcription_group_key(candidate)
        if not key:
            archive_candidate = archive_candidate_from_raws([candidate])
            if archive_candidate:
                selected.append(archive_candidate)
            continue
        by_transcription.setdefault(key, []).append(candidate)
    for grouped in by_transcription.values():
        archive_candidate = archive_candidate_from_raws(grouped)
        if archive_candidate:
            selected.append(archive_candidate)
    return sorted(selected, key=lambda item: item.mtime)


def build_archive_paths(
    archive_dir: Path,
    candidate: ArchiveCandidate,
) -> tuple[Path, Path]:
    page_path = candidate.page_path or "_unmatched"
    segments = [safe_segment(segment) for segment in page_path.split("/") if segment.strip()]
    folder = archive_dir.joinpath(*segments)
    title = safe_segment(candidate.page_title or "Notion AI Meeting Notes")
    timestamp = candidate.mtime.strftime("%Y-%m-%d %H-%M-%S")
    filename = f"{timestamp} - {title}.wav"
    wav_path = folder / filename
    return wav_path, wav_path.with_suffix(".metadata.json")


def candidate_metadata(
    candidate: ArchiveCandidate,
    raw_sha256: str,
    wav_path: Path,
    metadata_path: Path,
) -> dict[str, Any]:
    metadata = {
        "raw_path": (
            str(candidate.raw_paths[0])
            if len(candidate.raw_paths) == 1
            else json.dumps([str(path) for path in candidate.raw_paths], ensure_ascii=False)
        ),
        "raw_size": candidate.size,
        "raw_mtime": max(part.candidate.raw_path.stat().st_mtime for part in candidate.parts),
        "raw_sha256": raw_sha256,
        "wav_path": str(wav_path),
        "metadata_path": str(metadata_path),
        "recorded_at": candidate.mtime.isoformat(),
        "duration_seconds": candidate.duration_seconds,
        "expected_filename": candidate.expected_filename,
        "page_id": candidate.page_id,
        "page_title": candidate.page_title,
        "page_path": candidate.page_path,
        "page_url": candidate.page_url,
        "source_block_id": candidate.source_block_id,
        "event": dataclasses.asdict(candidate.event) if candidate.event else None,
    }
    if len(candidate.candidates) > 1 or any(
        part.offset_bytes or part.silence_before_bytes for part in candidate.parts
    ):
        metadata["merged_parts"] = [
            {
                "raw_path": str(part.candidate.raw_path),
                "raw_size": part.candidate.size,
                "raw_mtime": part.candidate.raw_path.stat().st_mtime,
                "started_at": candidate_started_at(part.candidate).isoformat(),
                "ended_at": candidate_ended_at(part.candidate).isoformat(),
                "offset_bytes": part.offset_bytes,
                "included_bytes": part.included_bytes,
                "silence_before_bytes": part.silence_before_bytes,
            }
            for part in candidate.parts
        ]
    return metadata


def load_config(path: Path | None) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if path and path.exists():
        config = json.loads(path.read_text())
    return config


def default_config() -> dict[str, Any]:
    return {
        "notion_root": DEFAULT_NOTION_ROOT,
        "notion_db": DEFAULT_NOTION_DB,
        "archive_dir": DEFAULT_ARCHIVE_DIR,
        "notion_token_env": "NOTION_API_KEY",
        "notion_token_keychain_service": DEFAULT_KEYCHAIN_SERVICE,
        "notion_version": DEFAULT_NOTION_VERSION,
        "delete_after_upload": True,
        "fallback_page_id": None,
    }


def resolve_config_path(path: Path | None) -> Path:
    return expand(path or DEFAULT_CONFIG_PATH)


def ensure_config_file(path: Path) -> dict[str, Any]:
    if path.exists():
        return load_config(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    config = default_config()
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return config


def notion_client_from_config(config: dict[str, Any]) -> NotionClient | None:
    env_name = config.get("notion_token_env", "NOTION_API_KEY")
    token = read_keychain_token(
        config.get("notion_token_keychain_service", DEFAULT_KEYCHAIN_SERVICE)
    )
    if not token:
        token = os.environ.get(env_name)
    if not token:
        return None
    return NotionClient(token, version=config.get("notion_version", DEFAULT_NOTION_VERSION))


def read_keychain_token(service: str | None) -> str | None:
    if not service:
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", service],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    token = result.stdout.strip()
    return token or None


def write_keychain_token(service: str, token: str) -> None:
    result = subprocess.run(
        [
            "security",
            "add-generic-password",
            "-a",
            os.environ.get("USER", getpass.getuser()),
            "-s",
            service,
            "-w",
            token,
            "-U",
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(f"could not save token to Keychain: {detail}")


def choose_python() -> str:
    if Path("/usr/bin/python3").exists():
        return "/usr/bin/python3"
    return sys.executable or shutil.which("python3") or "python3"


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def log_dir_path() -> Path:
    return expand(DEFAULT_LOG_DIR)


def log_paths() -> tuple[Path, Path]:
    log_dir = log_dir_path()
    return (
        log_dir / "notion-ai-meeting-notes-archiver.out.log",
        log_dir / "notion-ai-meeting-notes-archiver.err.log",
    )


def plist_program_arguments(path: Path | None = None) -> list[str]:
    path = path or launch_agent_path()
    if not path.exists():
        return []
    try:
        with path.open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException):
        return []
    arguments = data.get("ProgramArguments", [])
    return arguments if isinstance(arguments, list) else []


def plist_argument_value(arguments: list[str], name: str) -> str | None:
    try:
        index = arguments.index(name)
    except ValueError:
        return None
    if index + 1 >= len(arguments):
        return None
    return str(arguments[index + 1])


def existing_ignore_before() -> str | None:
    return plist_argument_value(plist_program_arguments(), "--ignore-before")


def install_support_files(app_dir: Path) -> None:
    source_dir = Path(__file__).resolve().parent
    app_dir.mkdir(parents=True, exist_ok=True)
    for name in [
        "notion_ai_meeting_notes_archiver.py",
        "config.example.json",
        "README.md",
        "DEVELOPMENT.md",
    ]:
        source = source_dir / name
        if not source.exists():
            continue
        target = app_dir / name
        try:
            if source.samefile(target):
                continue
        except OSError:
            pass
        shutil.copy2(source, target)


def write_launch_agent(
    *,
    python_path: str,
    app_dir: Path,
    config_path: Path,
    ignore_before: str,
    min_stable_seconds: int,
    interval_seconds: int,
) -> Path:
    log_dir = log_dir_path()
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path = launch_agent_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_path, stderr_path = log_paths()
    data = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [
            python_path,
            "-u",
            str(app_dir / "notion_ai_meeting_notes_archiver.py"),
            "--config",
            str(config_path),
            "--ignore-before",
            ignore_before,
            "--min-size-mb",
            "1",
            "--min-stable-seconds",
            str(min_stable_seconds),
            "watch",
            "--upload",
            "--interval",
            str(interval_seconds),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(stdout_path),
        "StandardErrorPath": str(stderr_path),
    }
    with plist_path.open("wb") as fh:
        plistlib.dump(data, fh, sort_keys=False)
    return plist_path


def run_checked(command: list[str], *, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0 and not allow_failure:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(f"{' '.join(command)} failed: {detail}")
    return result


def restart_launch_agent(plist_path: Path) -> None:
    domain = f"gui/{os.getuid()}"
    run_checked(["plutil", "-lint", str(plist_path)])
    run_checked(["launchctl", "bootout", domain, str(plist_path)], allow_failure=True)
    run_checked(["launchctl", "bootstrap", domain, str(plist_path)])
    run_checked(["launchctl", "kickstart", "-k", f"{domain}/{LAUNCH_AGENT_LABEL}"])


def launch_agent_status() -> tuple[str, str]:
    result = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "not loaded"
        return "stopped", detail
    for line in result.stdout.splitlines():
        if "state =" in line:
            return ("running" if "running" in line else "loaded", line.strip())
    return "loaded", "loaded"


def last_nonempty_line(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.strip():
            return line.strip()
    return None


def stderr_is_older_than_stdout(stdout_path: Path, stderr_path: Path) -> bool:
    try:
        return stderr_path.stat().st_mtime <= stdout_path.stat().st_mtime
    except OSError:
        return False


def uploaded_manifest_summary(archive_dir: Path) -> dict[str, Any]:
    manifest_path = archive_dir / ".notion_meeting_notes_manifest.sqlite3"
    if not manifest_path.exists():
        return {"count": 0, "last": None}
    try:
        conn = sqlite3.connect(manifest_path)
        conn.row_factory = sqlite3.Row
        count = conn.execute(
            "SELECT COUNT(*) FROM recordings WHERE uploaded_at IS NOT NULL"
        ).fetchone()[0]
        row = conn.execute(
            """
            SELECT uploaded_at, page_title, page_path, wav_path
            FROM recordings
            WHERE uploaded_at IS NOT NULL
            ORDER BY uploaded_at DESC
            LIMIT 1
            """
        ).fetchone()
        conn.close()
    except sqlite3.Error:
        return {"count": 0, "last": None}
    return {"count": count, "last": dict(row) if row else None}


def resolve_candidates(
    candidates: list[RawCandidate],
    client: NotionClient | None,
    fallback_page_id: str | None = None,
) -> None:
    if not client:
        if fallback_page_id:
            for candidate in candidates:
                candidate.page_id = candidate.page_id or fallback_page_id
                candidate.page_path = candidate.page_path or f"notion-page-{fallback_page_id}"
        return
    for candidate in candidates:
        if candidate.page_id:
            title, path = resolve_page_path(client, candidate.page_id)
            page = client.get_page(candidate.page_id) or {}
            candidate.page_title = title or candidate.page_title
            candidate.page_path = path or candidate.page_path
            candidate.page_url = page.get("url") or candidate.page_url
            continue
        ids = candidate.event.ids if candidate.event else []
        page_id, title, path, url, source_block_id = resolve_page_for_ids(client, ids)
        if not page_id and fallback_page_id:
            page_id = normalize_uuid(fallback_page_id)
            if page_id:
                title, path = resolve_page_path(client, page_id)
                page = client.get_page(page_id) or {}
                url = page.get("url")
        candidate.page_id = page_id
        candidate.page_title = title
        candidate.page_path = path
        candidate.page_url = url
        candidate.source_block_id = source_block_id


def scan_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    notion_root = expand(args.notion_root or config.get("notion_root", DEFAULT_NOTION_ROOT))
    notion_db = expand(args.notion_db or config.get("notion_db", DEFAULT_NOTION_DB))
    events = extract_db_audio_events(
        notion_db,
        since_days=args.since_days,
    ) + extract_events(notion_root, args.since_days)
    candidates = scan_raw_candidates(
        notion_root,
        min_size=args.min_size_mb * 1024 * 1024,
        since_days=args.since_days,
        ignore_before=parse_local_datetime(args.ignore_before),
        min_stable_seconds=args.min_stable_seconds,
    )
    match_events(candidates, events)
    match_transcription_contexts(
        candidates,
        extract_db_transcription_contexts(notion_db, since_days=args.since_days),
        notion_db,
        min_ready_seconds=max(args.min_stable_seconds, TRANSCRIPTION_READY_SECONDS),
    )
    client = notion_client_from_config(config) if args.resolve else None
    resolve_candidates(candidates, client, args.fallback_page_id or config.get("fallback_page_id"))
    archive_candidates = group_candidates_for_archive(candidates)
    if args.json:
        print(
            json.dumps(
                {
                    "notion_root": str(notion_root),
                    "notion_db": str(notion_db),
                    "events": [dataclasses.asdict(event) for event in events],
                    "candidates": [
                        {
                            **dataclasses.asdict(candidate),
                            "raw_path": str(candidate.raw_path),
                        }
                        for candidate in candidates
                    ],
                    "archive_candidates": [
                        {
                            "raw_paths": [str(path) for path in candidate.raw_paths],
                            "raw_size": candidate.size,
                            "recorded_at": candidate.mtime.isoformat(),
                            "duration_seconds": candidate.duration_seconds,
                            "expected_filename": candidate.expected_filename,
                            "page_id": candidate.page_id,
                            "page_title": candidate.page_title,
                            "page_path": candidate.page_path,
                            "page_url": candidate.page_url,
                            "source_block_id": candidate.source_block_id,
                            "merged_parts": [
                                {
                                    "raw_path": str(part.candidate.raw_path),
                                    "offset_bytes": part.offset_bytes,
                                    "included_bytes": part.included_bytes,
                                    "silence_before_bytes": part.silence_before_bytes,
                                }
                                for part in candidate.parts
                            ],
                        }
                        for candidate in archive_candidates
                    ],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
        return 0
    print(f"Notion root: {notion_root}")
    print(f"Notion DB: {notion_db}")
    print(
        f"Found {len(events)} metadata event(s), {len(candidates)} raw candidate(s), "
        f"{len(archive_candidates)} archive candidate(s)."
    )
    for candidate in archive_candidates:
        mark = "matched" if candidate.event else "unmatched"
        page = candidate.page_path or "-"
        print(
            f"{candidate.mtime:%Y-%m-%d %H:%M:%S}  "
            f"{candidate.size:>12} bytes  {mark:9}  "
            f"{candidate.duration_seconds / 60:7.1f} min  {page}"
        )
        print(f"  raw: {candidate.display_source()}")
        if len(candidate.parts) > 1:
            print(f"  merged parts: {len(candidate.parts)}")
        print(f"  name: {candidate.expected_filename}")
        if candidate.event:
            print(f"  event: {candidate.event.source_path}")
            if candidate.event.ids:
                print(f"  ids: {', '.join(candidate.event.ids[:8])}")
    return 0


def archive_once(args: argparse.Namespace, config: dict[str, Any]) -> int:
    notion_root = expand(args.notion_root or config.get("notion_root", DEFAULT_NOTION_ROOT))
    notion_db = expand(args.notion_db or config.get("notion_db", DEFAULT_NOTION_DB))
    archive_dir = expand(args.archive_dir or config.get("archive_dir", DEFAULT_ARCHIVE_DIR))
    if not getattr(args, "_archive_lock_held", False):
        try:
            with archive_process_lock(archive_dir, enabled=not args.dry_run):
                setattr(args, "_archive_lock_held", True)
                try:
                    return archive_once(args, config)
                finally:
                    delattr(args, "_archive_lock_held")
        except RuntimeError as exc:
            print(f"archive skipped: {exc}")
            return 1
    candidates = scan_raw_candidates(
        notion_root,
        min_size=args.min_size_mb * 1024 * 1024,
        since_days=args.since_days,
        ignore_before=parse_local_datetime(args.ignore_before),
        min_stable_seconds=args.min_stable_seconds,
    )
    manifest = None if args.dry_run else Manifest(archive_dir)
    delete_after_upload = bool(config.get("delete_after_upload", False))
    uploaded = 0
    archived = 0
    skipped = 0
    deleted = 0
    if candidates:
        events = extract_db_audio_events(
            notion_db,
            since_days=args.since_days,
        ) + extract_events(notion_root, args.since_days)
        match_events(candidates, events)
        match_transcription_contexts(
            candidates,
            extract_db_transcription_contexts(notion_db, since_days=args.since_days),
            notion_db,
            min_ready_seconds=max(args.min_stable_seconds, TRANSCRIPTION_READY_SECONDS),
        )
        if getattr(args, "only_transcription_matches", False):
            candidates = [
                candidate
                for candidate in candidates
                if candidate.event and ":transcription:" in candidate.event.source_path
            ]
        if not args.include_unmatched:
            candidates = [candidate for candidate in candidates if candidate.event]
    client = notion_client_from_config(config) if args.upload and not args.dry_run else None
    fallback_page_id = args.fallback_page_id or config.get("fallback_page_id")
    resolve_candidates(candidates, client, fallback_page_id)
    archive_candidates = group_candidates_for_archive(candidates)
    for candidate in archive_candidates:
        raw_sha256 = "" if args.dry_run else archive_candidate_sha256(candidate)
        existing = manifest.get(raw_sha256) if manifest else None
        wav_path, metadata_path = build_archive_paths(archive_dir, candidate)
        if existing and existing.get("uploaded_at") and args.upload and not args.force:
            existing_wav = Path(existing["wav_path"])
            existing_metadata = (
                Path(existing["metadata_path"]) if existing.get("metadata_path") else None
            )
            if delete_after_upload:
                deleted += delete_local_archive_files(
                    existing_wav,
                    existing_metadata,
                    archive_dir,
                )
            skipped += 1
            print(f"skip uploaded existing: {existing['wav_path']}")
            continue
        if existing and Path(existing["wav_path"]).exists() and not args.force:
            wav_path = Path(existing["wav_path"])
            if existing.get("metadata_path"):
                metadata_path = Path(existing["metadata_path"])
            skipped += 1
            print(f"skip existing: {existing['wav_path']}")
        else:
            print(f"archive: {candidate.display_source()} -> {wav_path}")
            if not args.dry_run:
                convert_archive_candidate_to_wav(candidate, wav_path)
                metadata = candidate_metadata(candidate, raw_sha256, wav_path, metadata_path)
                metadata_path.parent.mkdir(parents=True, exist_ok=True)
                metadata_path.write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2, default=str)
                )
                manifest.upsert(metadata)
            archived += 1
        if args.upload:
            page_id = candidate.page_id or fallback_page_id
            if args.dry_run:
                if page_id:
                    print(f"dry-run upload: {wav_path} -> page {page_id}")
                else:
                    print(
                        "dry-run upload skipped: page could not be resolved for "
                        f"{candidate.display_source()}"
                    )
                continue
            if not client:
                print("upload skipped: Notion token is not set in Keychain or environment")
                continue
            if not page_id:
                print(
                    "upload skipped: page could not be resolved for "
                    f"{candidate.display_source()}"
                )
                continue
            if existing and existing.get("uploaded_at") and not args.force:
                print(f"upload skipped existing: {existing['wav_path']}")
                continue
            if not client.can_append_children(page_id):
                print(
                    "upload skipped: page is not shared with integration "
                    f"or cannot be found: {page_id}"
                )
                continue
            if wav_path.exists():
                target_wav = wav_path
            elif existing and existing.get("wav_path"):
                target_wav = Path(existing["wav_path"])
            else:
                print(f"upload skipped: WAV file is missing for {candidate.display_source()}")
                continue
            if not args.force:
                try:
                    remote = client.find_archived_audio(
                        page_id,
                        raw_sha256,
                        target_wav.name,
                    )
                except NotionApiError as exc:
                    print(
                        "upload skipped: could not check existing archive marker "
                        f"for {page_id}: {str(exc).splitlines()[0]}"
                    )
                    continue
                if remote:
                    metadata = candidate_metadata(candidate, raw_sha256, target_wav, metadata_path)
                    metadata["uploaded_block_id"] = remote.get("uploaded_block_id")
                    metadata["uploaded_at"] = now_iso()
                    metadata_path.parent.mkdir(parents=True, exist_ok=True)
                    metadata_path.write_text(
                        json.dumps(metadata, ensure_ascii=False, indent=2, default=str)
                    )
                    manifest.upsert(metadata)
                    if delete_after_upload:
                        deleted += delete_local_archive_files(
                            target_wav,
                            metadata_path,
                            archive_dir,
                        )
                    skipped += 1
                    print(f"skip existing remote: {target_wav.name} -> {page_id}")
                    continue
            try:
                response = client.upload_file(target_wav, target_wav.name)
                upload_id = response["id"]
                uploaded_block_id, attach_method = client.attach_audio(
                    page_id,
                    upload_id,
                    target_wav.name,
                    raw_sha256,
                )
            except NotionApiError as exc:
                print(
                    "upload failed: "
                    f"{target_wav.name} -> {page_id}: {str(exc).splitlines()[0]}"
                )
                continue
            metadata = candidate_metadata(candidate, raw_sha256, target_wav, metadata_path)
            metadata["file_upload_id"] = upload_id
            metadata["uploaded_block_id"] = uploaded_block_id
            metadata["attach_method"] = attach_method
            metadata["uploaded_at"] = now_iso()
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            metadata_path.write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2, default=str)
            )
            manifest.upsert(metadata)
            if delete_after_upload:
                deleted += delete_local_archive_files(target_wav, metadata_path, archive_dir)
            uploaded += 1
            print(f"uploaded: {target_wav.name} -> {page_id} ({attach_method})")
    print(
        "done: "
        f"archived={archived}, skipped={skipped}, uploaded={uploaded}, "
        f"deleted={deleted}"
    )
    return 0


def cleanup_uploaded_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    archive_dir = expand(args.archive_dir or config.get("archive_dir", DEFAULT_ARCHIVE_DIR))
    try:
        with archive_process_lock(archive_dir, enabled=not args.dry_run):
            return cleanup_uploaded_locked(args, archive_dir)
    except RuntimeError as exc:
        print(f"cleanup skipped: {exc}")
        return 1


def cleanup_uploaded_locked(args: argparse.Namespace, archive_dir: Path) -> int:
    manifest = Manifest(archive_dir)
    deleted = 0
    matched = 0
    for record in manifest.uploaded_records():
        wav_path = Path(record["wav_path"])
        metadata_path = (
            Path(record["metadata_path"]) if record.get("metadata_path") else None
        )
        if not wav_path.exists() and not (metadata_path and metadata_path.exists()):
            continue
        matched += 1
        if args.dry_run:
            print(f"dry-run delete: {wav_path}")
            if metadata_path:
                print(f"dry-run delete: {metadata_path}")
            continue
        count = delete_local_archive_files(wav_path, metadata_path, archive_dir)
        deleted += count
        print(f"deleted local archive files: {record['recorded_at']} {record['page_title']}")
    print(f"done: matched={matched}, deleted={deleted}")
    return 0


def setup_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    if sys.platform != "darwin":
        print("FAIL: このツールはmacOS専用です。")
        return 1

    app_dir = expand(DEFAULT_APP_DIR)
    config_path = resolve_config_path(args.config)
    print("Notion AI Meeting Notes Archiver のセットアップを開始します。")

    install_support_files(app_dir)
    config = ensure_config_file(config_path)
    service = config.get("notion_token_keychain_service", DEFAULT_KEYCHAIN_SERVICE)

    token = os.environ.get("NOTION_PAT")
    if not token and not read_keychain_token(service) and sys.stdin.isatty():
        print("NotionのPersonal Access TokenをKeychainに保存します。")
        token = getpass.getpass("Notion PATを貼り付けてください（入力は表示されません）: ").strip()
    if token:
        write_keychain_token(service, token)
        print(f"OK: Keychain service '{service}' にNotion PATを保存しました。")
    elif read_keychain_token(service):
        print(f"OK: 既存のKeychain service '{service}' を使います。")
    else:
        print("WARN: Notion PATがまだ保存されていません。あとでsetupを再実行してください。")

    test_page = args.test_page_url or args.test_page_id
    if not test_page and not args.skip_page_test and sys.stdin.isatty():
        test_page = input(
            "書き込みテスト用のNotionページURLを貼ってください（省略可）: "
        ).strip()

    ignore_before = (
        args.ignore_before
        or existing_ignore_before()
        or dt.datetime.now().astimezone().isoformat(timespec="seconds")
    )
    plist_path = write_launch_agent(
        python_path=choose_python(),
        app_dir=app_dir,
        config_path=config_path,
        ignore_before=ignore_before,
        min_stable_seconds=args.min_stable_seconds,
        interval_seconds=args.interval,
    )
    print(f"OK: LaunchAgentを作成しました: {plist_path}")

    if not args.no_start:
        restart_launch_agent(plist_path)
        print(f"OK: 常駐監視を開始しました（{args.interval}秒間隔）。")
    else:
        print("WARN: --no-start のため常駐監視は開始していません。")

    doctor_args = argparse.Namespace(
        notion_root=args.notion_root,
        notion_db=args.notion_db,
        archive_dir=args.archive_dir,
        no_api=False,
        test_page_id=test_page,
    )
    result = doctor_command(doctor_args, load_config(config_path))
    if result == 0:
        print("セットアップ完了です。次回以降は status で状態を確認できます。")
    else:
        print("セットアップは完了しましたが、確認項目に失敗があります。上のFAILを確認してください。")
    return result


def status_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    config_path = resolve_config_path(args.config)
    if config_path.exists():
        config = load_config(config_path)
    else:
        config = {**default_config(), **config}
    notion_root = expand(args.notion_root or config.get("notion_root", DEFAULT_NOTION_ROOT))
    notion_db = expand(args.notion_db or config.get("notion_db", DEFAULT_NOTION_DB))
    archive_dir = expand(args.archive_dir or config.get("archive_dir", DEFAULT_ARCHIVE_DIR))
    recording_roots = recording_store_roots(notion_root)
    service = config.get("notion_token_keychain_service", DEFAULT_KEYCHAIN_SERVICE)
    env_name = config.get("notion_token_env", "NOTION_API_KEY")
    arguments = plist_program_arguments()
    state, state_detail = launch_agent_status()
    stdout_path, stderr_path = log_paths()
    manifest = uploaded_manifest_summary(archive_dir)

    print("Notion AI Meeting Notes Archiver status")
    print(f"常駐: {'動作中' if state == 'running' else '停止中'} ({state_detail})")
    if arguments:
        interval = plist_argument_value(arguments, "--interval") or "-"
        stable = plist_argument_value(arguments, "--min-stable-seconds") or "-"
        print(f"監視間隔: {interval}秒")
        print(f"録音安定待ち: {stable}秒")
    else:
        print("LaunchAgent: 未インストール")
    print(f"設定ファイル: {config_path if config_path.exists() else '未作成'}")
    if recording_roots:
        print(f"Notion録音保存先: OK ({len(recording_roots)}個)")
    else:
        print("Notion録音保存先: 見つかりません")
    print(f"Notion DB: {'OK' if notion_db.exists() else '見つかりません'}")
    if read_keychain_token(service):
        print(f"Notion token: Keychain service '{service}'")
    elif os.environ.get(env_name):
        print(f"Notion token: 環境変数 '{env_name}'")
    else:
        print("Notion token: 未設定")

    print(f"アップロード済み: {manifest['count']}件")
    if manifest["last"]:
        last = manifest["last"]
        title = last.get("page_path") or last.get("page_title") or "-"
        print(f"最終アップロード: {last.get('uploaded_at')}  {title}")

    last_out = last_nonempty_line(stdout_path)
    last_err = last_nonempty_line(stderr_path)
    if last_err and last_out and stderr_is_older_than_stdout(stdout_path, stderr_path):
        last_err = None
    print(f"最新ログ: {last_out or 'なし'}")
    print(f"最新エラー: {last_err or 'なし'}")
    return 0


def doctor_status(state: str, label: str, detail: str) -> None:
    print(f"{state}: {label}: {detail}")


def doctor_notion_write_test(client: NotionClient, page_id_or_url: str) -> tuple[bool, str]:
    page_id = extract_notion_id(page_id_or_url)
    if not page_id:
        return False, f"invalid Notion page ID or URL: {page_id_or_url}"
    if not client.can_append_children(page_id):
        return False, f"page cannot be found or appended to: {page_id}"
    marker = f"Notion AI Meeting Notes Archiver doctor write test: {now_iso()}"
    response = client.append_paragraph_block(page_id, marker)
    results = response.get("results") or []
    block_id = results[-1].get("id") if results else None
    if not block_id:
        return False, f"write succeeded but response did not include a block ID: {page_id}"
    try:
        client.archive_block(block_id)
    except NotionApiError as exc:
        return True, (
            f"write succeeded on {page_id}, but cleanup failed for block "
            f"{block_id}: {str(exc).splitlines()[0]}"
        )
    return True, f"appended and archived a test paragraph on {page_id}"


def doctor_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    notion_root = expand(args.notion_root or config.get("notion_root", DEFAULT_NOTION_ROOT))
    notion_db = expand(args.notion_db or config.get("notion_db", DEFAULT_NOTION_DB))
    archive_dir = expand(args.archive_dir or config.get("archive_dir", DEFAULT_ARCHIVE_DIR))
    recording_roots = recording_store_roots(notion_root)
    failures = 0

    if notion_root.exists():
        doctor_status("OK", "Notion root", str(notion_root))
    else:
        doctor_status("FAIL", "Notion root", f"missing: {notion_root}")
        failures += 1

    if recording_roots:
        detail = ", ".join(str(root) for root in recording_roots)
        doctor_status("OK", "Local recording stores", detail)
    else:
        doctor_status(
            "FAIL",
            "Local recording stores",
            f"missing: {notion_root / 'File System' / '*' / 't'}",
        )
        failures += 1

    if notion_db.exists():
        try:
            db = LocalNotionDb(notion_db)
            db.close()
            doctor_status("OK", "Notion DB", f"readable snapshot: {notion_db}")
        except (OSError, sqlite3.Error) as exc:
            doctor_status("FAIL", "Notion DB", f"cannot read snapshot: {exc}")
            failures += 1
    else:
        doctor_status("FAIL", "Notion DB", f"missing: {notion_db}")
        failures += 1

    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        probe = archive_dir / ".doctor-write-test"
        probe.write_text(now_iso())
        probe.unlink(missing_ok=True)
        doctor_status("OK", "Archive directory", str(archive_dir))
    except OSError as exc:
        doctor_status("FAIL", "Archive directory", f"not writable: {exc}")
        failures += 1

    service = config.get("notion_token_keychain_service", DEFAULT_KEYCHAIN_SERVICE)
    env_name = config.get("notion_token_env", "NOTION_API_KEY")
    keychain_token = read_keychain_token(service)
    env_token = os.environ.get(env_name)
    if keychain_token:
        doctor_status("OK", "Notion token", f"found in Keychain service '{service}'")
    elif env_token:
        doctor_status("WARN", "Notion token", f"using fallback environment variable '{env_name}'")
    else:
        doctor_status("FAIL", "Notion token", f"missing Keychain service '{service}'")
        failures += 1

    token = keychain_token or env_token
    client: NotionClient | None = None
    if token and not args.no_api:
        try:
            client = NotionClient(
                token,
                version=config.get("notion_version", DEFAULT_NOTION_VERSION),
            )
            me = client.request_json("GET", "/users/me")
            doctor_status(
                "OK",
                "Notion API",
                f"authenticated as {me.get('name') or me.get('id') or 'unknown'}",
            )
        except NotionApiError as exc:
            doctor_status("FAIL", "Notion API", str(exc).splitlines()[0])
            failures += 1
    elif token:
        doctor_status("WARN", "Notion API", "skipped by --no-api")

    test_page_id = args.test_page_id or getattr(args, "test_page_url", None)
    if test_page_id:
        if not token:
            doctor_status("FAIL", "Notion write test", "Notion token is missing")
            failures += 1
        elif args.no_api:
            doctor_status("FAIL", "Notion write test", "requires API; remove --no-api")
            failures += 1
        elif client:
            try:
                ok, detail = doctor_notion_write_test(client, test_page_id)
            except NotionApiError as exc:
                ok = False
                detail = str(exc).splitlines()[0]
            doctor_status("OK" if ok else "FAIL", "Notion write test", detail)
            if not ok:
                failures += 1

    launch_agent = (
        Path.home()
        / "Library"
        / "LaunchAgents"
        / "com.local.notion-ai-meeting-notes-archiver.plist"
    )
    if launch_agent.exists():
        doctor_status("OK", "LaunchAgent", str(launch_agent))
    else:
        doctor_status("WARN", "LaunchAgent", f"not installed: {launch_agent}")

    return 1 if failures else 0


def watch_command(args: argparse.Namespace, config: dict[str, Any]) -> int:
    print(f"watching every {args.interval}s; press Ctrl-C to stop")
    while True:
        try:
            archive_once(args, config)
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("stopped")
            return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Archive and upload Notion AI Meeting Notes local recordings."
    )
    parser.add_argument("--config", type=Path, help="JSON config path")
    parser.add_argument("--notion-root", help="Notion partition root")
    parser.add_argument("--notion-db", help="Notion SQLite database path")
    parser.add_argument("--archive-dir", help="Archive directory")
    parser.add_argument("--since-days", type=int, default=14)
    parser.add_argument("--min-size-mb", type=int, default=5)
    parser.add_argument(
        "--min-stable-seconds",
        type=int,
        default=DEFAULT_MIN_STABLE_SECONDS,
        help=(
            "Only process raw recordings whose modified time has been stable "
            f"for at least this many seconds; default: {DEFAULT_MIN_STABLE_SECONDS}"
        ),
    )
    parser.add_argument("--ignore-before", help="Ignore raw recordings older than this ISO datetime")
    parser.add_argument("--fallback-page-id", help="Page ID to use when auto-resolution fails")
    sub = parser.add_subparsers(dest="command", required=True)

    setup = sub.add_parser("setup", help="Set up Keychain, config, and LaunchAgent")
    setup.add_argument("--test-page-id", help="Notion page ID for a write test")
    setup.add_argument("--test-page-url", help="Notion page URL for a write test")
    setup.add_argument("--skip-page-test", action="store_true", help="Skip interactive page write test")
    setup.add_argument("--no-start", action="store_true", help="Write files but do not start LaunchAgent")
    setup.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_WATCH_INTERVAL_SECONDS,
        help=f"Watcher interval in seconds; default: {DEFAULT_WATCH_INTERVAL_SECONDS}",
    )

    sub.add_parser("status", help="Show a friendly local status summary")

    scan = sub.add_parser("scan", help="List raw recording candidates")
    scan.add_argument("--json", action="store_true", help="Print JSON")
    scan.add_argument("--resolve", action="store_true", help="Resolve pages using Notion API")

    archive = sub.add_parser("archive", help="Convert and optionally upload recordings")
    archive.add_argument("--include-unmatched", action="store_true")
    archive.add_argument(
        "--only-transcription-matches",
        action="store_true",
        help="Only process candidates matched through local transcription blocks",
    )
    archive.add_argument("--force", action="store_true")
    archive.add_argument("--dry-run", action="store_true")
    archive.add_argument("--upload", action="store_true")

    cleanup = sub.add_parser(
        "cleanup-uploaded",
        help="Delete local WAV/metadata files for manifest records already uploaded",
    )
    cleanup.add_argument("--dry-run", action="store_true")

    doctor = sub.add_parser("doctor", help="Check local setup and Notion API access")
    doctor.add_argument("--no-api", action="store_true", help="Skip Notion API request")
    doctor.add_argument(
        "--test-page-id",
        help=(
            "Append and immediately archive a small paragraph to verify Notion "
            "write access for a page ID or URL"
        ),
    )
    doctor.add_argument(
        "--test-page-url",
        help=(
            "Append and immediately archive a small paragraph to verify Notion "
            "write access for a page URL"
        ),
    )

    watch = sub.add_parser("watch", help="Poll for new recordings")
    watch.add_argument("--include-unmatched", action="store_true")
    watch.add_argument("--force", action="store_true")
    watch.add_argument("--dry-run", action="store_true")
    watch.add_argument("--upload", action="store_true")
    watch.add_argument("--interval", type=int, default=DEFAULT_WATCH_INTERVAL_SECONDS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.config)
    if args.command == "setup":
        return setup_command(args, config)
    if args.command == "status":
        return status_command(args, config)
    if args.command == "scan":
        return scan_command(args, config)
    if args.command == "archive":
        return archive_once(args, config)
    if args.command == "cleanup-uploaded":
        return cleanup_uploaded_command(args, config)
    if args.command == "doctor":
        return doctor_command(args, config)
    if args.command == "watch":
        return watch_command(args, config)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
