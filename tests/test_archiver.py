from __future__ import annotations

import datetime as dt
import hashlib
import os
import sqlite3
import struct
import tempfile
import time
import unittest
from pathlib import Path

import notion_ai_meeting_notes_archiver as arch


TZ = dt.datetime.now().astimezone().tzinfo


def local_dt(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime(2026, 6, 3, hour, minute, second, tzinfo=TZ)


class FakeNotionClient(arch.NotionClient):
    def __init__(self) -> None:
        super().__init__("test-token")
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []

    def request_json(
        self,
        method: str,
        path_or_url: str,
        body: dict[str, object] | None = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> dict[str, object]:
        self.calls.append((method, path_or_url, body))
        if method == "PATCH" and path_or_url.endswith("/children"):
            return {"results": [{"id": "test-block-id"}]}
        return {"id": "test-block-id"}


class ArchiverTests(unittest.TestCase):
    def test_transcription_match_skips_ambiguous_candidates(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=60 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 10),
            duration_seconds=600,
            expected_filename="Audio Recording 2026-06-03 at 12.10.00 PM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(12, 0),
                ended_at=None,
                page_id="page-1",
            ),
            arch.TranscriptionContext(
                block_id="block-2",
                title=None,
                started_at=local_dt(12, 0, 5),
                ended_at=None,
                page_id="page-2",
            ),
        ]

        arch.match_transcription_contexts([candidate], contexts, Path("notion.db"))

        self.assertIsNone(candidate.event)

    def test_transcription_match_accepts_clear_best_candidate(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=60 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 10),
            duration_seconds=600,
            expected_filename="Audio Recording 2026-06-03 at 12.10.00 PM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(12, 0),
                ended_at=local_dt(12, 10),
                page_id="page-1",
            ),
            arch.TranscriptionContext(
                block_id="block-2",
                title=None,
                started_at=local_dt(12, 0, 30),
                ended_at=local_dt(12, 10, 30),
                page_id="page-2",
            ),
        ]

        arch.match_transcription_contexts([candidate], contexts, Path("notion.db"))

        self.assertIsNotNone(candidate.event)
        self.assertEqual(candidate.page_id, "page-1")

    def test_transcription_match_rejects_recently_edited_context(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=60 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 10),
            duration_seconds=600,
            expected_filename="Audio Recording 2026-06-03 at 12.10.00 PM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(12, 0),
                ended_at=local_dt(12, 9, 45),
                page_id="page-1",
            ),
        ]

        arch.match_transcription_contexts(
            [candidate],
            contexts,
            Path("notion.db"),
            now=local_dt(12, 10),
            min_ready_seconds=600,
        )

        self.assertIsNone(candidate.event)

    def test_group_candidates_for_archive_merges_split_transcription(self) -> None:
        first = arch.RawCandidate(
            raw_path=Path("/tmp/small"),
            size=600 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 10),
            duration_seconds=600,
            expected_filename="first.wav",
            source_block_id="transcription-1",
            event=arch.RecordingEvent(
                filename="first.wav",
                recorded_at=local_dt(12, 10),
                source_path="notion.db:transcription:transcription-1:start_delta=0.0s",
                byte_offset=-1,
                ids=["transcription-1"],
            ),
        )
        second = arch.RawCandidate(
            raw_path=Path("/tmp/large"),
            size=300 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 17),
            duration_seconds=300,
            expected_filename="second.wav",
            source_block_id="transcription-1",
            event=arch.RecordingEvent(
                filename="second.wav",
                recorded_at=local_dt(12, 17),
                source_path="notion.db:transcription:transcription-1:end_delta=0.0s",
                byte_offset=-1,
                ids=["transcription-1"],
            ),
        )

        selected = arch.group_candidates_for_archive([first, second])

        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].raw_paths, [first.raw_path, second.raw_path])
        self.assertEqual(len(selected[0].parts), 2)
        self.assertEqual(
            selected[0].parts[1].silence_before_bytes,
            120 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
        )
        self.assertEqual(selected[0].duration_seconds, 1020)

    def test_group_candidates_for_archive_trims_overlapping_snapshots(self) -> None:
        first = arch.RawCandidate(
            raw_path=Path("/tmp/first"),
            size=600 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 10),
            duration_seconds=600,
            expected_filename="first.wav",
            source_block_id="transcription-1",
            event=arch.RecordingEvent(
                filename="first.wav",
                recorded_at=local_dt(12, 10),
                source_path="notion.db:transcription:transcription-1:start_delta=0.0s",
                byte_offset=-1,
                ids=["transcription-1"],
            ),
        )
        second = arch.RawCandidate(
            raw_path=Path("/tmp/second"),
            size=720 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 12),
            duration_seconds=720,
            expected_filename="second.wav",
            source_block_id="transcription-1",
            event=arch.RecordingEvent(
                filename="second.wav",
                recorded_at=local_dt(12, 12),
                source_path="notion.db:transcription:transcription-1:end_delta=0.0s",
                byte_offset=-1,
                ids=["transcription-1"],
            ),
        )

        selected = arch.group_candidates_for_archive([first, second])

        self.assertEqual(len(selected), 1)
        self.assertEqual(len(selected[0].parts), 2)
        self.assertEqual(
            selected[0].parts[1].offset_bytes,
            600 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
        )
        self.assertEqual(selected[0].duration_seconds, 720)

    def test_convert_archive_candidate_to_wav_inserts_silence_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_path = root / "first.raw"
            second_path = root / "second.raw"
            one_second = arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE
            first_path.write_bytes(b"\x01" * one_second)
            second_path.write_bytes(b"\x02" * one_second)
            first_mtime = local_dt(12, 0, 1).timestamp()
            second_mtime = local_dt(12, 0, 3).timestamp()
            os.utime(first_path, (first_mtime, first_mtime))
            os.utime(second_path, (second_mtime, second_mtime))
            first = arch.RawCandidate(
                raw_path=first_path,
                size=one_second,
                mtime=local_dt(12, 0, 1),
                duration_seconds=1,
                expected_filename="first.wav",
                source_block_id="transcription-1",
            )
            second = arch.RawCandidate(
                raw_path=second_path,
                size=one_second,
                mtime=local_dt(12, 0, 3),
                duration_seconds=1,
                expected_filename="second.wav",
                source_block_id="transcription-1",
            )
            archive_candidate = arch.archive_candidate_from_raws([first, second])
            self.assertIsNotNone(archive_candidate)
            assert archive_candidate is not None
            wav_path = root / "merged.wav"

            arch.convert_archive_candidate_to_wav(archive_candidate, wav_path)

            silence = b"\0" * one_second
            expected_raw = first_path.read_bytes() + silence + second_path.read_bytes()
            data = wav_path.read_bytes()
            self.assertEqual(data[:4], b"RIFF")
            self.assertEqual(data[44:], expected_raw)
            self.assertEqual(
                arch.archive_candidate_sha256(archive_candidate),
                hashlib.sha256(expected_raw).hexdigest(),
            )

    def test_transcription_match_accepts_exact_end_over_nearby_candidate(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=60 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(10, 26, 8),
            duration_seconds=1486.8,
            expected_filename="Audio Recording 2026-06-04 at 10.26.08 AM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(10, 1, 13),
                ended_at=local_dt(10, 26, 8),
                page_id="page-1",
            ),
            arch.TranscriptionContext(
                block_id="block-2",
                title=None,
                started_at=local_dt(10, 0),
                ended_at=local_dt(10, 26, 11),
                page_id="page-2",
            ),
        ]

        arch.match_transcription_contexts([candidate], contexts, Path("notion.db"))

        self.assertIsNotNone(candidate.event)
        self.assertEqual(candidate.page_id, "page-1")

    def test_transcription_start_match_rejects_short_candidate(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=16 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 0, 16),
            duration_seconds=16,
            expected_filename="Audio Recording 2026-06-03 at 12.00.16 PM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(12, 0),
                ended_at=None,
                page_id="page-1",
            ),
        ]

        arch.match_transcription_contexts([candidate], contexts, Path("notion.db"))

        self.assertIsNone(candidate.event)

    def test_transcription_end_match_accepts_short_candidate(self) -> None:
        candidate = arch.RawCandidate(
            raw_path=Path("/tmp/raw"),
            size=16 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
            mtime=local_dt(12, 0, 16),
            duration_seconds=16,
            expected_filename="Audio Recording 2026-06-03 at 12.00.16 PM.wav",
        )
        contexts = [
            arch.TranscriptionContext(
                block_id="block-1",
                title=None,
                started_at=local_dt(11, 59),
                ended_at=local_dt(12, 0, 16),
                page_id="page-1",
            ),
        ]

        arch.match_transcription_contexts([candidate], contexts, Path("notion.db"))

        self.assertIsNotNone(candidate.event)
        self.assertEqual(candidate.page_id, "page-1")

    def test_plausible_raw_pcm_rejects_out_of_range_float_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "raw"
            samples = 70 * arch.RAW_SAMPLE_RATE
            path.write_bytes(struct.pack("<f", 99.0) * samples)

            self.assertFalse(arch.is_plausible_raw_pcm(path, min_size=1))

    def test_plausible_raw_pcm_accepts_float_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "raw"
            samples = 70 * arch.RAW_SAMPLE_RATE
            path.write_bytes(struct.pack("<f", 0.05) * samples)

            self.assertTrue(arch.is_plausible_raw_pcm(path, min_size=1))

    def test_plausible_raw_pcm_rejects_short_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "raw"
            samples = 16 * arch.RAW_SAMPLE_RATE
            path.write_bytes(struct.pack("<f", 0.05) * samples)

            self.assertFalse(arch.is_plausible_raw_pcm(path, min_size=1))

    def test_find_archived_audio_block_by_marker(self) -> None:
        client = arch.NotionClient("test-token")
        raw_sha = "a" * 64
        marker = arch.archive_marker(raw_sha)

        def fake_children(_: str) -> list[dict[str, object]]:
            return [
                {
                    "id": "paragraph-id",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"plain_text": f"Archived audio\n{marker}"}]
                    },
                },
                {"id": "audio-id", "type": "audio", "audio": {}},
            ]

        client.list_block_children = fake_children  # type: ignore[method-assign]

        found = client.find_archived_audio_block("page-id", raw_sha, "recording.wav")

        self.assertEqual(found, {"marker_block_id": "paragraph-id", "uploaded_block_id": "audio-id"})

    def test_extract_notion_id_from_url(self) -> None:
        page_id = "374c120d8b74804c8df2ff78aefa2d49"
        url = f"https://www.notion.so/example-page-{page_id}?pvs=4"

        self.assertEqual(
            arch.extract_notion_id(url),
            "374c120d-8b74-804c-8df2-ff78aefa2d49",
        )

    def test_doctor_write_test_appends_and_archives_block(self) -> None:
        client = FakeNotionClient()

        ok, detail = arch.doctor_notion_write_test(
            client,
            "374c120d-8b74-804c-8df2-ff78aefa2d49",
        )

        self.assertTrue(ok, detail)
        self.assertEqual(client.calls[0][0], "GET")
        self.assertEqual(client.calls[1][0], "PATCH")
        self.assertTrue(client.calls[1][1].endswith("/children"))
        self.assertEqual(client.calls[2], ("DELETE", "/blocks/test-block-id", None))

    def test_scan_raw_candidates_skips_recently_modified_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notion_root = Path(tmp)
            raw_root = notion_root / "File System" / "000" / "t" / "06"
            second_raw_root = notion_root / "File System" / "001" / "t" / "31"
            raw_root.mkdir(parents=True)
            second_raw_root.mkdir(parents=True)
            size = 70 * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE
            recent = raw_root / "recent"
            stable = raw_root / "stable"
            second_stable = second_raw_root / "second-stable"
            recent.write_bytes(b"\0" * size)
            stable.write_bytes(b"\0" * size)
            second_stable.write_bytes(b"\0" * size)
            now = time.time()
            os.utime(recent, (now, now))
            os.utime(stable, (now - 900, now - 900))
            os.utime(second_stable, (now - 800, now - 800))

            candidates = arch.scan_raw_candidates(
                notion_root,
                min_size=1,
                since_days=1,
                min_stable_seconds=600,
            )

            self.assertEqual(
                [candidate.raw_path for candidate in candidates],
                [stable, second_stable],
            )

    def test_recording_store_roots_discovers_multiple_stores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notion_root = Path(tmp)
            first = notion_root / "File System" / "000" / "t"
            second = notion_root / "File System" / "001" / "t"
            first.mkdir(parents=True)
            second.mkdir(parents=True)

            self.assertEqual(arch.recording_store_roots(notion_root), [first, second])

    def test_plist_argument_value_extracts_option_value(self) -> None:
        arguments = [
            "/usr/bin/python3",
            "script.py",
            "--min-stable-seconds",
            "600",
            "watch",
            "--interval",
            "300",
        ]

        self.assertEqual(arch.plist_argument_value(arguments, "--interval"), "300")
        self.assertEqual(
            arch.plist_argument_value(arguments, "--min-stable-seconds"),
            "600",
        )
        self.assertIsNone(arch.plist_argument_value(arguments, "--missing"))

    def test_uploaded_manifest_summary_returns_latest_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive_dir = Path(tmp)
            manifest = arch.Manifest(archive_dir)
            base = {
                "raw_path": "/tmp/raw",
                "raw_size": 1,
                "raw_mtime": 1.0,
                "wav_path": "/tmp/a.wav",
                "metadata_path": "/tmp/a.json",
                "recorded_at": "2026-06-04T10:00:00+09:00",
                "duration_seconds": 60,
                "expected_filename": "a.wav",
                "page_id": "page-1",
                "page_title": "First",
                "page_path": "First",
                "page_url": None,
                "file_upload_id": "upload-1",
                "uploaded_block_id": "block-1",
            }
            manifest.upsert(
                {
                    **base,
                    "raw_sha256": "a" * 64,
                    "uploaded_at": "2026-06-04T10:01:00+09:00",
                }
            )
            manifest.upsert(
                {
                    **base,
                    "raw_sha256": "b" * 64,
                    "page_title": "Second",
                    "page_path": "Second",
                    "uploaded_at": "2026-06-04T10:02:00+09:00",
                }
            )

            summary = arch.uploaded_manifest_summary(archive_dir)

            self.assertEqual(summary["count"], 2)
            self.assertEqual(summary["last"]["page_title"], "Second")

    def test_delete_local_archive_files_counts_only_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / "meeting.wav"
            metadata = root / "meeting.metadata.json"
            wav.write_bytes(b"data")

            deleted = arch.delete_local_archive_files(wav, metadata, root)

            self.assertEqual(deleted, 1)
            self.assertFalse(wav.exists())

    def test_stderr_is_older_than_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stdout = root / "out.log"
            stderr = root / "err.log"
            stdout.write_text("done\n")
            stderr.write_text("old error\n")
            now = time.time()
            os.utime(stderr, (now - 10, now - 10))
            os.utime(stdout, (now, now))

            self.assertTrue(arch.stderr_is_older_than_stdout(stdout, stderr))

    def test_local_notion_db_opens_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "Notion DB With Spaces.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE block (
                  id TEXT,
                  properties TEXT,
                  created_time INTEGER,
                  last_edited_time INTEGER,
                  alive INTEGER,
                  version INTEGER,
                  meta_last_access_timestamp INTEGER,
                  type TEXT,
                  parent_table TEXT,
                  parent_id TEXT
                )
                """
            )
            conn.commit()
            conn.close()

            db = arch.LocalNotionDb(db_path)
            try:
                self.assertEqual(db.audio_recording_events(), [])
            finally:
                db.close()

    def test_transcription_contexts_can_filter_by_since_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notion.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE block (
                  id TEXT,
                  properties TEXT,
                  created_time INTEGER,
                  last_edited_time INTEGER,
                  alive INTEGER,
                  version INTEGER,
                  meta_last_access_timestamp INTEGER,
                  type TEXT,
                  parent_table TEXT,
                  parent_id TEXT
                )
                """
            )
            now_ms = int(time.time() * 1000)
            old_ms = now_ms - 10 * 24 * 60 * 60 * 1000
            rows = [
                ("old", old_ms, old_ms),
                ("new", now_ms, now_ms),
            ]
            for block_id, created, edited in rows:
                conn.execute(
                    """
                    INSERT INTO block
                    VALUES (?, ?, ?, ?, 1, 1, 1, 'transcription', 'space', 'root')
                    """,
                    (block_id, "{}", created, edited),
                )
            conn.commit()
            conn.close()

            db = arch.LocalNotionDb(db_path)
            try:
                contexts = db.transcription_contexts(since_days=1)
            finally:
                db.close()

            self.assertEqual([context.block_id for context in contexts], ["new"])

    def test_audio_recording_events_can_filter_by_since_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notion.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE block (
                  id TEXT,
                  properties TEXT,
                  created_time INTEGER,
                  last_edited_time INTEGER,
                  alive INTEGER,
                  version INTEGER,
                  meta_last_access_timestamp INTEGER,
                  type TEXT,
                  parent_table TEXT,
                  parent_id TEXT
                )
                """
            )
            now_ms = int(time.time() * 1000)
            old_ms = now_ms - 10 * 24 * 60 * 60 * 1000
            title = '{"title":[["Audio Recording 2026-06-03 at 12.00.00 PM.wav"]]}'
            for block_id, created, edited in [("old", old_ms, old_ms), ("new", now_ms, now_ms)]:
                conn.execute(
                    """
                    INSERT INTO block
                    VALUES (?, ?, ?, ?, 1, 1, 1, 'audio', 'space', 'root')
                    """,
                    (block_id, title, created, edited),
                )
            conn.commit()
            conn.close()

            db = arch.LocalNotionDb(db_path)
            try:
                events = db.audio_recording_events(since_days=1)
            finally:
                db.close()

            self.assertEqual([event.ids[0] for event in events], ["new"])

    def test_manifest_get_does_not_require_python_310_zip_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = arch.Manifest(Path(tmp))
            metadata = {
                "raw_path": "/tmp/raw",
                "raw_size": 4,
                "raw_mtime": 1.0,
                "raw_sha256": "b" * 64,
                "wav_path": "/tmp/meeting.wav",
                "metadata_path": "/tmp/meeting.metadata.json",
            }

            manifest.upsert(metadata)
            found = manifest.get("b" * 64)

            self.assertIsNotNone(found)
            self.assertEqual(found["raw_sha256"], "b" * 64)

    def test_corrupt_notion_db_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notion.db"
            db_path.write_bytes(b"not a sqlite database")

            self.assertEqual(arch.extract_db_audio_events(db_path), [])
            self.assertEqual(arch.extract_db_transcription_contexts(db_path), [])


def notion_ms(value: dt.datetime) -> int:
    return int(value.timestamp() * 1000)


def history_entry(state: str, at: dt.datetime) -> dict[str, object]:
    return {"state": state, "timestamp": notion_ms(at)}


def raw_candidate(path: str, mtime: dt.datetime, seconds: int) -> arch.RawCandidate:
    return arch.RawCandidate(
        raw_path=Path(path),
        size=seconds * arch.RAW_SAMPLE_RATE * arch.RAW_BYTES_PER_SAMPLE,
        mtime=mtime,
        duration_seconds=seconds,
        expected_filename=f"{path}.wav",
    )


def create_block_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE block (
          id TEXT,
          properties TEXT,
          format TEXT,
          created_time INTEGER,
          last_edited_time INTEGER,
          alive INTEGER,
          version INTEGER,
          meta_last_access_timestamp INTEGER,
          type TEXT,
          parent_table TEXT,
          parent_id TEXT
        )
        """
    )


class MeetingNotePageTests(unittest.TestCase):
    """Full-page meeting notes (`meeting_note_page`) alongside inline transcriptions."""

    def test_recording_segments_follow_pause_and_resume(self) -> None:
        history = [
            history_entry("initial", local_dt(11, 0, 54)),
            history_entry("transcribing", local_dt(11, 1, 7)),
            history_entry("paused", local_dt(11, 7, 22)),
            history_entry("idle", local_dt(11, 7, 33)),
            history_entry("transcribing", local_dt(11, 7, 38)),
            history_entry("paused", local_dt(12, 14, 59)),
            history_entry("idle", local_dt(12, 15, 28)),
        ]

        segments, last_change, still_recording = arch.meeting_note_recording_segments(
            arch.json.dumps({"transcription_state_history": history})
        )

        self.assertEqual(
            segments,
            [
                (notion_ms(local_dt(11, 1, 7)), notion_ms(local_dt(11, 7, 22))),
                (notion_ms(local_dt(11, 7, 38)), notion_ms(local_dt(12, 14, 59))),
            ],
        )
        self.assertEqual(last_change, notion_ms(local_dt(12, 15, 28)))
        self.assertFalse(still_recording)

    def test_recording_segments_report_ongoing_recording(self) -> None:
        history = [
            history_entry("transcribing", local_dt(11, 1)),
            history_entry("paused", local_dt(11, 7)),
            history_entry("transcribing", local_dt(11, 8)),
        ]

        segments, _, still_recording = arch.meeting_note_recording_segments(
            arch.json.dumps({"transcription_state_history": history})
        )

        self.assertEqual(len(segments), 1)
        self.assertTrue(still_recording)

    def test_recording_segments_ignore_missing_history(self) -> None:
        self.assertEqual(arch.meeting_note_recording_segments(None), ([], None, False))
        self.assertEqual(arch.meeting_note_recording_segments("{}"), ([], None, False))

    def test_local_db_reads_both_meeting_note_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notion.db"
            conn = sqlite3.connect(db_path)
            create_block_table(conn)
            title = arch.json.dumps({"title": [["Weekly sync"]]})
            inline_title = arch.json.dumps({"title": [["Regular page"]]})
            history = arch.json.dumps(
                {
                    "transcription_state_history": [
                        history_entry("transcribing", local_dt(11, 1)),
                        history_entry("paused", local_dt(11, 30)),
                        history_entry("idle", local_dt(11, 31)),
                    ]
                }
            )
            recording = arch.json.dumps(
                {
                    "transcription_state_history": [
                        history_entry("transcribing", local_dt(13, 0)),
                    ]
                }
            )
            rows = [
                # Inline transcription block inside a regular page.
                ("page-1", inline_title, "{}", local_dt(9, 0), local_dt(9, 0), "page", "space", "root"),
                ("tx-1", "{}", "{}", local_dt(9, 0), local_dt(9, 30), "transcription", "block", "page-1"),
                # Finished full-page meeting note.
                ("mn-1", title, history, local_dt(11, 0), local_dt(11, 31), "meeting_note_page", "collection", "c"),
                # Full-page meeting note that is still recording.
                ("mn-2", title, recording, local_dt(13, 0), local_dt(13, 5), "meeting_note_page", "collection", "c"),
            ]
            for block_id, props, fmt, created, edited, block_type, parent_table, parent_id in rows:
                conn.execute(
                    "INSERT INTO block VALUES (?, ?, ?, ?, ?, 1, 1, 1, ?, ?, ?)",
                    (
                        block_id,
                        props,
                        fmt,
                        notion_ms(created),
                        notion_ms(edited),
                        block_type,
                        parent_table,
                        parent_id,
                    ),
                )
            conn.commit()
            conn.close()

            db = arch.LocalNotionDb(db_path)
            try:
                contexts = db.transcription_contexts()
            finally:
                db.close()

        self.assertEqual([context.block_id for context in contexts], ["tx-1", "mn-1"])
        inline, full_page = contexts
        self.assertEqual(inline.page_id, "page-1")
        self.assertIsNone(inline.ready_at)
        self.assertEqual(full_page.page_id, "mn-1")
        self.assertEqual(full_page.page_title, "Weekly sync")
        self.assertEqual(full_page.started_at, local_dt(11, 1))
        self.assertEqual(full_page.ended_at, local_dt(11, 30))
        self.assertEqual(full_page.ready_at, local_dt(11, 31))

    def test_meeting_note_contexts_skip_db_without_format_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "notion.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE block (id TEXT, type TEXT)")
            conn.commit()
            conn.close()

            db = arch.LocalNotionDb(db_path)
            try:
                self.assertEqual(db.meeting_note_page_contexts(), [])
            finally:
                db.close()

    def test_split_meeting_note_chunks_match_and_merge_into_one_page(self) -> None:
        segments = [
            (local_dt(11, 1, 7), local_dt(11, 7, 22)),
            (local_dt(11, 7, 38), local_dt(12, 14, 59)),
        ]
        contexts = [
            arch.TranscriptionContext(
                block_id="mn-1",
                title="Bank meeting",
                started_at=start,
                ended_at=end,
                page_id="mn-1",
                ready_at=local_dt(12, 15, 28),
            )
            for start, end in segments
        ]
        first = raw_candidate("first", local_dt(11, 7, 22), 375)
        second = raw_candidate("second", local_dt(12, 14, 59), 4044)

        arch.match_transcription_contexts(
            [first, second],
            contexts,
            Path("notion.db"),
            now=local_dt(12, 30),
        )
        selected = arch.group_candidates_for_archive([first, second])

        self.assertEqual(first.page_id, "mn-1")
        self.assertEqual(second.page_id, "mn-1")
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].raw_paths, [first.raw_path, second.raw_path])

    def test_meeting_note_waits_until_page_is_idle(self) -> None:
        context = arch.TranscriptionContext(
            block_id="mn-1",
            title=None,
            started_at=local_dt(11, 0),
            ended_at=local_dt(11, 30),
            page_id="mn-1",
            ready_at=local_dt(12, 5),
        )
        candidate = raw_candidate("first", local_dt(11, 30), 1800)

        arch.match_transcription_contexts(
            [candidate],
            [context],
            Path("notion.db"),
            now=local_dt(12, 10),
            min_ready_seconds=600,
        )

        self.assertIsNone(candidate.event)


class AttachAudioTests(unittest.TestCase):
    def test_regular_page_gets_audio_block(self) -> None:
        client = FakeNotionClient()

        block_id, method = client.attach_audio("page-id", "upload-id", "a.wav", "a" * 64)

        self.assertEqual((block_id, method), ("test-block-id", "block"))
        self.assertEqual([call[0] for call in client.calls], ["PATCH"])

    def test_full_page_meeting_note_falls_back_to_comment(self) -> None:
        client = FakeNotionClient()
        original = client.request_json

        def refuse_children(method, path_or_url, body=None, *, expected=(200,)):
            if method == "PATCH":
                client.calls.append((method, path_or_url, body))
                raise arch.NotionApiError(
                    "PATCH /children returned 400: Children cannot be appended to "
                    "full-page meeting notes or their managed content."
                )
            return original(method, path_or_url, body, expected=expected)

        client.request_json = refuse_children  # type: ignore[method-assign]

        block_id, method = client.attach_audio("page-id", "upload-id", "a.wav", "a" * 64)

        self.assertEqual((block_id, method), ("test-block-id", "comment"))
        comment_call = client.calls[-1]
        self.assertEqual(comment_call[:2], ("POST", "/comments"))
        body = comment_call[2]
        self.assertEqual(body["parent"], {"page_id": "page-id"})
        self.assertEqual(body["attachments"], [{"file_upload_id": "upload-id"}])
        self.assertIn(arch.archive_marker("a" * 64), body["rich_text"][0]["text"]["content"])

    def test_other_append_errors_are_not_swallowed(self) -> None:
        client = FakeNotionClient()

        def fail(method, path_or_url, body=None, *, expected=(200,)):
            raise arch.NotionApiError("PATCH returned 404: object_not_found")

        client.request_json = fail  # type: ignore[method-assign]

        with self.assertRaises(arch.NotionApiError):
            client.attach_audio("page-id", "upload-id", "a.wav", "a" * 64)

    def test_find_archived_audio_checks_comments(self) -> None:
        client = arch.NotionClient("test-token")
        raw_sha = "c" * 64
        client.list_block_children = lambda _: []  # type: ignore[method-assign]
        client.list_comments = lambda _: [  # type: ignore[method-assign]
            {"id": "other", "rich_text": [{"plain_text": "unrelated"}]},
            {
                "id": "comment-id",
                "rich_text": [{"plain_text": f"Archived audio: a.wav\n{arch.archive_marker(raw_sha)}"}],
            },
        ]

        found = client.find_archived_audio("page-id", raw_sha, "a.wav")

        self.assertEqual(found, {"marker_block_id": None, "uploaded_block_id": "comment-id"})


if __name__ == "__main__":
    unittest.main()
