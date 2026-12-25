import asyncio
import hashlib
import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Generic, Optional, Type, TypeVar, Union

from channels import get_channel_directory
from logger import get_logger
from models import DownloadRequest, DownloadState, ScanState


T = TypeVar("T")

HASH_CHUNK_SIZE = 1024 * 1024
ACCESS_ATTEMPTS = 5
ACCESS_RETRY_SECONDS = 0.05


class StateFileError(RuntimeError):
    """A state file exists but cannot be used."""


def _retry_access(operation: Callable[[], T]) -> T:
    # Windows denies access while another thread reads or replaces the same file.
    for _ in range(ACCESS_ATTEMPTS - 1):
        try:
            return operation()
        except PermissionError:
            time.sleep(ACCESS_RETRY_SECONDS)
    return operation()


def _read_json(path: Path) -> Any:
    # Parsing after the file is closed keeps the time it blocks a save short.
    return json.loads(_retry_access(lambda: path.read_text(encoding="utf-8")))


class JsonStateStore(Generic[T]):
    def __init__(self, file_path: str, logger_name: str = __name__):
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)

    def load(self, model_cls: Type[T], defaults: Dict[str, Any]) -> T:
        try:
            payload = _read_json(self.file_path)
            if not isinstance(payload, dict):
                raise TypeError("not a JSON object")
            merged_payload = {**defaults, **payload}
            for key, default in defaults.items():
                if default is not None and not isinstance(
                    merged_payload[key], type(default)
                ):
                    raise TypeError(f"{key} is not of type {type(default).__name__}")
            return model_cls(**merged_payload)
        except FileNotFoundError:
            return model_cls(**defaults)
        except OSError as exc:
            # The contents may be fine, so do not suggest removing the file.
            raise StateFileError(f"Failed to load state: {exc}") from exc
        except (ValueError, TypeError) as exc:
            raise StateFileError(
                f"Failed to load state from {self.file_path}: the file is damaged ({exc}). "
                "Repair it or restore a backup; removing it loses the saved progress."
            ) from exc

    def save(self, state: T) -> None:
        payload = {**vars(state), "last_updated": datetime.now().isoformat()}
        temp_file = self.file_path.with_suffix(".tmp")
        with open(temp_file, "w", encoding="utf-8") as handle:
            # json.dump and indent both bypass the C encoder and stall the event loop.
            handle.write(json.dumps(payload, ensure_ascii=False))
            handle.flush()
            os.fsync(handle.fileno())
        _retry_access(lambda: temp_file.replace(self.file_path))


class ScanStateStore(JsonStateStore[ScanState]):
    SCHEMA_VERSION = 2

    def __init__(self, file_path: str, channel_id: str):
        super().__init__(file_path)
        self.channel_id = str(channel_id)
        self.state = self.load(
            ScanState,
            {
                "schema_version": self.SCHEMA_VERSION,
                "channel_id": self.channel_id,
                "last_safe_message_id": None,
                "total_messages_processed": 0,
                "last_updated": None,
            },
        )

    def update_checkpoint(self, message_id: int, processed_delta: int) -> None:
        self.state.last_safe_message_id = message_id
        self.state.total_messages_processed += processed_delta
        self.save(self.state)


class DownloadStateStore(JsonStateStore[DownloadState]):
    SCHEMA_VERSION = 2

    def __init__(self, file_path: str, channel_id: str):
        super().__init__(file_path)
        self.channel_id = str(channel_id)
        self.state = self.load(
            DownloadState,
            {
                "schema_version": self.SCHEMA_VERSION,
                "channel_id": self.channel_id,
                "downloaded_files": {},
                "blacklisted_message_ids": [],
                "total_files": 0,
                "last_updated": None,
            },
        )

    def save_state(self) -> None:
        self.state.total_files = len(self.state.downloaded_files)
        self.save(self.state)


class MessageTracker:
    SAFE_CHECKPOINT_OUTCOMES = {"completed", "skipped", "failed"}

    def __init__(self, tracker_file: str, channel_id: str):
        self.tracker_file = Path(tracker_file)
        self.channel_id = str(channel_id)
        self.logger = get_logger()
        self.store = ScanStateStore(str(self.tracker_file), self.channel_id)
        self.channel_id = self.store.state.channel_id
        self._pending_message_ids: list[int] = []
        self._message_outcomes: Dict[int, Optional[str]] = {}

    @property
    def last_processed_id(self) -> Optional[int]:
        return self.store.state.last_safe_message_id

    @property
    def total_messages_processed(self) -> int:
        return self.store.state.total_messages_processed

    def is_message_processed(self, message_id: int) -> bool:
        if self.last_processed_id is None:
            return False
        return message_id <= self.last_processed_id

    def mark_message_processed(self, message_id: int) -> None:
        self.register_message(message_id)
        self.mark_message_outcome(message_id, "completed")

    def register_message(self, message_id: int) -> None:
        if self.last_processed_id is not None and message_id <= self.last_processed_id:
            return
        if message_id in self._message_outcomes:
            return
        self._pending_message_ids.append(message_id)
        self._message_outcomes[message_id] = None

    def mark_message_outcome(self, message_id: int, outcome: str) -> Optional[int]:
        if outcome not in {"completed", "skipped", "failed", "critical"}:
            raise ValueError(f"Unsupported message outcome: {outcome}")

        self.register_message(message_id)
        if message_id not in self._message_outcomes:
            return self.last_processed_id

        self._message_outcomes[message_id] = outcome
        committed_until = self._commit_safe_prefix()
        self.logger.debug(
            f"Message {message_id} in channel {self.channel_id} recorded with outcome {outcome}; checkpoint={committed_until}"
        )
        return committed_until

    def _commit_safe_prefix(self) -> Optional[int]:
        committed_count = 0
        committed_until = self.last_processed_id

        while self._pending_message_ids:
            message_id = self._pending_message_ids[0]
            outcome = self._message_outcomes.get(message_id)
            if outcome not in self.SAFE_CHECKPOINT_OUTCOMES:
                break

            self._pending_message_ids.pop(0)
            self._message_outcomes.pop(message_id, None)
            committed_until = message_id
            committed_count += 1

        if committed_count > 0 and committed_until is not None:
            self.store.update_checkpoint(committed_until, committed_count)

        return committed_until

    def get_last_processed_id(self) -> Optional[int]:
        return self.last_processed_id

    def get_statistics(self) -> Dict[str, Any]:
        return {
            "schema_version": self.store.state.schema_version,
            "channel_id": self.channel_id,
            "total_messages_processed": self.total_messages_processed,
            "last_processed_id": self.last_processed_id,
            "tracker_file_path": str(self.tracker_file),
            "tracker_file_exists": self.tracker_file.exists(),
        }


class FileTracker:
    def __init__(self, tracker_file: str, channel_id: str):
        self.tracker_file = Path(tracker_file)
        self.channel_id = str(channel_id)
        self.logger = get_logger()
        self.store = DownloadStateStore(str(self.tracker_file), self.channel_id)
        self.channel_id = self.store.state.channel_id
        self._lock = asyncio.Lock()

    @property
    def downloaded_files(self) -> Dict[str, Dict[str, Any]]:
        return self.store.state.downloaded_files

    @property
    def blacklisted_files(self) -> set[int]:
        return set(self.store.state.blacklisted_message_ids)

    def is_file_downloaded(self, file_hash: str) -> bool:
        return file_hash in self.downloaded_files

    def is_file_blacklisted(self, message_id: int) -> bool:
        return message_id in self.blacklisted_files

    def add_blacklisted_file(self, message_id: int, reason: str = "") -> None:
        if message_id not in self.store.state.blacklisted_message_ids:
            self.store.state.blacklisted_message_ids.append(message_id)
            self.store.save_state()
        self.logger.info(f"[BLACKLIST] Message {message_id} blacklisted: {reason}")

    def remove_from_blacklist(self, message_id: int) -> None:
        if message_id in self.store.state.blacklisted_message_ids:
            self.store.state.blacklisted_message_ids.remove(message_id)
            self.store.save_state()
        self.logger.info(f"[BLACKLIST] Message {message_id} removed from blacklist")

    async def track_downloaded_file(self, payload: Any, file_path: str) -> str:
        request = DownloadRequest.from_payload(payload)
        file_hash = await asyncio.to_thread(self._calculate_file_hash, file_path)

        async with self._lock:
            file_size_mb = request.file_size / (1024 * 1024)
            download_date = request.extra_fields.get("download_date", datetime.now())
            if isinstance(download_date, datetime):
                download_date_str = download_date.isoformat()
            else:
                download_date_str = str(download_date)

            publish_date = request.publish_date
            publish_date_str = (
                publish_date.isoformat()
                if isinstance(publish_date, datetime)
                else publish_date
            )

            self.store.state.downloaded_files[file_hash] = {
                "message_id": request.message_id,
                "channel_id": request.channel_id,
                "filename": Path(file_path).name,
                "file_path": str(file_path),
                "file_size": request.file_size,
                "file_size_mb": round(file_size_mb, 1),
                "mime_type": request.mime_type,
                "download_date": download_date_str,
                "publish_date": publish_date_str,
            }
            self.store.save_state()
            self.logger.debug(
                f"[TRACK] Recorded: {request.filename} (hash: {file_hash[:8]}...)"
            )
            return file_hash

    def _calculate_file_hash(self, file_path: str) -> str:
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(HASH_CHUNK_SIZE), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    def get_downloaded_file_by_message(
        self, message_id: int
    ) -> Optional[Dict[str, Any]]:
        for file_hash, file_info in self.downloaded_files.items():
            if file_info["message_id"] == message_id:
                return {**file_info, "file_hash": file_hash}
        return None

    def get_downloaded_file_by_path(self, file_path: Path) -> Optional[Dict[str, Any]]:
        # Newest first: earlier versions could register two tracks at one path.
        for file_info in reversed(self.downloaded_files.values()):
            if Path(file_info["file_path"]) == file_path:
                return file_info
        return None

    def should_skip_file(self, payload: Any) -> tuple[bool, str]:
        request = DownloadRequest.from_payload(payload)
        message_id = request.message_id

        if self.is_file_blacklisted(message_id):
            return True, "File is blacklisted"

        existing_file = self.get_downloaded_file_by_message(message_id)
        if existing_file:
            file_path = Path(existing_file["file_path"])
            if file_path.exists():
                incomplete = self._describe_incomplete_file(file_path, existing_file)
                if incomplete is None:
                    return True, f"File already downloaded: {existing_file['file_path']}"

                self.logger.warning(
                    f"[WARN] Tracked file is incomplete, re-downloading: "
                    f"{existing_file['file_path']} ({incomplete})"
                )
            else:
                self.logger.warning(
                    f"[WARN] File tracked but missing on disk: {existing_file['file_path']}"
                )

        return False, ""

    def _describe_incomplete_file(
        self, file_path: Path, existing_file: Dict[str, Any]
    ) -> Optional[str]:
        """Describe a truncated tracked file, or None when it holds every expected byte."""
        expected_size = existing_file.get("file_size")
        if not isinstance(expected_size, int) or expected_size <= 0:
            return None

        try:
            actual_size = file_path.stat().st_size
        except OSError:
            return None

        if actual_size >= expected_size:
            return None
        return f"{actual_size} of {expected_size} bytes"

    def get_statistics(self) -> Dict[str, Any]:
        return {
            "schema_version": self.store.state.schema_version,
            "channel_id": self.channel_id,
            "total_downloaded_files": len(self.downloaded_files),
            "total_blacklisted_files": len(self.blacklisted_files),
            "tracker_file_path": str(self.tracker_file),
            "tracker_file_exists": self.tracker_file.exists(),
            "tracker_file_size": self.tracker_file.stat().st_size
            if self.tracker_file.exists()
            else 0,
        }

    def find_missing_files(self) -> list[str]:
        return [
            file_hash
            for file_hash, file_info in self.downloaded_files.items()
            if not Path(file_info["file_path"]).exists()
        ]

    def cleanup_missing_files(self) -> int:
        missing_hashes = self.find_missing_files()
        if not missing_hashes:
            return 0

        backup_path = self.tracker_file.with_name(
            f"{self.tracker_file.name}.{datetime.now():%Y%m%d_%H%M%S}.bak"
        )
        shutil.copy2(self.tracker_file, backup_path)
        self.logger.info(f"[CLEANUP] Registry backed up to {backup_path}")

        for file_hash in missing_hashes:
            file_info = self.store.state.downloaded_files.pop(file_hash)
            self.logger.info(
                f"[CLEANUP] Removing missing file from tracker: {file_info['filename']}"
            )
        self.store.save_state()

        return len(missing_hashes)


def create_message_tracker(tracker_file: str, channel_id: str) -> MessageTracker:
    return MessageTracker(tracker_file, channel_id)


def create_file_tracker(tracker_file: str, channel_id: str) -> FileTracker:
    return FileTracker(tracker_file, channel_id)


class TrackerManager:
    def __init__(self, base_download_dir: str):
        self.base_download_dir = Path(base_download_dir)
        self.message_trackers: Dict[str, MessageTracker] = {}
        self.file_trackers: Dict[str, FileTracker] = {}
        self._channel_dirs: Dict[str, Path] = {}
        self.logger = get_logger()

    def get_or_create_trackers(
        self, channel_title: str, channel_id: Union[str, int]
    ) -> tuple[MessageTracker, FileTracker]:
        channel_id_str = str(channel_id)
        if (
            channel_id_str in self.message_trackers
            and channel_id_str in self.file_trackers
        ):
            return self.message_trackers[channel_id_str], self.file_trackers[
                channel_id_str
            ]

        channel_dir = self._resolve_channel_dir(channel_title, channel_id_str)
        message_tracker = create_message_tracker(
            str(channel_dir / "scan_state.json"), channel_id_str
        )
        file_tracker = create_file_tracker(
            str(channel_dir / "download_state.json"), channel_id_str
        )
        self.message_trackers[channel_id_str] = message_tracker
        self.file_trackers[channel_id_str] = file_tracker
        self.logger.info(
            f"[INIT] Trackers created for channel {channel_title} ({channel_id_str})"
        )
        return message_tracker, file_tracker

    def get_channel_download_dir(
        self, channel_title: str, channel_id: Union[str, int]
    ) -> Path:
        return self._resolve_channel_dir(channel_title, str(channel_id)) / "downloads"

    def _resolve_channel_dir(self, channel_title: str, channel_id: str) -> Path:
        """Find the channel's folder; a renamed channel keeps its existing one."""
        if channel_id in self._channel_dirs:
            return self._channel_dirs[channel_id]

        channel_dir = get_channel_directory(
            self.base_download_dir, channel_title, channel_id
        )
        if not any(
            (channel_dir / name).exists()
            for name in ("scan_state.json", "download_state.json")
        ):
            matches = [
                entry
                for entry in self.discover_channel_state_entries()
                if entry["channel_id"] == channel_id
            ]
            if matches:
                channel_dir = max(matches, key=self._state_modified_at)[
                    "channel_directory"
                ]
        self._channel_dirs[channel_id] = channel_dir
        return channel_dir

    def _state_modified_at(self, entry: Dict[str, Any]) -> float:
        state_paths = (entry["scan_state_path"], entry["download_state_path"])
        return max(path.stat().st_mtime for path in state_paths if path is not None)

    def discover_channel_state_entries(self) -> list[Dict[str, Any]]:
        entries = []
        if not self.base_download_dir.exists():
            return entries

        for channel_dir in sorted(
            path for path in self.base_download_dir.iterdir() if path.is_dir()
        ):
            scan_state_path = channel_dir / "scan_state.json"
            download_state_path = channel_dir / "download_state.json"
            if not scan_state_path.exists() and not download_state_path.exists():
                continue

            channel_id = (
                self._read_channel_id(scan_state_path)
                or self._read_channel_id(download_state_path)
                or channel_dir.name
            )
            entries.append(
                {
                    "channel_id": str(channel_id),
                    "channel_directory": channel_dir,
                    "scan_state_path": scan_state_path
                    if scan_state_path.exists()
                    else None,
                    "download_state_path": download_state_path
                    if download_state_path.exists()
                    else None,
                }
            )

        return entries

    def load_existing_trackers(self) -> list[Dict[str, Any]]:
        discovered = []
        for entry in self.discover_channel_state_entries():
            channel_id = entry["channel_id"]
            message_tracker = None
            file_tracker = None
            try:
                if entry["scan_state_path"] is not None:
                    message_tracker = create_message_tracker(
                        str(entry["scan_state_path"]), channel_id
                    )
                if entry["download_state_path"] is not None:
                    file_tracker = create_file_tracker(
                        str(entry["download_state_path"]), channel_id
                    )
            except StateFileError as exc:
                self.logger.error(f"[FAIL] {exc}")
                continue

            discovered.append(
                {
                    **entry,
                    "message_tracker": message_tracker,
                    "file_tracker": file_tracker,
                }
            )

        return discovered

    def _read_channel_id(self, state_path: Optional[Path]) -> Optional[str]:
        if state_path is None or not state_path.exists():
            return None

        try:
            return _read_json(state_path).get("channel_id")
        except Exception as exc:
            self.logger.warning(f"[WARN] Failed to read state file {state_path}: {exc}")
            return None
