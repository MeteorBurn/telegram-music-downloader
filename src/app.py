from pathlib import Path
from typing import Any, Dict, Optional

from channels import ChannelProcessor, create_media_filter
from config import ConfigLoader
from download import create_downloader
from logger import emit_session_lines, emit_session_message, get_logger, setup_logging
from runtime import (
    ProgressDisplay,
    create_download_coordinator,
    create_download_monitor,
)
from state import TrackerManager
from telegram import (
    DownloadConnections,
    ScanError,
    create_client,
    create_message_parser,
)


class SessionManager:
    def __init__(self, session_dir: str = "."):
        self.session_dir = Path(session_dir)
        self.logger = get_logger()
        self._ensure_session_dir()

    def _ensure_session_dir(self) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.logger.debug(f"Session directory ensured: {self.session_dir}")

    def get_session_path(self, session_name: str) -> str:
        return str(self.session_dir / session_name)

    def session_exists(self, session_name: str) -> bool:
        session_path = Path(self.get_session_path(session_name))
        session_file = session_path.with_suffix(".session")
        exists = session_file.exists()
        self.logger.debug(f"Session {session_name} exists: {exists}")
        return exists

    def get_session_info(self, session_name: str) -> Optional[dict]:
        if not self.session_exists(session_name):
            return None

        session_path = Path(self.get_session_path(session_name))
        session_file = session_path.with_suffix(".session")
        stat = session_file.stat()
        return {
            "name": session_name,
            "path": str(session_file),
            "size": stat.st_size,
            "created": stat.st_ctime,
            "modified": stat.st_mtime,
        }

    def delete_session(self, session_name: str) -> bool:
        try:
            session_path = Path(self.get_session_path(session_name))
            session_file = session_path.with_suffix(".session")
            if session_file.exists():
                session_file.unlink()
                self.logger.info(f"Session deleted: {session_name}")
                return True
            self.logger.warning(f"Session file not found: {session_name}")
            return False
        except Exception as exc:
            self.logger.error(f"Failed to delete session {session_name}: {exc}")
            return False

    def list_sessions(self) -> list[dict]:
        sessions = []
        for session_file in self.session_dir.glob("*.session"):
            session_name = session_file.stem
            session_info = self.get_session_info(session_name)
            if session_info:
                sessions.append(session_info)
        self.logger.debug(f"Found {len(sessions)} sessions")
        return sessions

    def backup_session(
        self, session_name: str, backup_dir: Optional[str] = None
    ) -> bool:
        try:
            if not self.session_exists(session_name):
                self.logger.error(f"Session not found: {session_name}")
                return False

            backup_location = (
                Path(backup_dir) if backup_dir else self.session_dir / "backups"
            )
            backup_location.mkdir(parents=True, exist_ok=True)

            session_path = Path(self.get_session_path(session_name))
            session_file = session_path.with_suffix(".session")

            import shutil
            from datetime import datetime

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_name = f"{session_name}_{timestamp}.session"
            backup_path = backup_location / backup_name
            shutil.copy2(session_file, backup_path)
            self.logger.info(f"Session backed up: {session_name} -> {backup_path}")
            return True
        except Exception as exc:
            self.logger.error(f"Failed to backup session {session_name}: {exc}")
            return False


def create_session_manager(config_loader) -> SessionManager:
    return SessionManager(config_loader.get_session_dir())


class SessionRunner:
    def __init__(self, config_path: str = "config.yaml"):
        self.config = ConfigLoader(config_path)
        self.logger = setup_logging(self.config)
        for level, message in self.config.consume_startup_messages():
            emit_session_message(message, level=level, logger=self.logger)
        self.logger.info("=" * 50)
        self.logger.info("[START] Telegram Music Downloader Started")
        self.logger.info("=" * 50)

        self.session_manager = create_session_manager(self.config)
        self.tracker_manager = TrackerManager(self.config.get_download_dir())
        self.media_filter = create_media_filter(self.config)
        self.client = None
        self.download_connections = None
        self.parser = None
        self.downloader = None
        self.download_coordinator = None
        self.download_monitor = None
        self.channel_processor = None
        self.session_results: Optional[Dict[str, Any]] = None
        self.current_channel = None

    async def initialize_client(self, interactive: bool = True):
        self.logger.info("[INIT] Connecting to Telegram...")
        self.client = await create_client(self.config, interactive=interactive)
        await self.client.connect()
        if not self.client.client.is_connected():
            raise RuntimeError("Failed to connect to Telegram")

        self.parser = create_message_parser(self.client.get_client(), self.config)
        self.download_connections = DownloadConnections(self.client.get_client())
        self.downloader = create_downloader(
            self.download_connections, self.config, file_tracker=None
        )
        self.download_coordinator = create_download_coordinator(
            self.downloader, self.config
        )
        self.download_monitor = create_download_monitor(self.download_coordinator)
        self.channel_processor = ChannelProcessor(
            parser=self.parser,
            media_filter=self.media_filter,
            tracker_manager=self.tracker_manager,
            download_coordinator=self.download_coordinator,
            logger=self.logger,
        )
        self.logger.info("[INIT] Telegram client ready")

    async def run_download_session(self, max_files: int = 0) -> Dict[str, Any]:
        session_results = {
            "channels_processed": 0,
            "total_files_found": 0,
            "total_files_downloaded": 0,
            "total_files_skipped": 0,
            "total_files_failed": 0,
            "total_messages_processed": 0,
            "channels_details": [],
        }
        self.session_results = session_results

        channels = self.config.get_channels()
        if not channels:
            self.logger.warning("[WARN] No channels configured")
            return session_results

        entities = await self.parser.get_channels_entities()
        if not entities:
            self.logger.error("[FAIL] No accessible channels found")
            return session_results

        config_max_files = self.config.get_max_files_per_run()
        if config_max_files > 0:
            max_files = (
                min(max_files, config_max_files) if max_files > 0 else config_max_files
            )

        self.logger.info(
            f"[SESSION] Processing {len(entities)} channel(s), {self.config.get_concurrent_downloads()} concurrent workers, max files: {max_files if max_files > 0 else 'unlimited'}"
        )
        await self.download_coordinator.start()

        try:
            unfinished_channels = []
            for channel_name, entity in entities:
                # Not summed from the results: a broken scan returns none.
                files_queued_total = self.download_coordinator.session_stats[
                    "files_queued"
                ]
                if max_files > 0 and files_queued_total >= max_files:
                    self.logger.info(
                        f"[SESSION] Overall file limit reached ({max_files}), stopping"
                    )
                    break

                remaining_for_channel = (
                    max_files - files_queued_total if max_files > 0 else 0
                )
                self.current_channel = channel_name
                try:
                    channel_result = await self.channel_processor.process_channel(
                        channel_name, entity, remaining_for_channel
                    )
                except ScanError as exc:
                    unfinished_channels.append(f"{entity.title} ({channel_name}): {exc}")
                    continue
                session_results["channels_details"].append(channel_result)
                session_results["channels_processed"] += 1
                session_results["total_files_found"] += channel_result["files_found"]
                session_results["total_messages_processed"] += channel_result[
                    "messages_processed"
                ]

            self.logger.info(
                "[SESSION] Scanning finished, waiting for downloads to complete..."
            )
            await self.download_coordinator.wait_completion()
            final_summary = self.download_coordinator.get_session_summary()
            session_results.update(
                {
                    "total_files_downloaded": final_summary["files_completed"],
                    "total_files_failed": final_summary["files_failed"],
                    "total_files_skipped": final_summary["files_skipped"],
                }
            )
            if unfinished_channels:
                raise ScanError(
                    f"Channels not fully scanned: {'; '.join(unfinished_channels)}"
                )
            return session_results
        finally:
            self.current_channel = None
            await self.download_coordinator.stop()

    async def show_statistics(self):
        sep = "-" * 40
        lines = [sep, "[STATS] Download Statistics", sep]
        statistics = collect_statistics(
            self.config, self.tracker_manager, self.media_filter, self.downloader
        )

        if statistics["channels"]:
            lines.append("Per-Channel Statistics:")
            for channel in statistics["channels"]:
                lines.append(
                    f"  {channel['channel_id']}: {channel['downloaded']} downloaded, {channel['blacklisted']} blacklisted, last message: {channel['last_safe_message_id']}"
                )
            lines.append(
                f"Total downloaded: {statistics['totals']['downloaded']} files across all channels"
            )
            lines.append(
                f"Total blacklisted: {statistics['totals']['blacklisted']} files across all channels"
            )
        else:
            lines.append("No channel state found in output_dir yet")

        lines.append(sep)
        lines.append(f"Output dir:  {statistics['output_dir']}")
        lines.append(f"Template:    {statistics['naming_template']}")
        lines.append(f"Workers:     {statistics['workers']}")
        lines.append(f"Queue size:  {statistics['queue_size']}")
        lines.append(f"Rate limit:  {statistics['requests_per_second']} req/sec")

        filter_summary = statistics["filters"]
        lines.append(sep)
        lines.append(f"Types filter:   {filter_summary['file_types']}")
        lines.append(f"Format filter:  {filter_summary['allowed_formats']}")
        lines.append(
            f"Size filter:    {filter_summary['size_range_mb']['min']}-{filter_summary['size_range_mb']['max']} MB"
        )
        lines.append(sep)
        emit_session_lines(lines, logger=self.logger)

    async def show_progress(self):
        if not self.download_coordinator or not self.download_coordinator.is_running:
            emit_session_message(
                "No active in-process download session. `--progress` only shows live progress during the current run; use `--stats` for persisted state.",
                logger=self.logger,
            )
            return
        ProgressDisplay.show_progress_once(self.download_coordinator)

    async def cleanup_tracker(self) -> int:
        return cleanup_missing_entries(self.tracker_manager, self.logger)

    async def close(self):
        if self.download_connections:
            await self.download_connections.close()
        if self.client:
            await self.client.disconnect()
        self.logger.info("=" * 50)
        self.logger.info("[STOP] Telegram Music Downloader Finished")
        self.logger.info("=" * 50)


def collect_statistics(
    config: ConfigLoader,
    tracker_manager: TrackerManager,
    media_filter,
    downloader=None,
    recent_limit: int = 50,
) -> Dict[str, Any]:
    """Collect persisted per-channel statistics and the active settings."""
    channels = []
    recent_files = []
    total_downloaded = 0
    total_blacklisted = 0
    total_size_mb = 0.0
    for tracker_entry in tracker_manager.load_existing_trackers():
        channel_id = tracker_entry["channel_id"]
        file_tracker = tracker_entry["file_tracker"]
        message_tracker = tracker_entry["message_tracker"]
        file_stats = (
            file_tracker.get_statistics()
            if file_tracker
            else {"total_downloaded_files": 0, "total_blacklisted_files": 0}
        )
        last_safe_message_id = (
            message_tracker.get_last_processed_id() if message_tracker else None
        )
        downloaded_entries = (
            list(file_tracker.downloaded_files.values()) if file_tracker else []
        )
        channel_size_mb = sum(
            float(entry.get("file_size_mb") or 0) for entry in downloaded_entries
        )
        for entry in downloaded_entries:
            recent_files.append(
                {
                    "channel_id": channel_id,
                    "filename": entry.get("filename"),
                    "file_size_mb": entry.get("file_size_mb"),
                    "download_date": entry.get("download_date"),
                    "message_id": entry.get("message_id"),
                }
            )

        last_track = max(
            (
                entry
                for entry in downloaded_entries
                if entry["message_id"] <= (last_safe_message_id or 0)
            ),
            key=lambda entry: entry["message_id"],
            default=None,
        )
        activity_dates = [entry.get("download_date") for entry in downloaded_entries]
        if message_tracker:
            activity_dates.append(message_tracker.store.state.last_updated)

        total_downloaded += file_stats["total_downloaded_files"]
        total_blacklisted += file_stats["total_blacklisted_files"]
        total_size_mb += channel_size_mb
        channels.append(
            {
                "channel_id": channel_id,
                "folder": tracker_entry["channel_directory"].name,
                "downloaded": file_stats["total_downloaded_files"],
                "blacklisted": file_stats["total_blacklisted_files"],
                "last_safe_message_id": last_safe_message_id,
                "last_track": {
                    "filename": last_track.get("filename"),
                    "publish_date": last_track.get("publish_date"),
                }
                if last_track
                else None,
                "files_after_checkpoint": sum(
                    entry["message_id"] > (last_safe_message_id or 0)
                    for entry in downloaded_entries
                ),
                "last_activity": max(filter(None, activity_dates), default=None),
                "total_size_mb": round(channel_size_mb, 1),
            }
        )

    recent_files.sort(key=lambda item: str(item["download_date"] or ""), reverse=True)

    download_directory = config.get_download_dir()
    naming_template = config.get_naming_template()
    if downloader:
        download_stats = downloader.get_download_statistics()
        download_directory = download_stats["download_directory"]
        naming_template = download_stats["naming_template"]

    return {
        "channels": channels,
        "totals": {
            "downloaded": total_downloaded,
            "blacklisted": total_blacklisted,
            "channels": len(channels),
            "total_size_mb": round(total_size_mb, 1),
        },
        "recent": recent_files[:recent_limit],
        "output_dir": download_directory,
        "naming_template": naming_template,
        "workers": config.get_concurrent_downloads(),
        "queue_size": config.get_max_queue_size(),
        "requests_per_second": config.get_requests_per_second(),
        "filters": media_filter.get_filter_summary(),
    }


def count_missing_entries(tracker_manager: TrackerManager) -> Dict[str, int]:
    """Count the registry entries that cleanup would remove, without changing any."""
    missing = 0
    total = 0
    for tracker_entry in tracker_manager.load_existing_trackers():
        file_tracker = tracker_entry["file_tracker"]
        if file_tracker:
            missing += len(file_tracker.find_missing_files())
            total += len(file_tracker.downloaded_files)
    return {"missing": missing, "total": total}


def cleanup_missing_entries(tracker_manager: TrackerManager, logger) -> int:
    """Remove registry entries whose files are missing; returns the removed count."""
    logger.info("[CLEANUP] Cleaning up trackers for all channels...")
    total_removed = 0
    discovered_trackers = tracker_manager.load_existing_trackers()
    for tracker_entry in discovered_trackers:
        channel_id = tracker_entry["channel_id"]
        file_tracker = tracker_entry["file_tracker"]
        if not file_tracker:
            continue
        removed_count = file_tracker.cleanup_missing_files()
        if removed_count > 0:
            logger.info(
                f"[CLEANUP] Channel {channel_id}: removed {removed_count} missing file entries"
            )
            total_removed += removed_count
    logger.info(f"[CLEANUP] Total removed: {total_removed} missing file entries")
    return total_removed


def config_exists(config_path: str) -> bool:
    return Path(config_path).exists()
