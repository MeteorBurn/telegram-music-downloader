import asyncio
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from logger import get_logger
from models import DownloadOutcome, DownloadRequest, get_audio_duration_seconds
from renamer import analyze_track_name
from telegram import create_telegram_locator, is_session_error


PART_SUFFIX = ".part"
MAX_PART_STEM_LENGTH = 100
MAX_PART_EXTENSION_LENGTH = 20
PROBE_TIMEOUT_SECONDS = 60


def _name_length(name: str) -> int:
    # Windows limits a name to 255 UTF-16 units, Linux to 255 bytes.
    if os.name == "nt":
        return len(name.encode("utf-16-le")) // 2
    return len(name.encode("utf-8"))


def _fit_name(stem: str, ending: str) -> str:
    while stem and _name_length(stem + ending) > 255:
        stem = stem[:-1]
    return stem + ending


class TelegramDownloader:
    def __init__(self, client, config_loader, file_tracker=None):
        self.client = client
        self.config = config_loader
        self.file_tracker = file_tracker
        self.logger = get_logger()
        self.telegram_locator = create_telegram_locator()
        self.download_dir = Path(self.config.get_download_dir())
        self.naming_template = self.config.get_naming_template()
        self.date_format = self.config.get_date_format()
        # Files of this session by path: the registry lists one only after it is hashed.
        self._published: Dict[Path, Dict[str, int]] = {}
        self.download_dir.mkdir(parents=True, exist_ok=True)

    async def download_media_file(
        self, media_info: Any, file_info: str = ""
    ) -> Dict[str, Any]:
        request = DownloadRequest.from_payload(media_info)
        file_tracker = request.file_tracker or self.file_tracker

        if file_tracker:
            should_skip, skip_reason = file_tracker.should_skip_file(request)
            if should_skip:
                if skip_reason.startswith("File already downloaded:"):
                    self.logger.info(f"[SKIP] Skipped: {skip_reason}")
                else:
                    self.logger.info(
                        f"[SKIP] Skipped: {request.filename} {file_info} - {skip_reason}"
                    )
                return DownloadOutcome(
                    status="skipped",
                    reason=skip_reason,
                    file_path=None,
                    logged=True,
                ).to_dict()

        try:
            filename = self._generate_filename(request)
            download_dir = Path(request.download_dir or self.download_dir)
            download_dir.mkdir(parents=True, exist_ok=True)
            file_path = download_dir / filename
            if self._belongs_to_another_track(file_path, request, file_tracker):
                file_path = self._add_message_id(file_path, request.message_id)
            predicted_final_path = self._predict_final_path(file_path, request.message_id)

            existed_before = file_path.exists()
            if existed_before:
                incomplete = self._describe_incomplete_file(file_path, request.file_size)
                if incomplete is None:
                    return await self._build_existing_file_skip_result(
                        request,
                        file_info,
                        file_tracker,
                        file_path,
                        "File with same name already exists",
                    )
                self.logger.warning(
                    f"[WARN] Replacing incomplete file {file_path.name}: {incomplete}"
                )

            message = await self._get_message_by_id(request)
            if not message:
                self.logger.error(
                    f"[FAIL] Could not retrieve message {request.message_id}"
                )
                return DownloadOutcome(
                    status="failed",
                    reason=f"Could not retrieve message {request.message_id}",
                    file_path=None,
                    logged=True,
                ).to_dict()

            part_path = self._build_part_path(file_path, request.message_id)
            try:
                transfer_failure = await self._transfer_to_part_file(
                    message, part_path, request, filename, file_info, file_path.name
                )
                if transfer_failure:
                    return transfer_failure.to_dict()
                # No await between this check and the replace: other workers use the name too.
                if file_path.exists() and (
                    not existed_before or file_path in self._published
                ):
                    file_path = self._add_message_id(file_path, request.message_id)
                    predicted_final_path = self._predict_final_path(
                        file_path, request.message_id
                    )
                os.replace(part_path, file_path)
                published = {
                    "message_id": request.message_id,
                    "file_size": request.file_size,
                }
                self._published[file_path] = published
            finally:
                self._discard_part_file(part_path)

            request.extra_fields["download_date"] = datetime.now()
            file_hash = None

            if self.config.get_normalize_track_names():
                normalization_result = await self._apply_normalized_filename(
                    file_path, predicted_final_path, request, file_info
                )
                if normalization_result["status"] == "skipped":
                    return await self._build_existing_file_skip_result(
                        request, file_info, file_tracker,
                        Path(normalization_result["file_path"]),
                        "Identical normalized file already exists",
                    )
                file_path = normalization_result["file_path"]
                self._published[file_path] = published

            if file_tracker:
                file_hash = await file_tracker.track_downloaded_file(
                    request, str(file_path)
                )
                message_date = self._build_message_date_suffix(request.publish_date)
                self.logger.info(
                    f"[OK] Downloaded: {file_path.name} {file_info}{message_date} (hash: {file_hash[:8]}...)"
                )
            else:
                message_date = self._build_message_date_suffix(request.publish_date)
                self.logger.info(
                    f"[OK] Downloaded: {file_path.name} {file_info}{message_date}"
                )

            return DownloadOutcome(
                status="success",
                file_path=str(file_path),
                file_hash=file_hash,
                already_existed=False,
                logged=True,
            ).to_dict()
        except Exception as exc:
            # Checked before logging, which would recreate a missing folder.
            folder_missing = not os.path.isdir(self.download_dir)
            self.logger.error(
                f"[FAIL] Download error: {request.filename} {file_info} - {exc}"
            )
            return DownloadOutcome(
                status="critical"
                if folder_missing or is_session_error(exc)
                else "failed",
                reason=str(exc) or type(exc).__name__,
                file_path=None,
                logged=True,
            ).to_dict()

    async def _transfer_to_part_file(
        self,
        message: Any,
        part_path: Path,
        request: DownloadRequest,
        filename: str,
        file_info: str,
        display_name: str,
    ) -> Optional[DownloadOutcome]:
        """Download into a scratch file. Returns a failure outcome, or None when complete."""
        self._discard_part_file(part_path)
        downloaded_file = await self.client.download_media(
            message.media.document, file=str(part_path)
        )

        if not downloaded_file:
            self.logger.error(f"[FAIL] Download returned None: {filename} {file_info}")
            return DownloadOutcome(
                status="failed", reason="Download returned None", logged=True
            )

        incomplete = self._describe_incomplete_file(part_path, request.file_size)
        if incomplete:
            reason = f"Incomplete download: {incomplete}"
            self.logger.error(f"[FAIL] {reason}: {filename} {file_info}")
            return DownloadOutcome(status="failed", reason=reason, logged=True)

        if get_audio_duration_seconds(request.audio_meta) is None:
            return await self._validate_downloaded_duration(part_path, display_name)
        return None

    def _belongs_to_another_track(
        self, file_path: Path, request: DownloadRequest, file_tracker
    ) -> bool:
        if not file_path.exists():
            return False
        owner = self._published.get(file_path)
        if owner is None and file_tracker:
            owner = file_tracker.get_downloaded_file_by_path(file_path)
        return bool(
            owner
            and owner["message_id"] != request.message_id
            and owner.get("file_size") != request.file_size
        )

    @staticmethod
    def _add_message_id(file_path: Path, message_id: int) -> Path:
        ending = f"__{message_id}{file_path.suffix}"
        return file_path.with_name(_fit_name(file_path.stem, ending))

    @staticmethod
    def _build_part_path(file_path: Path, message_id: Optional[int]) -> Path:
        """Bound every part so the scratch name fits a 255-character path component."""
        stem = file_path.stem[:MAX_PART_STEM_LENGTH]
        extension = file_path.suffix[:MAX_PART_EXTENSION_LENGTH]
        return file_path.with_name(
            _fit_name(stem, f".{message_id}{extension}{PART_SUFFIX}")
        )

    def _discard_part_file(self, part_path: Path) -> None:
        try:
            part_path.unlink(missing_ok=True)
        except OSError as exc:
            self.logger.warning(
                f"[WARN] Could not remove partial file {part_path.name}: {exc}"
            )

    def _describe_incomplete_file(
        self, file_path: Path, expected_size: int
    ) -> Optional[str]:
        """Describe a truncated file, or None when it holds every expected byte."""
        if not isinstance(expected_size, int) or expected_size <= 0:
            return None

        try:
            actual_size = file_path.stat().st_size
        except OSError:
            return None

        if actual_size >= expected_size:
            return None
        return f"{actual_size} of {expected_size} bytes"

    async def _validate_downloaded_duration(
        self, file_path: Path, display_name: str
    ) -> Optional[DownloadOutcome]:
        duration_filter = self.config.get_duration_filter()
        min_sec = duration_filter.get("min_sec")
        max_sec = duration_filter.get("max_sec")
        if min_sec is None and max_sec is None:
            return None

        try:
            duration_sec = await asyncio.to_thread(
                self._probe_duration_seconds, file_path
            )
        except Exception as exc:
            reason = f"Could not determine duration: {exc}"
            cleanup_error = self._delete_duration_rejected_file(file_path)
            if cleanup_error:
                reason = f"{reason}; {cleanup_error}"
            self.logger.error(f"[FAIL] {reason}: {display_name}")
            return DownloadOutcome(status="failed", reason=reason, logged=True)

        if min_sec is not None and duration_sec < min_sec:
            reason = f"Duration {duration_sec:.1f} sec is below minimum {min_sec} sec"
            return self._build_duration_filter_outcome(
                file_path, display_name, reason, f"[{min_sec} sec > {duration_sec:.1f} sec]"
            )

        if max_sec is not None and duration_sec > max_sec:
            reason = f"Duration {duration_sec:.1f} sec exceeds maximum {max_sec} sec"
            return self._build_duration_filter_outcome(
                file_path, display_name, reason, f"[{max_sec} sec < {duration_sec:.1f} sec]"
            )

        return None

    def _build_duration_filter_outcome(
        self, file_path: Path, display_name: str, reason: str, details: str
    ) -> DownloadOutcome:
        cleanup_error = self._delete_duration_rejected_file(file_path)
        if cleanup_error:
            failure_reason = f"{reason}; {cleanup_error}"
            self.logger.error(f"[FAIL] {failure_reason}: {display_name}")
            return DownloadOutcome(
                status="failed", reason=failure_reason, logged=True
            )

        self.logger.info(f"[FILTER] duration: {details} {display_name}")
        return DownloadOutcome(status="skipped", reason=reason, logged=True)

    def _delete_duration_rejected_file(self, file_path: Path) -> Optional[str]:
        try:
            file_path.unlink(missing_ok=True)
            return None
        except OSError as exc:
            return f"Could not delete rejected file: {exc}"

    def _probe_duration_seconds(self, file_path: Path) -> float:
        ffprobe_path = shutil.which("ffprobe")
        if not ffprobe_path:
            raise RuntimeError("ffprobe executable was not found on PATH")

        result = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            error = result.stderr.strip() or "unknown ffprobe error"
            raise RuntimeError(error)

        try:
            duration_sec = float(result.stdout.strip())
        except ValueError as exc:
            raise RuntimeError("ffprobe returned an invalid duration") from exc

        if duration_sec <= 0:
            raise RuntimeError("ffprobe returned a non-positive duration")
        return duration_sec

    async def _apply_normalized_filename(
        self,
        file_path: Path,
        normalized_path: Path,
        request: DownloadRequest,
        file_info: str,
    ) -> Dict[str, Any]:
        original_name = file_path.stem
        normalized_name = normalized_path.stem

        if normalized_path == file_path:
            return {"status": "success", "file_path": file_path}

        if normalized_path.exists():
            return await self._resolve_normalization_collision(
                file_path, normalized_path, request, file_info
            )

        try:
            file_path.rename(normalized_path)
        except FileExistsError:
            return await self._resolve_normalization_collision(
                file_path, normalized_path, request, file_info
            )
        except OSError as exc:
            if getattr(exc, "winerror", None) == 183:
                return await self._resolve_normalization_collision(
                    file_path, normalized_path, request, file_info
                )
            raise

        self.logger.info(f"[RENAME] '{original_name}' -> '{normalized_name}'")
        return {"status": "success", "file_path": normalized_path}

    async def _resolve_normalization_collision(
        self, file_path: Path, normalized_path: Path,
        request: DownloadRequest, file_info: str,
    ) -> Dict[str, Any]:
        try:
            identical = await asyncio.to_thread(self._files_are_identical, file_path, normalized_path)
        except OSError as exc:
            self.logger.warning(f"[RENAME] Cannot compare {normalized_path.name}: {exc}")
            identical = False
        if not identical:
            self.logger.info(
                f"[RENAME] Keeping {file_path.name}: destination {normalized_path.name} "
                "is not a verified duplicate"
            )
            return {"status": "success", "file_path": file_path}

        file_path.unlink()
        skip_reason = f"Identical normalized file already exists: {normalized_path}"
        return {"status": "skipped", "reason": skip_reason, "file_path": str(normalized_path)}

    @staticmethod
    def _files_are_identical(first: Path, second: Path) -> bool:
        if first.stat().st_size != second.stat().st_size:
            return False
        with first.open("rb") as left, second.open("rb") as right:
            while True:
                chunk = left.read(1024 * 1024)
                if chunk != right.read(1024 * 1024):
                    return False
                if not chunk:
                    return True

    def _predict_final_path(
        self, file_path: Path, message_id: Optional[int] = None
    ) -> Path:
        if not self.config.get_normalize_track_names():
            return file_path

        result = analyze_track_name(
            file_path.stem, extension=file_path.suffix, message_id=message_id
        )
        if result.changes or result.warnings:
            self.logger.debug(
                "Filename analysis for %s: changes=%s warnings=%s",
                file_path.name, result.changes, result.warnings,
            )
        if result.name == file_path.stem:
            return file_path
        return file_path.with_name(result.name + file_path.suffix)

    async def _build_existing_file_skip_result(
        self,
        request: DownloadRequest,
        file_info: str,
        file_tracker,
        existing_path: Path,
        reason_prefix: str,
    ) -> Dict[str, Any]:
        skip_reason = f"{reason_prefix}: {existing_path}"
        self.logger.info(
            f"[SKIP] Skipped: {request.filename} {file_info} - {skip_reason}"
        )

        if file_tracker:
            existing_file = file_tracker.get_downloaded_file_by_message(
                request.message_id
            )
            if not existing_file:
                self.logger.info(
                    f"[TRACK] Adding existing file to tracker: {existing_path.name}"
                )
                file_mtime = existing_path.stat().st_mtime
                file_download_date = datetime.fromtimestamp(file_mtime)
                existing_request = DownloadRequest.from_payload(request)
                existing_request.extra_fields["download_date"] = file_download_date
                file_hash = await file_tracker.track_downloaded_file(
                    existing_request, str(existing_path)
                )
                self.logger.info(
                    f"[TRACK] Registered existing file: {existing_path.name} (hash: {file_hash[:8]}...)"
                )

        return DownloadOutcome(
            status="skipped",
            reason=skip_reason,
            file_path=str(existing_path),
            logged=True,
        ).to_dict()

    def _build_message_date_suffix(self, publish_date: Any) -> str:
        if not publish_date:
            return ""

        try:
            if isinstance(publish_date, str):
                parsed_date = datetime.fromisoformat(
                    publish_date.replace("Z", "+00:00")
                )
            elif isinstance(publish_date, datetime):
                parsed_date = publish_date
            else:
                return ""

            return f" [{parsed_date.strftime('%Y-%m-%d')}]"
        except Exception:
            return ""

    async def _get_message_by_id(self, media_info: Any) -> Optional[Any]:
        try:
            return self.telegram_locator.create_message_for_request(media_info)
        except Exception as exc:
            self.logger.error(f"[FAIL] Error creating message object: {exc}")
            return None

    def _generate_filename(self, media_info: Any) -> str:
        try:
            request = DownloadRequest.from_payload(media_info)
            original_name = Path(request.filename).stem
            file_extension = Path(request.filename).suffix
            publish_date = request.publish_date
            download_date = request.extra_fields.get("download_date", datetime.now())

            publish_date_str = ""
            if publish_date:
                if isinstance(publish_date, str):
                    publish_date = datetime.fromisoformat(
                        publish_date.replace("Z", "+00:00")
                    )
                publish_date_str = publish_date.strftime(self.date_format)

            download_date_str = ""
            if download_date:
                if isinstance(download_date, str):
                    download_date = datetime.fromisoformat(
                        download_date.replace("Z", "+00:00")
                    )
                download_date_str = download_date.strftime(self.date_format)

            template_vars = {
                "original_name": self._sanitize_filename(original_name),
                "message_id": request.message_id,
                "publish_date": publish_date_str,
                "download_date": download_date_str,
                "file_size": request.file_size,
                "mime_type": request.mime_type.replace("/", "_")
                if request.mime_type
                else "",
            }

            audio_meta = request.audio_meta
            if audio_meta:
                template_vars.update(
                    {
                        "artist": self._sanitize_filename(
                            audio_meta.get("performer", "")
                        ),
                        "title": self._sanitize_filename(audio_meta.get("title", "")),
                        "duration": audio_meta.get("duration", 0),
                    }
                )

            filename = self.naming_template.format(**template_vars)
            filename = filename + file_extension
            filename = self._sanitize_filename(filename)
            if _name_length(filename) > 255:
                filename = _fit_name(
                    filename.removesuffix(file_extension), file_extension
                )
            return filename
        except Exception as exc:
            self.logger.error(f"Error generating filename: {exc}")
            request = DownloadRequest.from_payload(media_info)
            return f"file_{request.message_id}{Path(request.filename).suffix}"

    def _sanitize_filename(self, filename: str) -> str:
        if not filename:
            return ""

        invalid_chars = '<>:"/\\|?*'
        for char in invalid_chars:
            filename = filename.replace(char, "_")
        filename = "".join(char for char in filename if ord(char) >= 32)
        filename = filename.strip(" .")
        if not filename:
            filename = "unnamed"
        return filename

    def get_download_statistics(self) -> Dict[str, Any]:
        stats = {
            "download_directory": str(self.download_dir),
            "naming_template": self.naming_template,
        }

        if self.file_tracker:
            file_stats = self.file_tracker.get_statistics()
            stats.update(
                {
                    "total_downloaded_files": file_stats["total_downloaded_files"],
                    "total_blacklisted_files": file_stats["total_blacklisted_files"],
                }
            )

        return stats


def create_downloader(client, config_loader, file_tracker=None) -> TelegramDownloader:
    return TelegramDownloader(client, config_loader, file_tracker)
