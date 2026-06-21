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


if __name__ == "__main__":
    unittest.main()
