import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


from state import FileTracker, MessageTracker, StateFileError, TrackerManager


class StateStoreTests(unittest.TestCase):
    def test_message_tracker_uses_new_scan_state_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "scan_state.json"
            tracker = MessageTracker(str(tracker_path), "channel-1")

            tracker.register_message(1)
            tracker.register_message(2)
            tracker.mark_message_outcome(1, "completed")
            tracker.mark_message_outcome(2, "skipped")

            payload = json.loads(tracker_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["channel_id"], "channel-1")
            self.assertEqual(payload["last_safe_message_id"], 2)
            self.assertEqual(payload["total_messages_processed"], 2)

    def test_file_tracker_uses_new_download_state_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            downloads_dir = Path(temp_dir) / "downloads"
            downloads_dir.mkdir()
            file_path = downloads_dir / "demo.mp3"
            file_path.write_bytes(b"demo-audio")

            tracker_path = Path(temp_dir) / "download_state.json"
            tracker = FileTracker(str(tracker_path), "channel-1")
            tracker.add_blacklisted_file(42, "synthetic")

            import asyncio

            async def _track():
                await tracker.track_downloaded_file(
                    {
                        "message_id": 1,
                        "channel_id": "channel-1",
                        "filename": "demo.mp3",
                        "file_size": len(file_path.read_bytes()),
                        "type": "audio",
                        "mime_type": "audio/mpeg",
                        "publish_date": None,
                    },
                    str(file_path),
                )

            asyncio.run(_track())

            payload = json.loads(tracker_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["channel_id"], "channel-1")
            self.assertEqual(payload["total_files"], 1)
            self.assertEqual(payload["blacklisted_message_ids"], [42])

    def test_tracker_manager_uses_new_state_filenames(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = TrackerManager(temp_dir)
            message_tracker, file_tracker = manager.get_or_create_trackers(
                "Synthetic Channel", "-100test"
            )

            self.assertTrue(
                str(message_tracker.tracker_file).endswith("scan_state.json")
            )
            self.assertTrue(
                str(file_tracker.tracker_file).endswith("download_state.json")
            )

    def assert_damaged_file_is_refused(self, tracker_cls, filename, contents):
        for content in contents:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as temp_dir:
                tracker_path = Path(temp_dir) / filename
                tracker_path.write_bytes(content)

                with self.assertRaises(StateFileError) as raised:
                    tracker_cls(str(tracker_path), "channel-1")

                self.assertIn(str(tracker_path), str(raised.exception))
                self.assertEqual(tracker_path.read_bytes(), content)

    def test_corrupt_scan_state_is_refused_and_left_unchanged(self):
        self.assert_damaged_file_is_refused(
            MessageTracker,
            "scan_state.json",
            [b"", b"{broken json", b"\xff\x00", b"[]", b'{"unknown_field": 1}'],
        )

    def test_corrupt_download_state_is_refused_and_left_unchanged(self):
        self.assert_damaged_file_is_refused(
            FileTracker,
            "download_state.json",
            [b"", b"{broken json", b"\xff\x00", b"[]", b'{"downloaded_files": null}'],
        )

    def test_damaged_channel_does_not_hide_the_others(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = TrackerManager(temp_dir)
            for channel_id in ("-100bad", "-100good"):
                message_tracker, _ = manager.get_or_create_trackers("Demo", channel_id)
                message_tracker.mark_message_processed(5)
            damaged_path = Path(temp_dir) / "Demo_-100bad" / "download_state.json"
            damaged_path.write_text("{broken json", encoding="utf-8")

            manager = TrackerManager(temp_dir)
            with self.assertLogs("telegram_music_downloader", "ERROR") as logs:
                discovered = manager.load_existing_trackers()

            self.assertEqual([entry["channel_id"] for entry in discovered], ["-100good"])
            self.assertIn(str(damaged_path), logs.output[0])
            with self.assertRaises(StateFileError):
                manager.get_or_create_trackers("Demo", "-100bad")

    def test_save_retries_while_the_state_file_is_locked(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "scan_state.json"
            tracker = MessageTracker(str(tracker_path), "channel-1")
            tracker.mark_message_processed(1)
            saved = tracker_path.read_bytes()
            replace = Path.replace
            locked = PermissionError(13, "Access is denied")

            with (
                patch("state.time.sleep"),
                patch.object(Path, "replace", side_effect=locked) as failing_replace,
            ):
                with self.assertRaises(PermissionError):
                    tracker.mark_message_processed(2)
            self.assertEqual(failing_replace.call_count, 5)
            self.assertEqual(tracker_path.read_bytes(), saved)

            failures = [locked, locked]

            def replace_after_failures(source, target):
                if failures:
                    raise failures.pop()
                return replace(source, target)

            with (
                patch("state.time.sleep"),
                patch.object(Path, "replace", replace_after_failures),
            ):
                tracker.mark_message_processed(3)
            restarted_tracker = MessageTracker(str(tracker_path), "channel-1")
            self.assertEqual(restarted_tracker.get_last_processed_id(), 3)

    def test_load_retries_while_the_state_file_is_locked(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "scan_state.json"
            MessageTracker(str(tracker_path), "channel-1").mark_message_processed(7)
            content = tracker_path.read_text(encoding="utf-8")
            locked = PermissionError(13, "Permission denied")

            with (
                patch("state.time.sleep"),
                patch.object(Path, "read_text", side_effect=[locked, content]),
            ):
                tracker = MessageTracker(str(tracker_path), "channel-1")

            self.assertEqual(tracker.get_last_processed_id(), 7)

    def test_unreadable_state_file_is_not_called_damaged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "scan_state.json"
            denied = PermissionError(13, "Permission denied", str(tracker_path))

            with (
                patch("state.time.sleep"),
                patch.object(Path, "read_text", side_effect=denied),
                self.assertRaises(StateFileError) as raised,
            ):
                MessageTracker(str(tracker_path), "channel-1")

            self.assertIn(tracker_path.name, str(raised.exception))
            self.assertNotIn("remov", str(raised.exception))


class ChannelFolderTests(unittest.TestCase):
    def seed_channel(self, base_dir, title, channel_id, message_id):
        manager = TrackerManager(base_dir)
        message_tracker, file_tracker = manager.get_or_create_trackers(title, channel_id)
        message_tracker.mark_message_processed(message_id)
        file_tracker.add_blacklisted_file(message_id)
        return manager.get_channel_download_dir(title, channel_id).parent

    def test_renamed_channel_keeps_its_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            old_dir = self.seed_channel(temp_dir, "Old Title", "-100test", 5)

            manager = TrackerManager(temp_dir)
            message_tracker, file_tracker = manager.get_or_create_trackers(
                "New Title", "-100test"
            )

            self.assertEqual(message_tracker.get_last_processed_id(), 5)
            self.assertEqual(file_tracker.blacklisted_files, {5})
            self.assertEqual(
                manager.get_channel_download_dir("New Title", "-100test"),
                old_dir / "downloads",
            )
            self.assertEqual(list(Path(temp_dir).iterdir()), [old_dir])

            other_dir = self.seed_channel(temp_dir, "Old Title", "-100other", 1)
            self.assertNotEqual(other_dir, old_dir)

    def test_newest_of_several_folders_wins_even_after_statistics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for title, message_id, modified_at in (
                ("A", 1, 1000),
                ("B", 2, 3000),
                ("C", 3, 2000),
            ):
                channel_dir = Path(temp_dir) / f"{title}_-100test"
                channel_dir.mkdir()
                state_path = channel_dir / "scan_state.json"
                state_path.write_text(
                    json.dumps(
                        {"channel_id": "-100test", "last_safe_message_id": message_id}
                    ),
                    encoding="utf-8",
                )
                os.utime(state_path, (modified_at, modified_at))

            # The CLI shows statistics with the same manager before a session.
            for title, expected_id, expected_folder in (
                ("New Title", 2, "B_-100test"),
                ("A", 1, "A_-100test"),
            ):
                with self.subTest(title=title):
                    manager = TrackerManager(temp_dir)
                    self.assertEqual(len(manager.load_existing_trackers()), 3)
                    message_tracker, _ = manager.get_or_create_trackers(title, "-100test")
                    download_dir = manager.get_channel_download_dir(title, "-100test")

                    self.assertEqual(message_tracker.get_last_processed_id(), expected_id)
                    self.assertEqual(download_dir.parent.name, expected_folder)


class MessageTrackerTests(unittest.TestCase):
    def test_checkpoint_advances_only_on_safe_contiguous_prefix(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "message_tracker.json"
            tracker = MessageTracker(str(tracker_path), "channel-1")

            tracker.register_message(10)
            tracker.register_message(11)
            tracker.register_message(12)

            tracker.mark_message_outcome(10, "completed")
            tracker.mark_message_outcome(12, "completed")

            self.assertEqual(tracker.get_last_processed_id(), 10)
            self.assertEqual(tracker.total_messages_processed, 1)

            tracker.mark_message_outcome(11, "completed")

            self.assertEqual(tracker.get_last_processed_id(), 12)
            self.assertEqual(tracker.total_messages_processed, 3)

            data = json.loads(tracker_path.read_text(encoding="utf-8"))
            self.assertEqual(
                sorted(data.keys()),
                [
                    "channel_id",
                    "last_safe_message_id",
                    "last_updated",
                    "schema_version",
                    "total_messages_processed",
                ],
            )

    def test_failed_message_advances_checkpoint_after_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "message_tracker.json"
            tracker = MessageTracker(str(tracker_path), "channel-1")

            tracker.register_message(20)
            tracker.register_message(21)
            tracker.register_message(22)
            tracker.mark_message_outcome(20, "completed")
            tracker.mark_message_outcome(21, "failed")
            tracker.mark_message_outcome(22, "skipped")

            self.assertEqual(tracker.get_last_processed_id(), 22)

            restarted_tracker = MessageTracker(str(tracker_path), "channel-1")
            self.assertEqual(restarted_tracker.get_last_processed_id(), 22)
            self.assertEqual(restarted_tracker.total_messages_processed, 3)

    def test_critical_message_stays_replayable_after_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_path = Path(temp_dir) / "message_tracker.json"
            tracker = MessageTracker(str(tracker_path), "channel-1")

            tracker.register_message(20)
            tracker.register_message(21)
            tracker.register_message(22)
            tracker.mark_message_outcome(20, "completed")
            tracker.mark_message_outcome(21, "critical")
            tracker.mark_message_outcome(22, "skipped")

            self.assertEqual(tracker.get_last_processed_id(), 20)

            restarted_tracker = MessageTracker(str(tracker_path), "channel-1")
            self.assertEqual(restarted_tracker.get_last_processed_id(), 20)

            restarted_tracker.register_message(21)
            restarted_tracker.register_message(22)
            restarted_tracker.mark_message_outcome(21, "completed")
            restarted_tracker.mark_message_outcome(22, "skipped")

            self.assertEqual(restarted_tracker.get_last_processed_id(), 22)
            self.assertEqual(restarted_tracker.total_messages_processed, 3)


if __name__ == "__main__":
    unittest.main()
