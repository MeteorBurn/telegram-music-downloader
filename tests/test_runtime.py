import asyncio
import copy
import errno
import logging
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from telethon.errors import FloodError, FloodWaitError
from telethon.tl.types import DocumentAttributeFilename


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


from app import SessionRunner
from channels import ChannelProcessor, MediaFilter
from download import TelegramDownloader
from models import DownloadOutcome, DownloadRequest
from runtime import DownloadCoordinator, RateLimiter
from state import FileTracker, MessageTracker, TrackerManager
from telegram import (
    DownloadConnections,
    MessageParser,
    ScanError,
    TelegramDocumentLocator,
)


class FakeParser:
    def __init__(self, messages):
        self.messages = messages

    async def parse_messages(
        self, _entity, last_processed_id=None, config_channel_id=None
    ):
        for message in self.messages:
            if (
                last_processed_id is not None
                and message["message_id"] <= last_processed_id
            ):
                continue

            parsed_message = copy.deepcopy(message)
            if config_channel_id is not None:
                parsed_message.setdefault("channel_id", config_channel_id)
            yield parsed_message


class FakeMediaFilter:
    def __init__(self, accepted_message_ids=None):
        self.accepted_message_ids = set(accepted_message_ids or [])

    def should_process_media(self, media_info, resuming=False):
        if isinstance(media_info, dict):
            message_id = media_info["message_id"]
        else:
            message_id = media_info.message_id
        return message_id in self.accepted_message_ids


class FakeDownloadCoordinator:
    def __init__(self, rejected_message_ids=None):
        self.rejected_message_ids = set(rejected_message_ids or [])
        self.queued_tasks = []

    async def add_download_task(self, media_info, file_info_str=""):
        request = DownloadRequest.from_payload(media_info)
        if request.message_id in self.rejected_message_ids:
            return False

        self.queued_tasks.append((request, file_info_str))
        return True


class FakeDownloader:
    def __init__(self, outcomes=None, delay: float = 0.0):
        self.outcomes = outcomes or {}
        self.delay = delay
        self.attempts = {}

    async def download_media_file(self, media_info, _file_info_str=""):
        request = DownloadRequest.from_payload(media_info)
        message_id = request.message_id
        self.attempts[message_id] = self.attempts.get(message_id, 0) + 1

        if self.delay > 0:
            await asyncio.sleep(self.delay)

        status = self.outcomes.get(message_id, "success")
        if callable(status):
            status = status(self.attempts[message_id])

        if status == "success":
            return DownloadOutcome(
                status="success", file_path=f"file_{message_id}.bin"
            ).to_dict()

        if status == "skipped":
            return DownloadOutcome(
                status="skipped", reason="already exists", file_path=None
            ).to_dict()

        return DownloadOutcome(
            status="failed", reason="synthetic failure", file_path=None
        ).to_dict()


class FakeConfig:
    def __init__(self, workers: int = 1):
        self.workers = workers

    def get_concurrent_downloads(self) -> int:
        return self.workers

    def get_max_queue_size(self) -> int:
        return 50

    def get_requests_per_second(self) -> float:
        return 1000.0

    def get_burst_size(self) -> int:
        return 1000


class FakeDownloadConfig:
    def __init__(
        self,
        download_dir: str,
        normalize_track_names: bool = True,
        duration_filter=None,
    ):
        self.download_dir = download_dir
        self.normalize_track_names = normalize_track_names
        self.duration_filter = duration_filter or {"min_sec": None, "max_sec": None}

    def get_download_dir(self) -> str:
        return self.download_dir

    def get_naming_template(self) -> str:
        return "{original_name}__{message_id}"

    def get_date_format(self) -> str:
        return "%Y%m%d_%H%M%S"

    def get_normalize_track_names(self) -> bool:
        return self.normalize_track_names

    def get_duration_filter(self):
        return self.duration_filter

    def get_allowed_formats(self):
        return [".mp3"]

    def get_file_types(self):
        return ["audio", "document"]

    def get_size_filter(self):
        return {"min_mb": None, "max_mb": None}

    def get_date_filter(self):
        return {"from": None, "to": None}


DOWNLOAD_PAYLOAD = b"downloaded-audio"


class FakeDownloadClient:
    def __init__(self, payload: bytes = DOWNLOAD_PAYLOAD):
        self.download_calls = 0
        self.payload = payload

    async def download_media(self, _document, file: str):
        self.download_calls += 1
        Path(file).write_bytes(self.payload)
        return file


def build_media_info(message_id: int) -> dict:
    return {
        "message_id": message_id,
        "channel_id": "test-channel",
        "filename": f"track_{message_id}.mp3",
        "file_size": len(DOWNLOAD_PAYLOAD),
        "type": "audio",
        "mime_type": "audio/mpeg",
    }


class ChannelProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_duration_metadata_filters_before_queueing(self):
        cases = [
            (180, 900, [125, 960, 180, 900], [3, 4], 2),
            (180, 900, [179.9, 900.1, 180.5, 899.9], [3, 4], 2),
            (180, None, [125, 180, 960], [2, 3], 1),
            (None, 900, [960, 125, 900], [2, 3], 1),
            (None, None, [125, 960], [1, 2], None),
        ]
        for min_sec, max_sec, durations, expected_ids, checkpoint in cases:
            with self.subTest(min_sec=min_sec, max_sec=max_sec):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = FakeDownloadConfig(
                        temp_dir,
                        duration_filter={"min_sec": min_sec, "max_sec": max_sec},
                    )
                    messages = [
                        {
                            **build_media_info(message_id),
                            "has_media": True,
                            "audio_meta": {"duration": duration},
                            "document_id": message_id + 100,
                            "access_hash": message_id + 1000,
                            "file_reference": b"ref",
                        }
                        for message_id, duration in enumerate(durations, start=1)
                    ]
                    tracker_manager = TrackerManager(temp_dir)
                    coordinator = FakeDownloadCoordinator()
                    processor = ChannelProcessor(
                        FakeParser(messages),
                        MediaFilter(config),
                        tracker_manager,
                        coordinator,
                        logging.getLogger("channel_processor_test"),
                    )

                    result = await processor.process_channel(
                        "-100test",
                        SimpleNamespace(title="Synthetic Channel"),
                        max_files=2,
                    )

                    self.assertEqual(result["messages_processed"], len(messages))
                    self.assertEqual(result["files_found"], 2)
                    self.assertEqual(result["files_queued"], 2)
                    self.assertEqual(
                        [request.message_id for request, _ in coordinator.queued_tasks],
                        expected_ids,
                    )
                    tracker = tracker_manager.message_trackers["-100test"]
                    self.assertEqual(tracker.get_last_processed_id(), checkpoint)
                    for request, _ in coordinator.queued_tasks:
                        self.assertEqual(
                            request.audio_meta["duration"],
                            durations[request.message_id - 1],
                        )
                        request.outcome_callback(
                            "completed", None, {"status": "success"}
                        )
                    self.assertEqual(tracker.get_last_processed_id(), len(messages))

    async def test_start_date_only_limits_the_first_scan(self):
        messages = [
            {
                **build_media_info(message_id),
                "has_media": True,
                "publish_date": datetime(2026, 9, 16, tzinfo=timezone.utc),
                "document_id": message_id + 100,
                "access_hash": message_id + 1000,
                "file_reference": b"ref",
            }
            for message_id in (1, 2)
        ]
        for checkpoint, expected_ids in ((None, []), (1, [2])):
            with self.subTest(checkpoint=checkpoint):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = FakeDownloadConfig(temp_dir)
                    config.get_date_filter = lambda: {
                        "from": datetime(2026, 9, 17),
                        "to": None,
                    }
                    tracker_manager = TrackerManager(temp_dir)
                    if checkpoint is not None:
                        tracker, _ = tracker_manager.get_or_create_trackers(
                            "Synthetic Channel", "-100test"
                        )
                        tracker.mark_message_processed(checkpoint)
                    coordinator = FakeDownloadCoordinator()
                    processor = ChannelProcessor(
                        FakeParser(messages),
                        MediaFilter(config),
                        tracker_manager,
                        coordinator,
                        logging.getLogger("channel_processor_test"),
                    )

                    await processor.process_channel(
                        "-100test", SimpleNamespace(title="Synthetic Channel")
                    )

                    self.assertEqual(
                        [request.message_id for request, _ in coordinator.queued_tasks],
                        expected_ids,
                    )

    async def test_process_channel_handles_skips_and_deferred_completion(self):
        messages = [
            {"message_id": 1, "has_media": False},
            {
                "message_id": 2,
                "has_media": True,
                "filename": "invalid.wav",
                "file_size": 1,
            },
            {
                "message_id": 3,
                "has_media": True,
                "filename": "filtered.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 103,
                "access_hash": 1003,
                "file_reference": b"ref-3",
            },
            {
                "message_id": 4,
                "has_media": True,
                "filename": "queued.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "audio_meta": {"duration": 125},
                "mime_type": "audio/vnd.wave",
                "document_id": 104,
                "access_hash": 1004,
                "file_reference": b"ref-4",
            },
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_manager = TrackerManager(temp_dir)
            processor = ChannelProcessor(
                parser=FakeParser(messages),
                media_filter=FakeMediaFilter(accepted_message_ids={4}),
                tracker_manager=tracker_manager,
                download_coordinator=FakeDownloadCoordinator(),
                logger=logging.getLogger("channel_processor_test"),
            )

            result = await processor.process_channel(
                "-100test", SimpleNamespace(title="Synthetic Channel")
            )

            self.assertEqual(result["messages_processed"], 4)
            self.assertEqual(result["files_found"], 1)
            self.assertEqual(result["files_queued"], 1)
            self.assertEqual(result["last_processed_id"], 4)

            message_tracker = tracker_manager.message_trackers["-100test"]
            self.assertEqual(message_tracker.get_last_processed_id(), 3)

            queued_request, file_info_str = processor.download_coordinator.queued_tasks[
                0
            ]
            self.assertEqual(file_info_str, "[02:05] [10.0 MB]")
            self.assertEqual(queued_request.filename, "queued.wav")
            self.assertEqual(queued_request.media_type, "audio")
            queued_request.outcome_callback("completed", None, {"status": "success"})

            self.assertEqual(message_tracker.get_last_processed_id(), 4)

    async def test_critical_queue_result_stops_channel_processing(self):
        messages = [
            {
                "message_id": 10,
                "has_media": True,
                "filename": "first.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 201,
                "access_hash": 2001,
                "file_reference": b"ref-10",
            },
            {
                "message_id": 11,
                "has_media": True,
                "filename": "second.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 202,
                "access_hash": 2002,
                "file_reference": b"ref-11",
            },
            {"message_id": 12, "has_media": False},
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_manager = TrackerManager(temp_dir)
            coordinator = FakeDownloadCoordinator(rejected_message_ids={11})
            processor = ChannelProcessor(
                parser=FakeParser(messages),
                media_filter=FakeMediaFilter(accepted_message_ids={10, 11}),
                tracker_manager=tracker_manager,
                download_coordinator=coordinator,
                logger=logging.getLogger("channel_processor_test"),
            )

            with self.assertRaises(RuntimeError):
                await processor.process_channel(
                    "-100test", SimpleNamespace(title="Synthetic Channel")
                )

            message_tracker = tracker_manager.message_trackers["-100test"]
            coordinator.queued_tasks[0][0].outcome_callback(
                "completed", None, {"status": "success"}
            )
            self.assertEqual(message_tracker.get_last_processed_id(), 10)

    async def test_max_files_limit_stops_channel_scan_after_limit(self):
        messages = [
            {
                "message_id": 21,
                "has_media": True,
                "filename": "first.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 301,
                "access_hash": 3001,
                "file_reference": b"ref-21",
            },
            {
                "message_id": 22,
                "has_media": True,
                "filename": "second.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 302,
                "access_hash": 3002,
                "file_reference": b"ref-22",
            },
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_manager = TrackerManager(temp_dir)
            coordinator = FakeDownloadCoordinator()
            processor = ChannelProcessor(
                parser=FakeParser(messages),
                media_filter=FakeMediaFilter(accepted_message_ids={21, 22}),
                tracker_manager=tracker_manager,
                download_coordinator=coordinator,
                logger=logging.getLogger("channel_processor_test"),
            )

            result = await processor.process_channel(
                "-100test", SimpleNamespace(title="Synthetic Channel"), max_files=1
            )

            self.assertEqual(result["messages_processed"], 1)
            self.assertEqual(result["files_found"], 1)
            self.assertEqual(result["files_queued"], 1)
            self.assertEqual(len(coordinator.queued_tasks), 1)

    async def test_missing_locator_fields_skip_download_queueing(self):
        messages = [
            {
                "message_id": 31,
                "has_media": True,
                "filename": "missing-locator.wav",
                "file_size": 10 * 1024 * 1024,
                "type": "audio",
            }
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            tracker_manager = TrackerManager(temp_dir)
            coordinator = FakeDownloadCoordinator()
            processor = ChannelProcessor(
                parser=FakeParser(messages),
                media_filter=FakeMediaFilter(accepted_message_ids={31}),
                tracker_manager=tracker_manager,
                download_coordinator=coordinator,
                logger=logging.getLogger("channel_processor_test"),
            )

            result = await processor.process_channel(
                "-100test", SimpleNamespace(title="Synthetic Channel")
            )

            self.assertEqual(result["files_found"], 0)
            self.assertEqual(result["files_queued"], 0)
            self.assertEqual(len(coordinator.queued_tasks), 0)


class DownloadRequestTests(unittest.TestCase):
    def test_round_trip_preserves_extra_fields_and_normalized_values(self):
        media_info = {
            "message_id": 99,
            "channel_id": "chan-1",
            "filename": "roundtrip.wav",
            "file_size": 4096,
            "type": "audio",
            "mime_type": "audio/vnd.wave",
            "custom_field": "kept",
        }

        request = DownloadRequest.from_media_info(media_info)

        self.assertEqual(request.message_id, 99)
        self.assertEqual(request.channel_id, "chan-1")
        self.assertEqual(request.media_type, "audio")
        self.assertEqual(request.extra_fields["custom_field"], "kept")

        rebuilt_media_info = request.to_media_info()
        self.assertEqual(rebuilt_media_info["custom_field"], "kept")
        self.assertEqual(rebuilt_media_info["type"], "audio")


class DownloaderNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_normalized_file_is_registered_at_actual_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = FakeDownloadConfig(temp_dir)
            client = FakeDownloadClient()
            tracker = FileTracker(str(Path(temp_dir) / "download_state.json"), "test-channel")
            downloader = TelegramDownloader(client, config, tracker)
            downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
            )
            request = {
                **build_media_info(130),
                "filename": "[LABEL] Artist_-_Track_-_Alice_Remix WEB 320kbps 8A.FLAC",
            }

            result = await downloader.download_media_file(request)

            expected = Path(temp_dir) / "Artist - Track (Alice Remix) [LABEL].FLAC"
            self.assertEqual(result["status"], "success")
            self.assertEqual(Path(result["file_path"]), expected)
            self.assertEqual(expected.read_bytes(), b"downloaded-audio")
            self.assertEqual(client.download_calls, 1)
            self.assertEqual(tracker.get_downloaded_file_by_message(130)["file_path"], str(expected))
            self.assertFalse((Path(temp_dir) / (Path(request["filename"]).stem + "__130.FLAC")).exists())

    async def test_distinct_musical_versions_are_all_downloaded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = FakeDownloadClient()
            downloader = TelegramDownloader(client, FakeDownloadConfig(temp_dir))
            downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
            )
            names = ("Artist - Track", "Artist - Track (Instrumental)",
                     "Artist - Track (Alice Remix)", "Artist - Track (Bob Remix)")
            for message_id, name in enumerate(names, 150):
                with self.subTest(name=name):
                    result = await downloader.download_media_file(
                        {**build_media_info(message_id), "filename": name + ".wav"}
                    )
                    self.assertEqual(result["status"], "success")
                    self.assertEqual(Path(result["file_path"]).name, name + ".wav")
            self.assertEqual(client.download_calls, 4)
            self.assertEqual({p.name for p in Path(temp_dir).iterdir()}, {n + ".wav" for n in names})

    async def test_unsafe_normalized_name_keeps_downloaded_file(self):
        filenames = ("().wav", "CON [24bit].wav", "A" * 242 + "(PartTwo).wav")
        for filename in filenames:
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as temp_dir:
                downloader = TelegramDownloader(
                    FakeDownloadClient(), FakeDownloadConfig(temp_dir)
                )
                downloader.naming_template = "{original_name}"
                downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                    0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
                )
                result = await downloader.download_media_file(
                    {**build_media_info(160), "filename": filename}
                )
                self.assertEqual(result["status"], "success")
                self.assertEqual(Path(result["file_path"]).name, filename)
                self.assertEqual(Path(result["file_path"]).read_bytes(), b"downloaded-audio")

    async def test_destination_appearing_during_download_keeps_both_files(self):
        for race_at_rename in (False, True):
            with self.subTest(race_at_rename=race_at_rename), tempfile.TemporaryDirectory() as temp_dir:
                target = Path(temp_dir) / "Artist - Track.wav"
                client = FakeDownloadClient()
                real_download = client.download_media

                async def download(document, file):
                    result = await real_download(document, file)
                    if not race_at_rename:
                        target.write_bytes(b"existing-content")
                    return result

                def race_rename(source, destination):
                    target.write_bytes(b"existing-content")
                    raise FileExistsError(str(destination))

                client.download_media = download
                downloader = TelegramDownloader(client, FakeDownloadConfig(temp_dir))
                downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                    0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
                )
                rename_context = (
                    patch.object(Path, "rename", race_rename)
                    if race_at_rename else nullcontext()
                )
                with rename_context:
                    result = await downloader.download_media_file(
                        {**build_media_info(170), "filename": "Artist - Track.wav"}
                    )
                downloaded = Path(temp_dir) / "Artist - Track__170.wav"
                self.assertEqual(result["status"], "success")
                self.assertEqual(Path(result["file_path"]), downloaded)
                self.assertEqual(target.read_bytes(), b"existing-content")
                self.assertEqual(client.download_calls, 1)
                self.assertEqual(downloaded.read_bytes(), b"downloaded-audio")

    async def test_known_duration_does_not_probe_downloaded_file(self):
        for duration in (180, 300.5, 900):
            with self.subTest(duration=duration):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = FakeDownloadConfig(
                        temp_dir,
                        normalize_track_names=False,
                        duration_filter={"min_sec": 180, "max_sec": 900},
                    )
                    downloader = TelegramDownloader(FakeDownloadClient(), config)
                    downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                        0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
                    )

                    def unexpected_probe(_path):
                        self.fail("Known Telegram duration must not invoke ffprobe")

                    downloader._probe_duration_seconds = unexpected_probe
                    media_info = build_media_info(124)
                    media_info["audio_meta"] = {"duration": duration}

                    result = await downloader.download_media_file(media_info)

                    self.assertEqual(result["status"], "success")
                    self.assertEqual(
                        Path(result["file_path"]).read_bytes(), b"downloaded-audio"
                    )

    async def test_missing_duration_is_queued_then_probed_and_rejected(self):
        missing_metadata = [None, {}, {"title": "Track"}]
        invalid_durations = [None, 0, -1, "unknown", float("nan"), float("inf"), True]
        missing_metadata.extend({"duration": value} for value in invalid_durations)
        for audio_meta in missing_metadata:
            with self.subTest(audio_meta=audio_meta):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = FakeDownloadConfig(
                        temp_dir,
                        normalize_track_names=False,
                        duration_filter={"min_sec": 180, "max_sec": 900},
                    )
                    client = FakeDownloadClient()
                    downloader = TelegramDownloader(client, config)
                    downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                        0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
                    )

                    def probe_downloaded_file(path):
                        self.assertEqual(path.read_bytes(), b"downloaded-audio")
                        return 125.0

                    downloader._probe_duration_seconds = probe_downloaded_file
                    media_info = {
                        **build_media_info(124),
                        "has_media": True,
                        "audio_meta": audio_meta,
                        "document_id": 224,
                        "access_hash": 1124,
                        "file_reference": b"ref",
                    }
                    coordinator = FakeDownloadCoordinator()
                    tracker_manager = TrackerManager(temp_dir)
                    processor = ChannelProcessor(
                        FakeParser([media_info]),
                        MediaFilter(config),
                        tracker_manager,
                        coordinator,
                        logging.getLogger("channel_processor_test"),
                    )

                    scan_result = await processor.process_channel(
                        "-100test", SimpleNamespace(title="Synthetic Channel")
                    )
                    self.assertEqual(scan_result["files_queued"], 1)
                    request, file_info = coordinator.queued_tasks[0]
                    with self.assertLogs(
                        "telegram_music_downloader", level="INFO"
                    ) as logs:
                        result = await downloader.download_media_file(request, file_info)

                    self.assertEqual(client.download_calls, 1)
                    self.assertEqual(result["status"], "skipped")
                    self.assertIn(
                        "Duration 125.0 sec is below minimum 180 sec", result["reason"]
                    )
                    self.assertIn(
                        "[FILTER] duration: [180 sec > 125.0 sec] track_124__124.mp3",
                        "\n".join(logs.output),
                    )
                    expected_path = Path(request.download_dir) / "track_124__124.mp3"
                    self.assertFalse(expected_path.exists())
                    self.assertEqual(request.file_tracker.downloaded_files, {})

    async def test_duration_probe_failure_deletes_file_and_returns_failed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = FakeDownloadConfig(
                temp_dir,
                normalize_track_names=False,
                duration_filter={"min_sec": 180, "max_sec": 900},
            )
            client = FakeDownloadClient()
            downloader = TelegramDownloader(client, config)
            downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
            )

            def _raise_probe_error(_path):
                raise RuntimeError("ffprobe could not read duration")

            downloader._probe_duration_seconds = _raise_probe_error

            result = await downloader.download_media_file(build_media_info(125))

            expected_path = Path(temp_dir) / "track_125__125.mp3"
            self.assertEqual(result["status"], "failed")
            self.assertIn("ffprobe could not read duration", result["reason"])
            self.assertFalse(expected_path.exists())

    async def test_duration_above_filter_is_deleted_and_skipped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = FakeDownloadConfig(
                temp_dir,
                normalize_track_names=False,
                duration_filter={"min_sec": 180, "max_sec": 900},
            )
            client = FakeDownloadClient()
            downloader = TelegramDownloader(client, config)
            downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
            )
            downloader._probe_duration_seconds = lambda _path: 960.0

            result = await downloader.download_media_file(build_media_info(126))

            expected_path = Path(temp_dir) / "track_126__126.mp3"
            self.assertEqual(result["status"], "skipped")
            self.assertIn("Duration 960.0 sec exceeds maximum 900 sec", result["reason"])
            self.assertFalse(expected_path.exists())

    async def test_existing_normalized_name_compares_content_before_skipping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = FakeDownloadConfig(temp_dir, normalize_track_names=True)
            client = FakeDownloadClient()
            downloader = TelegramDownloader(client, config)
            downloader._get_message_by_id = lambda _payload: asyncio.sleep(
                0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
            )

            final_path = Path(temp_dir) / "Artist - Track (Alice Remix).FLAC"
            final_path.write_bytes(b"downloaded-audio")

            result = await downloader.download_media_file(
                {
                    "message_id": 123,
                    "channel_id": "test-channel",
                    "filename": "[PROMO] Artist_-_Track_-_Alice_Remix.FLAC.FLAC",
                    "file_size": len(DOWNLOAD_PAYLOAD),
                    "type": "audio",
                    "mime_type": "audio/flac",
                    "document_id": 1,
                    "access_hash": 2,
                    "file_reference": b"ref",
                }
            )

            temp_path = Path(temp_dir) / "[PROMO] Artist_-_Track_-_Alice_Remix.FLAC__123.FLAC"

            self.assertEqual(result["status"], "skipped")
            self.assertIn("Identical normalized file already exists", result["reason"])
            self.assertEqual(result["file_path"], str(final_path))
            self.assertTrue(final_path.exists())
            self.assertFalse(temp_path.exists())
            self.assertEqual(client.download_calls, 1)

            final_path.write_bytes(b"existing-content")
            result = await downloader.download_media_file(
                {**build_media_info(124), "filename": "Artist - Track - Alice Remix.FLAC"}
            )
            kept = Path(temp_dir) / "Artist - Track - Alice Remix__124.FLAC"
            self.assertEqual(result["status"], "success")
            self.assertEqual(Path(result["file_path"]), kept)
            self.assertEqual(kept.read_bytes(), b"downloaded-audio")
            self.assertEqual(final_path.read_bytes(), b"existing-content")
            self.assertEqual(client.download_calls, 2)


class DownloadIntegrityTests(unittest.IsolatedAsyncioTestCase):
    """A file at its final path must always hold every byte Telegram reported."""

    @staticmethod
    def _build_downloader(client, temp_dir, tracker=None):
        downloader = TelegramDownloader(
            client, FakeDownloadConfig(temp_dir, normalize_track_names=False), tracker
        )
        downloader._get_message_by_id = lambda _payload: asyncio.sleep(
            0, result=SimpleNamespace(media=SimpleNamespace(document=object()))
        )
        return downloader

    @staticmethod
    def _leftover_part_files(temp_dir):
        return sorted(path.name for path in Path(temp_dir).glob("*.part"))

    async def test_truncated_transfer_is_rejected_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = FakeDownloadClient(payload=DOWNLOAD_PAYLOAD[:5])
            tracker = FileTracker(
                str(Path(temp_dir) / "download_state.json"), "test-channel"
            )
            downloader = self._build_downloader(client, temp_dir, tracker)

            result = await downloader.download_media_file(build_media_info(200))

            self.assertEqual(result["status"], "failed")
            self.assertIn("Incomplete download", result["reason"])
            self.assertIsNone(result["file_path"])
            self.assertFalse((Path(temp_dir) / "track_200__200.mp3").exists())
            self.assertEqual(self._leftover_part_files(temp_dir), [])
            self.assertEqual(tracker.downloaded_files, {})

    async def test_interrupted_transfer_leaves_no_file_at_destination(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            class InterruptingClient:
                async def download_media(self, _document, file: str):
                    Path(file).write_bytes(DOWNLOAD_PAYLOAD[:4])
                    raise ConnectionError("connection reset while downloading")

            downloader = self._build_downloader(InterruptingClient(), temp_dir)

            result = await downloader.download_media_file(build_media_info(201))

            self.assertEqual(result["status"], "critical")
            self.assertIn("connection reset", result["reason"])
            self.assertFalse((Path(temp_dir) / "track_201__201.mp3").exists())
            self.assertEqual(self._leftover_part_files(temp_dir), [])

    async def test_incomplete_file_from_earlier_run_is_replaced(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            stale = Path(temp_dir) / "track_202__202.mp3"
            stale.write_bytes(DOWNLOAD_PAYLOAD[:6])
            client = FakeDownloadClient()
            downloader = self._build_downloader(client, temp_dir)

            result = await downloader.download_media_file(build_media_info(202))

            self.assertEqual(result["status"], "success")
            self.assertEqual(client.download_calls, 1)
            self.assertEqual(stale.read_bytes(), DOWNLOAD_PAYLOAD)
            self.assertEqual(self._leftover_part_files(temp_dir), [])

    async def test_complete_file_from_earlier_run_is_still_skipped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            existing = Path(temp_dir) / "track_203__203.mp3"
            existing.write_bytes(DOWNLOAD_PAYLOAD)
            client = FakeDownloadClient()
            downloader = self._build_downloader(client, temp_dir)

            result = await downloader.download_media_file(build_media_info(203))

            self.assertEqual(result["status"], "skipped")
            self.assertEqual(client.download_calls, 0)

    async def test_tracked_incomplete_file_is_not_treated_as_downloaded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tracker = FileTracker(
                str(Path(temp_dir) / "download_state.json"), "test-channel"
            )
            tracked = Path(temp_dir) / "track_204__204.mp3"
            tracked.write_bytes(DOWNLOAD_PAYLOAD)
            request = {**build_media_info(204), "download_dir": temp_dir}
            await tracker.track_downloaded_file(request, str(tracked))

            should_skip, reason = tracker.should_skip_file(request)
            self.assertTrue(should_skip)
            self.assertIn("File already downloaded:", reason)

            tracked.write_bytes(DOWNLOAD_PAYLOAD[:3])
            should_skip, _reason = tracker.should_skip_file(request)
            self.assertFalse(should_skip)

    async def test_long_names_fit_the_file_system(self):
        def bytes_like_linux(name):
            return len(name.encode("utf-8"))

        with tempfile.TemporaryDirectory() as temp_dir:
            downloader = self._build_downloader(FakeDownloadClient(), temp_dir)
            request = {**build_media_info(7), "filename": "漢" * 300 + ".flac"}
            for name_length in (len, bytes_like_linux):
                with patch("download._name_length", name_length):
                    name = downloader._generate_filename(request)
                    renamed = downloader._add_message_id(Path(temp_dir) / name, 7).name
                    part = downloader._build_part_path(Path(temp_dir) / name, 7).name
                self.assertIn(name_length(name), (254, 255))
                self.assertTrue(name.endswith("漢.flac"))
                self.assertLessEqual(name_length(renamed), 255)
                self.assertTrue(renamed.endswith("__7.flac"))
                self.assertLessEqual(name_length(part), 255)
                self.assertTrue(part.endswith(".7.flac.part"))

    async def test_same_name_never_replaces_another_track(self):
        contents = {1: b"first-track", 2: b"second-track-is-longer", 3: b"third"}
        modes = ("together", "while the first is registered", "one by one")
        cases = [(mode, normalize) for mode in modes for normalize in (False, True)]
        for mode, normalize in cases:
            with (
                self.subTest(mode, normalize=normalize),
                tempfile.TemporaryDirectory() as temp_dir,
            ):
                all_started = asyncio.Event()
                started = []

                class Client:
                    async def download_media(self, message_id, file: str):
                        started.append(message_id)
                        if len(started) == len(contents):
                            all_started.set()
                        if mode == "together":
                            await all_started.wait()
                        Path(file).write_bytes(contents[message_id])
                        return file

                tracker = FileTracker(
                    str(Path(temp_dir) / "download_state.json"), "test-channel"
                )
                downloader = self._build_downloader(Client(), temp_dir, tracker)
                downloader.config.normalize_track_names = normalize
                downloader.naming_template = "{original_name}"
                downloader._get_message_by_id = lambda payload: asyncio.sleep(
                    0,
                    result=SimpleNamespace(
                        media=SimpleNamespace(document=payload.message_id)
                    ),
                )

                def download(message_id):
                    # Normalization gives the first track the name the others start with.
                    name = "Artist_-_Track" if message_id == 1 and normalize else "Artist - Track"
                    return downloader.download_media_file(
                        {
                            **build_media_info(message_id),
                            "filename": f"{name}.mp3",
                            "file_size": len(contents[message_id]),
                        }
                    )

                if mode == "together":
                    results = await asyncio.gather(*map(download, contents))
                elif mode == "one by one":
                    results = [await download(message_id) for message_id in contents]
                else:
                    hash_file = tracker._calculate_file_hash
                    hashing, release = threading.Event(), threading.Event()

                    def hash_first_slowly(file_path):
                        if Path(file_path).read_bytes() == contents[1]:
                            hashing.set()
                            release.wait(5)
                        return hash_file(file_path)

                    tracker._calculate_file_hash = hash_first_slowly
                    first = asyncio.create_task(download(1))
                    await asyncio.to_thread(hashing.wait, 5)
                    results = [await download(2), await download(3)]
                    release.set()
                    results.insert(0, await first)

                self.assertEqual([r["status"] for r in results], ["success"] * 3)
                for message_id, result in zip(contents, results):
                    self.assertEqual(
                        Path(result["file_path"]).read_bytes(), contents[message_id]
                    )
                    self.assertEqual(
                        tracker.get_downloaded_file_by_message(message_id)["file_path"],
                        result["file_path"],
                    )
                self.assertEqual(self._leftover_part_files(temp_dir), [])


class FakeSender:
    def __init__(self, client):
        self.client = client
        self.disconnected = False

    def send(self, request, ordered=False):
        self.client.used_senders.append(self)
        return asyncio.ensure_future(self.client.reply(request))

    async def disconnect(self):
        self.disconnected = True


class FakeTransferClient:
    """Serves file parts; `errors` are raised before the first part is returned."""

    def __init__(self, payload: bytes, errors=()):
        self.session = SimpleNamespace(dc_id=2)
        self.payload = payload
        self.errors = list(errors)
        self.senders = []
        self.used_senders = []

    async def _create_exported_sender(self, _dc_id):
        self.senders.append(FakeSender(self))
        return self.senders[-1]

    async def _call(self, sender, request, flood_sleep_threshold=None):
        return await sender.send(request, ordered=False)

    async def reply(self, request):
        await asyncio.sleep(0)
        if self.errors:
            raise self.errors.pop(0)
        part = self.payload[request.offset : request.offset + request.limit]
        return SimpleNamespace(bytes=part)


class DownloadConnectionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.payload = bytes(range(256)) * 5000  # Three parts, the last one short.

    def path(self, name):
        return str(Path(self.temp_dir.name) / name)

    @staticmethod
    def document():
        return SimpleNamespace(id=1, access_hash=2, file_reference=b"ref", dc_id=4)

    async def test_parallel_downloads_use_separate_reusable_connections(self):
        client = FakeTransferClient(self.payload)
        connections = DownloadConnections(client)

        for _ in range(2):
            await asyncio.gather(
                *(
                    connections.download_media(self.document(), self.path(name))
                    for name in ("a", "b", "c")
                )
            )

        self.assertEqual(len(client.senders), 3)
        self.assertEqual(set(client.used_senders), set(client.senders))
        for name in ("a", "b", "c"):
            self.assertEqual(Path(self.path(name)).read_bytes(), self.payload)

        await connections.close()
        self.assertTrue(all(sender.disconnected for sender in client.senders))

    async def test_download_waits_out_speed_limits(self):
        limits = [FloodWaitError(None, capture=2)] * 8 + [
            FloodError(None, "FLOOD_PREMIUM_WAIT_3", 420)
        ]
        client = FakeTransferClient(self.payload, limits)
        real_sleep = asyncio.sleep
        waits = []

        async def fake_sleep(seconds):
            if seconds:
                waits.append(seconds)
            await real_sleep(0)

        with patch("telegram.asyncio.sleep", fake_sleep):
            await DownloadConnections(client).download_media(
                self.document(), self.path("a")
            )

        self.assertEqual(waits, [2] * 8 + [3])
        self.assertEqual(Path(self.path("a")).read_bytes(), self.payload)

    async def test_failed_download_drops_its_connection(self):
        client = FakeTransferClient(self.payload, [ConnectionError("reset")])
        connections = DownloadConnections(client)

        with self.assertRaises(ConnectionError):
            await connections.download_media(self.document(), self.path("a"))
        await connections.download_media(self.document(), self.path("a"))

        self.assertTrue(client.senders[0].disconnected)
        self.assertEqual(len(client.senders), 2)

    async def test_silent_telegram_is_reported_as_a_connection_error(self):
        async def never(*_args):
            await asyncio.Event().wait()

        async def download(client):
            with patch.object(DownloadConnections, "REPLY_TIMEOUT", 0.05):
                await asyncio.wait_for(
                    DownloadConnections(client).download_media(
                        self.document(), self.path("a")
                    ),
                    timeout=2,
                )

        silent_reply = FakeTransferClient(self.payload)
        silent_reply.reply = never
        silent_connect = FakeTransferClient(self.payload)
        silent_connect._create_exported_sender = never
        for client in (silent_reply, silent_connect):
            with self.assertRaisesRegex(ConnectionError, "did not reply"):
                await download(client)
        self.assertTrue(silent_reply.senders[0].disconnected)

        # Telethon sleeps through short flood waits inside _call.
        flooded = FakeTransferClient(self.payload)
        answer = flooded._call

        async def call_after_flood_wait(*args, **kwargs):
            await asyncio.sleep(0.1)
            return await answer(*args, **kwargs)

        flooded._call = call_after_flood_wait
        await download(flooded)
        self.assertEqual(Path(self.path("a")).read_bytes(), self.payload)


class DownloadCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        delay_patch = patch("runtime.RETRY_DELAY_SECONDS", 0)
        delay_patch.start()
        self.addCleanup(delay_patch.stop)

    async def test_retry_keeps_join_consistent(self):
        downloader = FakeDownloader(
            outcomes={101: lambda attempt: "failed" if attempt < 3 else "success"}
        )
        coordinator = DownloadCoordinator(downloader, FakeConfig(workers=1))

        await coordinator.start()
        try:
            await coordinator.add_download_task(build_media_info(101))
            await asyncio.wait_for(coordinator.wait_completion(), timeout=2.0)
        finally:
            await coordinator.stop()

        self.assertEqual(downloader.attempts[101], 3)
        stats = coordinator.queue.get_stats()
        self.assertEqual(stats["total_added"], 1)
        self.assertEqual(stats["completed_tasks"], 1)
        self.assertEqual(stats["failed_tasks"], 0)

    async def test_terminal_outcomes_are_reported_honestly(self):
        downloader = FakeDownloader(outcomes={1: "success", 2: "skipped", 3: "failed"})
        coordinator = DownloadCoordinator(downloader, FakeConfig(workers=1))

        await coordinator.start()
        try:
            for message_id in (1, 2, 3):
                added = await coordinator.add_download_task(
                    build_media_info(message_id)
                )
                self.assertTrue(added)

            await asyncio.wait_for(coordinator.wait_completion(), timeout=2.0)
            summary = coordinator.get_session_summary()
            progress = coordinator.get_progress_info()

            self.assertEqual(summary["files_completed"], 1)
            self.assertEqual(summary["files_skipped"], 1)
            self.assertEqual(summary["files_failed"], 1)
            self.assertEqual(progress["terminal_tasks"], 3)
            self.assertEqual(progress["completed_tasks"], 1)
            self.assertEqual(progress["skipped_tasks"], 1)
            self.assertEqual(progress["failed_tasks"], 1)
        finally:
            await coordinator.stop()

    async def test_stop_shuts_workers_down_and_fails_pending_tasks(self):
        downloader = FakeDownloader(delay=0.15)
        coordinator = DownloadCoordinator(downloader, FakeConfig(workers=1))

        await coordinator.start()
        try:
            for message_id in (10, 11, 12):
                added = await coordinator.add_download_task(
                    build_media_info(message_id)
                )
                self.assertTrue(added)

            await asyncio.sleep(0.02)
            await asyncio.wait_for(coordinator.stop(), timeout=2.0)

            summary = coordinator.get_session_summary()
            self.assertEqual(summary["files_queued"], 3)
            self.assertEqual(summary["files_completed"], 1)
            self.assertEqual(summary["files_failed"], 2)
        finally:
            if coordinator.is_running:
                await coordinator.stop()


class RateLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limiter_acquire_is_non_blocking_with_large_burst(self):
        limiter = RateLimiter(requests_per_second=1000.0, burst_size=10)
        await asyncio.wait_for(limiter.acquire("worker-test"), timeout=0.5)

    async def test_skipped_files_do_not_use_up_the_rate_limit(self):
        config = FakeConfig(workers=1)
        config.get_requests_per_second = lambda: 2.0
        config.get_burst_size = lambda: 1
        message_ids = range(1, 21)
        coordinator = DownloadCoordinator(
            FakeDownloader(outcomes=dict.fromkeys(message_ids, "skipped")), config
        )
        real_sleep = asyncio.sleep
        waits = []

        async def fake_sleep(seconds):
            waits.append(seconds)
            await real_sleep(0)

        with patch("runtime.asyncio.sleep", fake_sleep):
            await coordinator.start()
            for message_id in message_ids:
                await coordinator.add_download_task(build_media_info(message_id))
            await asyncio.wait_for(coordinator.wait_completion(), timeout=2.0)
            await coordinator.stop()

        self.assertEqual(coordinator.get_session_summary()["files_skipped"], 20)
        self.assertEqual(waits, [])

        # A token returned while another worker waits for one is not lost.
        limiter = RateLimiter(requests_per_second=2.0, burst_size=1)
        await limiter.acquire()

        async def refund_while_waiting(_seconds):
            limiter.refund()

        with patch("runtime.asyncio.sleep", refund_while_waiting):
            await limiter.acquire()
        self.assertEqual(limiter.tokens, 1)


class FakeSessionConfig(FakeConfig, FakeDownloadConfig):
    def __init__(self, download_dir: str, channels, queue_size: int = 50):
        FakeConfig.__init__(self)
        FakeDownloadConfig.__init__(self, download_dir, normalize_track_names=False)
        self.channels = channels
        self.queue_size = queue_size
        self.max_files = 0
        self.date_to = None

    def get_channels(self):
        return self.channels

    def get_max_files_per_run(self) -> int:
        return self.max_files

    def get_message_timeout(self) -> float:
        return 0

    def get_max_queue_size(self) -> int:
        return self.queue_size

    def get_date_filter(self):
        return {"from": None, "to": self.date_to}


class FakeTelegram:
    """Serves channel scans and file transfers, one audio file per message."""

    def __init__(self, channels, scan_errors=None, transfer_errors=None):
        self.channels = channels
        self.scan_errors = scan_errors or {}
        self.transfer_errors = transfer_errors or {}
        self.last_scanned_id = None
        self.attempts = {}

    async def get_entity(self, channel):
        return SimpleNamespace(id=1, title=f"Title {channel}")

    async def iter_messages(
        self, entity, reverse=False, min_id=0, offset_date=None, **_kwargs
    ):
        channel = entity.title.removeprefix("Title ")
        if not reverse:
            for message_id, date in reversed(self.channels[channel].items()):
                if not offset_date or date.replace(tzinfo=None) < offset_date:
                    yield self._build_message(message_id, date)
            return
        for message_id, date in self.channels[channel].items():
            if message_id > min_id:
                self.last_scanned_id = message_id
                yield self._build_message(message_id, date)
        if channel in self.scan_errors:
            raise self.scan_errors[channel]

    @staticmethod
    def _build_message(message_id, date):
        document = SimpleNamespace(
            id=message_id,
            access_hash=1,
            file_reference=b"ref",
            dc_id=2,
            size=len(DOWNLOAD_PAYLOAD),
            mime_type="audio/mpeg",
            attributes=[DocumentAttributeFilename(f"track_{message_id}.mp3")],
        )
        media = SimpleNamespace(document=document)
        return SimpleNamespace(id=message_id, date=date, media=media)

    async def download_media(self, document, file: str):
        self.attempts[document.id] = self.attempts.get(document.id, 0) + 1
        await asyncio.sleep(0)  # The scan refills the queue during a transfer.
        errors = self.transfer_errors.get(document.id)
        if isinstance(errors, list):
            error = errors.pop(0) if errors else None
        else:
            error = errors
        if error:
            raise error
        # Distinct content: the registry is keyed by the file hash.
        payload = document.id.to_bytes(len(DOWNLOAD_PAYLOAD), "big")
        Path(file).write_bytes(payload)
        return file


class DownloadSessionTests(unittest.IsolatedAsyncioTestCase):
    """Whole sessions: real scan, queue, workers, downloader and state files."""

    MESSAGE_DATE = datetime(2026, 9, 16, 12, tzinfo=timezone.utc)

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.output_dir = Path(temp_dir.name)
        self.waits = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds):
            if seconds:
                self.waits.append(seconds)
            await real_sleep(0)

        sleep_patch = patch("runtime.asyncio.sleep", fake_sleep)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _messages(self, count):
        return dict.fromkeys(range(1, count + 1), self.MESSAGE_DATE)

    def _build_runner(self, telegram, output_dir=None, queue_size=50):
        config = FakeSessionConfig(
            str(output_dir or self.output_dir), list(telegram.channels), queue_size
        )
        runner = SessionRunner.__new__(SessionRunner)
        runner.config = config
        runner.logger = logging.getLogger("telegram_music_downloader")
        runner.tracker_manager = TrackerManager(config.get_download_dir())
        runner.parser = MessageParser(telegram, config)
        runner.downloader = TelegramDownloader(telegram, config)
        runner.download_coordinator = DownloadCoordinator(runner.downloader, config)
        runner.channel_processor = ChannelProcessor(
            runner.parser,
            MediaFilter(config),
            runner.tracker_manager,
            runner.download_coordinator,
            runner.logger,
        )
        return runner

    @staticmethod
    async def _run(runner):
        return await asyncio.wait_for(runner.run_download_session(), timeout=5)

    @staticmethod
    def _checkpoint(runner, channel="@a"):
        # Read from disk, as the next run does.
        manager = TrackerManager(runner.config.get_download_dir())
        tracker, _ = manager.get_or_create_trackers(f"Title {channel}", channel)
        return tracker.get_last_processed_id()

    async def test_session_errors_stop_before_the_first_lost_message(self):
        cases = [
            ("network", ConnectionError("Telegram is unreachable"), 3),
            ("full disk", OSError(errno.ENOSPC, "No space left on device"), 3),
            ("drive", OSError(errno.ENOENT, "The drive is gone"), 3),
            ("last file", ConnectionError("Telegram is unreachable"), 20),
        ]
        for name, error, first_lost in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as output_dir:
                self.waits.clear()
                telegram = FakeTelegram(
                    {"@a": self._messages(20)},
                    transfer_errors=dict.fromkeys(range(first_lost, 21), error),
                )
                runner = self._build_runner(telegram, output_dir, queue_size=2)
                if name == "drive":
                    runner.downloader.download_dir = Path(output_dir) / "unplugged"

                with self.assertRaisesRegex(RuntimeError, error.args[-1]):
                    await self._run(runner)

                self.assertEqual(self._checkpoint(runner), first_lost - 1)
                self.assertEqual(telegram.attempts[first_lost], 3)
                self.assertEqual(self.waits[:2], [10, 10])
                if first_lost == 20:
                    self.assertEqual(len(self.waits), 2)
                else:
                    self.assertLess(telegram.last_scanned_id, 20)

    async def test_short_outage_during_a_scan_loses_nothing(self):
        telegram = FakeTelegram(
            {"@a": self._messages(8)},
            transfer_errors={3: [ConnectionError("reset"), ConnectionError("reset")]},
        )
        runner = self._build_runner(telegram, queue_size=2)

        results = await self._run(runner)

        self.assertEqual(results["total_files_downloaded"], 8)
        self.assertEqual(self._checkpoint(runner), 8)

    async def test_error_of_a_single_file_does_not_stop_the_session(self):
        telegram = FakeTelegram(
            {"@a": self._messages(8)},
            transfer_errors={3: OSError(errno.ENAMETOOLONG, "File name too long")},
        )
        runner = self._build_runner(telegram)

        results = await self._run(runner)

        self.assertEqual(results["total_files_downloaded"], 7)
        self.assertEqual(results["total_files_failed"], 1)
        self.assertEqual(telegram.attempts[3], 3)
        self.assertEqual(self.waits, [10, 10])
        self.assertEqual(self._checkpoint(runner), 8)

    async def test_bad_files_in_a_row_do_not_stop_the_session(self):
        # Every worker meets a bad file while the scan keeps the queue full.
        bad_ids = range(3, 11)
        telegram = FakeTelegram(
            {"@a": self._messages(20)},
            transfer_errors=dict.fromkeys(bad_ids, RuntimeError("file is unavailable")),
        )
        runner = self._build_runner(telegram, queue_size=2)

        results = await self._run(runner)

        self.assertEqual(results["total_files_downloaded"], 12)
        self.assertEqual(results["total_files_failed"], len(bad_ids))
        self.assertEqual({telegram.attempts[bad_id] for bad_id in bad_ids}, {3})
        self.assertEqual(self._checkpoint(runner), 20)

    async def test_broken_scan_fails_the_session_after_the_other_channels(self):
        telegram = FakeTelegram(
            {"@broken": self._messages(2), "@good": self._messages(5)},
            scan_errors={"@broken": ValueError("history is unavailable")},
        )
        runner = self._build_runner(telegram)
        runner.config.max_files = 5

        with self.assertRaises(ScanError) as raised:
            await self._run(runner)

        self.assertIn("@broken", str(raised.exception))
        self.assertIn("history is unavailable", str(raised.exception))
        self.assertNotIn("@good", str(raised.exception))
        self.assertEqual(self._checkpoint(runner, "@broken"), 2)
        # The two files queued before the scan broke count toward the limit of five.
        self.assertEqual(self._checkpoint(runner, "@good"), 3)
        self.assertEqual(runner.session_results["total_files_downloaded"], 5)
        self.assertEqual(runner.session_results["channels_processed"], 1)

    async def test_files_are_counted_before_the_download(self):
        too_late = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)
        cases = [("all", 0, 9), ("limit", 4, 4), ("count fails", 0, 0)]
        for name, max_files, expected in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as output_dir:
                telegram = FakeTelegram(
                    {"@a": {**self._messages(4), 50: too_late}, "@b": self._messages(5)}
                )
                runner = self._build_runner(telegram, output_dir)
                runner.config.date_to = datetime(2026, 9, 16)
                runner.config.max_files = max_files
                if name == "count fails":
                    runner.parser.get_scan_bounds = None
                coordinator = runner.download_coordinator
                real_start = coordinator.start
                seen = []
                counting = []
                real_log = runner._log_counting

                def log_counting():
                    counting.append(dict(runner.counting))
                    real_log()

                async def start():
                    # Counting saves no progress and is over before the download.
                    seen.append((coordinator.expected_files, runner.counting))
                    seen.append(self._checkpoint(runner))
                    await real_start()
                    seen.append(coordinator.get_progress_info()["total_tasks"])

                coordinator.start = start
                runner._log_counting = log_counting
                with patch("app.COUNT_LOG_INTERVAL_SECONDS", 0):
                    results = await self._run(runner)

                self.assertEqual(seen, [(expected, None), None, expected])
                self.assertEqual(results["total_files_downloaded"], max_files or 9)
                self.assertEqual(coordinator.expected_files, 0)
                if expected:
                    percents = [item["percent"] for item in counting]
                    self.assertEqual(percents, sorted(percents))
                    self.assertEqual(percents[-1], 100)
                    self.assertEqual(counting[-1]["remaining_seconds"], 0)

    async def test_messages_after_the_end_date_stay_for_a_later_run(self):
        dates = {day: datetime(2026, 9, day, 12, tzinfo=timezone.utc) for day in range(1, 7)}
        telegram = FakeTelegram({"@a": dates})
        runner = self._build_runner(telegram)
        runner.config.date_to = datetime(2026, 9, 4)

        results = await self._run(runner)
        self.assertEqual(results["total_files_downloaded"], 4)
        self.assertEqual(self._checkpoint(runner), 4)

        results = await self._run(self._build_runner(telegram))
        self.assertEqual(results["total_files_downloaded"], 2)
        self.assertEqual(self._checkpoint(runner), 6)


class TelegramLocatorTests(unittest.TestCase):
    def test_locator_rejects_missing_required_fields(self):
        locator = TelegramDocumentLocator()
        message = locator.create_message_for_request(
            {
                "message_id": 1,
                "channel_id": "chan",
                "filename": "track.wav",
                "file_size": 100,
                "type": "audio",
            }
        )

        self.assertIsNone(message)

    def test_locator_creates_message_for_valid_request(self):
        locator = TelegramDocumentLocator()
        message = locator.create_message_for_request(
            {
                "message_id": 1,
                "channel_id": "chan",
                "filename": "track.wav",
                "file_size": 100,
                "type": "audio",
                "mime_type": "audio/vnd.wave",
                "document_id": 10,
                "access_hash": 20,
                "file_reference": b"ref",
            }
        )

        self.assertIsNotNone(message)
        self.assertEqual(message.media.document.id, 10)


if __name__ == "__main__":
    unittest.main()
