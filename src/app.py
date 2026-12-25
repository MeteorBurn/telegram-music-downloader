import time
from pathlib import Path
from typing import Any, Dict, Optional

from channels import ChannelProcessor, create_media_filter
from config import ConfigLoader
from download import create_downloader
from logger import emit_session_lines, emit_session_message, setup_logging
from runtime import create_download_coordinator
from state import TrackerManager
from telegram import (
    DownloadConnections,
    ScanError,
    create_client,
    create_message_parser,
)


COUNT_LOG_INTERVAL_SECONDS = 5


class SessionRunner:
    def __init__(self, config_path: str = "config.yaml"):
        self.config = ConfigLoader(config_path)
        self.logger = setup_logging(self.config)
        for level, message in self.config.consume_startup_messages():
            emit_session_message(message, level=level, logger=self.logger)
        self.logger.info("=" * 50)
        self.logger.info("[START] Telegram Music Downloader Started")
        self.logger.info("=" * 50)

        self.tracker_manager = TrackerManager(self.config.get_download_dir())
        self.media_filter = create_media_filter(self.config)
        self.client = None
        self.download_connections = None
        self.parser = None
        self.downloader = None
        self.download_coordinator = None
        self.channel_processor = None
        self.session_results: Optional[Dict[str, Any]] = None
        self.current_channel = None
        self.counting: Optional[Dict[str, Any]] = None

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
        self.channel_processor = ChannelProcessor(
            parser=self.parser,
            media_filter=self.media_filter,
            tracker_manager=self.tracker_manager,
            download_coordinator=self.download_coordinator,
            logger=self.logger,
        )
        self.logger.info("[INIT] Telegram client ready")

    async def _count_files(self, entities, max_files: int) -> int:
        """Count the files to download; 0 when the count failed."""
        self.logger.info("[COUNT] Counting files before the download...")
        self.counting = {
            "channel": None,
            "files": 0,
            "messages": 0,
            "percent": None,
            "remaining_seconds": None,
        }
        started = last_logged = time.monotonic()
        files = messages = scanned_ids = 0
        try:
            bounds = [
                await self.channel_processor.get_scan_bounds(name, entity)
                for name, entity in entities
            ]
            total_ids = sum(end - start for start, end in bounds)

            for (name, entity), (start, end) in zip(entities, bounds):
                self.counting["channel"] = name
                async for message_id, wanted in (
                    self.channel_processor.iter_counted_messages(name, entity)
                ):
                    messages += 1
                    files += wanted
                    # Message IDs have gaps, so the share is approximate.
                    done_ids = scanned_ids + min(message_id, end) - start
                    share = done_ids / total_ids if total_ids else 0
                    if max_files > 0:
                        share = max(share, files / max_files)
                    now = time.monotonic()
                    self.counting.update(files=files, messages=messages)
                    if share > 0:
                        self.counting.update(
                            percent=round(share * 100, 1),
                            remaining_seconds=round(
                                (now - started) * (1 - share) / share
                            ),
                        )
                    if now - last_logged >= COUNT_LOG_INTERVAL_SECONDS:
                        last_logged = now
                        self._log_counting()
                    if max_files > 0 and files >= max_files:
                        break
                if max_files > 0 and files >= max_files:
                    break
                scanned_ids += end - start
        except Exception as exc:
            self.logger.warning(
                f"[WARN] Could not count files, the total will grow during the download: {exc}"
            )
            return 0
        finally:
            self.counting = None

        self.logger.info(
            f"[COUNT] Files to download: {files} ({messages} messages checked in {time.monotonic() - started:.0f} s)"
        )
        return files

    def _log_counting(self) -> None:
        counting = self.counting
        line = f"[COUNT] {counting['files']} files in {counting['messages']} messages"
        if counting["percent"] is not None:
            minutes, seconds = divmod(counting["remaining_seconds"], 60)
            line += f", {counting['percent']:.0f}% checked, download starts in about {minutes:02d}:{seconds:02d}"
        self.logger.info(line)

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
        # Before start(): its clock drives the download speed and ETA.
        self.download_coordinator.expected_files = await self._count_files(
            entities, max_files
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

            # Everything is queued, so the real total replaces the estimate.
            self.download_coordinator.expected_files = 0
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
