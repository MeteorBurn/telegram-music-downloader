#!/usr/bin/env python3
"""Telegram Music Downloader CLI entrypoint."""

import argparse
import asyncio
import sys

from app import SessionRunner, config_exists
from config import ConfigLoader
from logger import emit_session_lines, emit_session_message, log_exception
from runtime import display_summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Telegram Music Downloader")
    parser.add_argument(
        "--config", "-c", default="src/config.yaml", help="Config file path"
    )
    parser.add_argument(
        "--max-files",
        "-m",
        type=int,
        default=0,
        help="Maximum files to download (0 = unlimited)",
    )
    parser.add_argument(
        "--stats", "-s", action="store_true", help="Show statistics only"
    )
    parser.add_argument(
        "--cleanup", action="store_true", help="Clean up tracker from missing files"
    )
    parser.add_argument(
        "--workers", "-w", type=int, help="Override number of concurrent workers"
    )
    parser.add_argument("--web", action="store_true", help="Run the local web UI")
    parser.add_argument(
        "--host", default="127.0.0.1", help="Web UI bind address (with --web)"
    )
    parser.add_argument(
        "--port", type=int, default=8766, help="Web UI port (with --web)"
    )
    return parser


async def run_cli(args) -> None:
    if not config_exists(args.config):
        print(f"Config file not found: {args.config}")
        print("Create config.yaml with your Telegram credentials and channel list")
        sys.exit(1)

    runner = None
    try:
        runner = SessionRunner(args.config)

        if args.workers:
            runner.config._config["download"]["concurrent_downloads"] = args.workers
            emit_session_message(
                f"Using {args.workers} concurrent workers (overridden from command line)",
                logger=runner.logger,
            )

        if args.stats:
            await runner.show_statistics()
        elif args.cleanup:
            removed = await runner.cleanup_tracker()
            emit_session_message(
                f"Cleaned up {removed} missing file entries", logger=runner.logger
            )
        else:
            await runner.initialize_client()
            await runner.show_statistics()
            results = await runner.run_download_session(args.max_files)

            sep = "-" * 40
            emit_session_lines(
                [
                    sep,
                    "[RESULTS] Session Results",
                    sep,
                    f"Channels processed:  {results['channels_processed']}",
                    f"Messages scanned:    {results['total_messages_processed']}",
                    f"Files found:         {results['total_files_found']}",
                    f"Files downloaded:    {results['total_files_downloaded']}",
                    f"Files skipped:       {results['total_files_skipped']}",
                    f"Files failed:        {results['total_files_failed']}",
                    sep,
                ],
                logger=runner.logger,
            )

            if runner.download_coordinator:
                display_summary(runner.download_coordinator)
    except KeyboardInterrupt:
        if runner and runner.logger:
            emit_session_message(
                "Interrupted by user. Exiting...", logger=runner.logger
            )
        else:
            print("\nInterrupted by user. Exiting...")
    except Exception as exc:
        if runner and runner.logger:
            log_exception(f"Error: {exc}", logger=runner.logger)
        else:
            print(f"\nError: {exc}")
            import traceback

            traceback.print_exc()
        sys.exit(1)
    finally:
        if runner:
            await runner.close()


def run_web_command(args) -> None:
    if not config_exists(args.config):
        print(f"Config file not found: {args.config}")
        print("Create config.yaml with your Telegram credentials and channel list")
        sys.exit(1)

    try:
        ConfigLoader(args.config)
    except Exception as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    from webapp import run_web

    run_web(args.config, args.host, args.port)


async def main(args) -> None:
    await run_cli(args)


if __name__ == "__main__":
    cli_args = build_arg_parser().parse_args()
    try:
        if cli_args.web:
            run_web_command(cli_args)
        else:
            asyncio.run(main(cli_args))
    except KeyboardInterrupt:
        print("\nInterrupted by user. Exiting...")
    except RuntimeError as exc:
        if "Event loop is closed" not in str(exc):
            raise
