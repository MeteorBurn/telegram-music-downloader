import asyncio
import errno
import re
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Dict, List, Optional

from logger import get_logger
from models import DownloadRequest, ParsedMessage

try:
    from telethon import TelegramClient
    from telethon.errors import (
        FileMigrateError,
        FloodError,
        PasswordHashInvalidError,
        PhoneCodeInvalidError,
        SessionPasswordNeededError,
        TimedOutError,
        UnauthorizedError,
    )
    from telethon.network import MTProtoSender
    from telethon.tl.functions.upload import GetFileRequest
    from telethon.tl.types import Document, InputDocumentFileLocation
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

    TELETHON_AVAILABLE = True
except ModuleNotFoundError:
    TELETHON_AVAILABLE = False

    class TelegramClient:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs):
            raise RuntimeError(
                "Telethon is required to connect to Telegram. Install project dependencies first."
            )

    class SessionPasswordNeededError(Exception):
        pass

    class PhoneCodeInvalidError(Exception):
        pass

    class PasswordHashInvalidError(Exception):
        pass

    class FloodError(Exception):
        pass

    class UnauthorizedError(Exception):
        pass

    class Document:  # type: ignore[no-redef]
        def __init__(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    class DocumentAttributeAudio:  # type: ignore[no-redef]
        pass

    class DocumentAttributeFilename:  # type: ignore[no-redef]
        pass


SESSION_ERRNOS = {
    getattr(errno, name)
    for name in ("ENOSPC", "EDQUOT", "EROFS", "EACCES", "EPERM")
    if hasattr(errno, name)
}


class TelegramNotAuthorizedError(RuntimeError):
    """The saved Telegram session is not signed in and prompting is disabled."""


class ScanError(RuntimeError):
    """A channel could not be read to the end."""


def is_session_error(exc: BaseException) -> bool:
    """Whether the network, the account or the disk failed rather than a single file."""
    if isinstance(
        exc,
        (
            ConnectionError,
            TimeoutError,
            asyncio.TimeoutError,
            FloodError,
            UnauthorizedError,
        ),
    ):
        return True
    return isinstance(exc, OSError) and exc.errno in SESSION_ERRNOS


class TelegramMusicClient:
    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_name: str,
        two_factor_enabled: bool = False,
        interactive: bool = True,
    ):
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_name = session_name
        self.two_factor_enabled = two_factor_enabled
        self.interactive = interactive
        self.client: Optional[TelegramClient] = None
        self.logger = get_logger()

    async def connect(self) -> bool:
        try:
            if not TELETHON_AVAILABLE:
                raise RuntimeError(
                    "Telethon is required to connect to Telegram. Install project dependencies first."
                )
            self.client = TelegramClient(self.session_name, self.api_id, self.api_hash)
            await self.client.connect()

            if not await self.client.is_user_authorized():
                if not self.interactive:
                    await self.client.disconnect()
                    raise TelegramNotAuthorizedError(
                        "Telegram session is not authorized. Sign in first."
                    )
                self.logger.info("[AUTH] User not authorized, starting authentication")
                await self._authenticate()
            else:
                self.logger.info("[AUTH] User already authorized")

            self.logger.info("[AUTH] Successfully connected to Telegram")
            return True
        except TelegramNotAuthorizedError:
            raise
        except Exception as exc:
            self.logger.error(f"[FAIL] Failed to connect to Telegram: {exc}")
            return False

    async def _authenticate(self) -> None:
        phone = input("Enter your phone number (with country code): ")

        try:
            await self.client.send_code_request(phone)
            code = input("Enter the verification code: ")

            try:
                await self.client.sign_in(phone, code)
            except SessionPasswordNeededError:
                if self.two_factor_enabled:
                    password = input("Enter your 2FA password: ")
                    await self.client.sign_in(password=password)
                else:
                    raise Exception("2FA is required but not enabled in config")
        except PhoneCodeInvalidError:
            self.logger.error("[AUTH] Invalid verification code")
            raise
        except PasswordHashInvalidError:
            self.logger.error("[AUTH] Invalid 2FA password")
            raise

    async def disconnect(self) -> None:
        if self.client and self.client.is_connected():
            await self.client.disconnect()
            self.logger.info("[AUTH] Disconnected from Telegram")

    def get_client(self) -> TelegramClient:
        if not self.client:
            raise RuntimeError("Client not initialized. Call connect() first")
        return self.client

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.disconnect()


async def create_client(
    config_loader, interactive: bool = True
) -> TelegramMusicClient:
    return TelegramMusicClient(
        api_id=config_loader.get_api_id(),
        api_hash=config_loader.get_api_hash(),
        session_name=config_loader.get_full_session_path(),
        two_factor_enabled=config_loader.is_two_factor_enabled(),
        interactive=interactive,
    )


class MessageParser:
    def __init__(self, client, config_loader):
        self.client = client
        self.config = config_loader
        self.logger = get_logger()

    async def get_channels_entities(self) -> List[tuple]:
        channels = self.config.get_channels()
        entities = []

        for channel in channels:
            try:
                entity = await self.client.get_entity(channel)
                entities.append((channel, entity))
                self.logger.info(
                    f"[CHANNEL] Entity resolved: {channel} -> {entity.title}"
                )
            except Exception as exc:
                self.logger.error(f"[FAIL] Failed to get entity for {channel}: {exc}")

        return entities

    async def parse_messages(
        self,
        entity,
        last_processed_id: Optional[int] = None,
        limit: Optional[int] = None,
        config_channel_id: Optional[str] = None,
    ) -> AsyncIterator[ParsedMessage]:
        timeout = self.config.get_message_timeout()

        try:
            kwargs = {
                "limit": limit,
                "reverse": True,
            }

            date_filter = self.config.get_date_filter()
            date_from = date_filter.get("from")
            date_to = date_filter.get("to")

            if (
                last_processed_id is not None
                and isinstance(last_processed_id, int)
                and last_processed_id > 0
            ):
                kwargs["min_id"] = last_processed_id
                self.logger.info(
                    f"Parsing messages from channel {entity.title} starting after message ID {last_processed_id}"
                )
            elif date_from is not None:
                kwargs["offset_date"] = date_from
                self.logger.info(
                    f"Parsing messages from channel {entity.title} starting from date {date_from.strftime('%Y-%m-%d')}"
                )
            else:
                self.logger.info(
                    f"Parsing messages from channel {entity.title} from the beginning"
                )

            message_count = 0
            async for message in self.client.iter_messages(entity, **kwargs):
                if date_to and message.date and message.date.date() > date_to.date():
                    # Not yielded: a checkpoint past it would lose it if the end date moves.
                    self.logger.info(
                        f"Reached the end date {date_to.date().isoformat()} in channel {entity.title}"
                    )
                    return

                message_count += 1

                if timeout > 0 and message_count > 1:
                    self.logger.debug(
                        f"Waiting {timeout}s before processing next message..."
                    )
                    await asyncio.sleep(timeout)

                channel_id_to_use = (
                    config_channel_id
                    if config_channel_id is not None
                    else str(entity.id)
                )
                base_message = ParsedMessage(
                    message_id=message.id,
                    channel_id=channel_id_to_use,
                    publish_date=message.date,
                    has_media=bool(message.media),
                )

                if not message.media:
                    self.logger.debug(f"Message {message.id} has no media")
                    yield base_message
                    continue

                media_info = await self._extract_media_info(message)
                if not media_info:
                    self.logger.debug(
                        f"Failed to extract media info from message {message.id}"
                    )
                    yield base_message
                    continue

                full_info = ParsedMessage.from_payload(
                    {**base_message.to_dict(), **media_info}
                )
                self.logger.debug(
                    f"Found media in message {message.id}: {full_info.filename or 'unknown'} ({full_info.media_type or 'unknown'})"
                )
                yield full_info
        except Exception as exc:
            self.logger.error(
                f"[FAIL] Error parsing messages from {entity.title}: {exc}"
            )
            raise ScanError(str(exc) or type(exc).__name__) from exc

    async def _extract_media_info(self, message) -> Optional[Dict]:
        if not hasattr(message.media, "document"):
            return None

        document = message.media.document
        if not document:
            return None

        if document.mime_type and document.mime_type.startswith("audio/"):
            media_type = "audio"
        else:
            media_type = "document"

        filename = None
        for attr in document.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                filename = attr.file_name
                break
            if isinstance(attr, DocumentAttributeAudio):
                if hasattr(attr, "title") and attr.title:
                    filename = f"{attr.title}.{self._get_extension_from_mime(document.mime_type)}"

        if not filename:
            ext = self._get_extension_from_mime(document.mime_type)
            filename = f"file_{message.id}.{ext}"

        audio_meta = None
        for attr in document.attributes:
            if isinstance(attr, DocumentAttributeAudio):
                audio_meta = {
                    "duration": getattr(attr, "duration", None),
                    "title": getattr(attr, "title", None),
                    "performer": getattr(attr, "performer", None),
                }
                break

        return {
            "filename": filename,
            "file_size": document.size,
            "mime_type": document.mime_type,
            "type": media_type,
            "audio_meta": audio_meta,
            "document_id": document.id,
            "access_hash": document.access_hash,
            "file_reference": document.file_reference,
            "dc_id": getattr(document, "dc_id", None),
        }

    def _get_extension_from_mime(self, mime_type: str) -> str:
        mime_map = {
            "audio/flac": "flac",
            "audio/wav": "wav",
            "audio/x-wav": "wav",
            "audio/aiff": "aiff",
            "audio/x-aiff": "aiff",
            "audio/mp4": "m4a",
            "audio/m4a": "m4a",
            "audio/x-m4a": "m4a",
            "audio/mpeg": "mp3",
            "audio/mp3": "mp3",
        }
        return mime_map.get(mime_type, "bin")

    async def get_channel_stats(self, entity) -> Dict:
        try:
            total_messages = 0
            media_messages = 0
            audio_files = 0
            document_files = 0

            async for message in self.client.iter_messages(entity, limit=100):
                total_messages += 1

                if message.media and hasattr(message.media, "document"):
                    media_messages += 1
                    document = message.media.document

                    if document.mime_type and document.mime_type.startswith("audio/"):
                        audio_files += 1
                    else:
                        document_files += 1

            return {
                "total_messages_sampled": total_messages,
                "media_messages": media_messages,
                "audio_files": audio_files,
                "document_files": document_files,
                "media_percentage": (media_messages / total_messages * 100)
                if total_messages > 0
                else 0,
            }
        except Exception as exc:
            self.logger.error(f"[FAIL] Error getting channel stats: {exc}")
            return {}


def create_message_parser(client, config_loader) -> MessageParser:
    return MessageParser(client, config_loader)


class DownloadConnections:
    """Downloads each file over its own connection.

    Telegram limits the speed of a single connection, and Telethon shares one between
    all downloads from a data center. Uses private Telethon APIs of the pinned version.
    """

    PART_SIZE = 512 * 1024
    MAX_PART_ATTEMPTS = 30
    MAX_WAIT_SECONDS = 60
    REPLY_TIMEOUT = 60

    def __init__(self, client):
        self.client = client
        self.logger = get_logger()
        self._idle: Dict[int, list] = {}
        self._open: list = []
        self._connect_lock = asyncio.Lock()

    async def download_media(self, document: Any, file: str) -> str:
        try:
            await self._download(document, file, document.dc_id)
        except FileMigrateError as exc:
            await self._download(document, file, exc.new_dc)
        return file

    async def close(self) -> None:
        senders, self._open = self._open, []
        self._idle.clear()
        for sender in senders:
            await sender.disconnect()

    async def _download(self, document: Any, file: str, dc_id: int) -> None:
        idle = self._idle.setdefault(dc_id, [])
        sender = idle.pop() if idle else await self._connect(dc_id)
        try:
            request = GetFileRequest(
                InputDocumentFileLocation(
                    id=document.id,
                    access_hash=document.access_hash,
                    file_reference=document.file_reference,
                    thumb_size="",
                ),
                offset=0,
                limit=self.PART_SIZE,
            )
            with open(file, "wb") as handle:
                while True:
                    part = await self._request_part(sender, request)
                    handle.write(part)
                    if len(part) < self.PART_SIZE:
                        break
                    request.offset += self.PART_SIZE
        except BaseException:
            # The connection may be broken or still have a request in flight.
            if sender in self._open:
                self._open.remove(sender)
            await sender.disconnect()
            raise
        idle.append(sender)

    async def _wait_for_reply(self, operation: Awaitable) -> Any:
        try:
            return await asyncio.wait_for(operation, self.REPLY_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise ConnectionError(
                f"Telegram did not reply within {self.REPLY_TIMEOUT} seconds"
            ) from exc

    async def _request_part(self, sender: Any, request: Any) -> bytes:
        # Only the reply is limited: Telethon sleeps through short flood waits in _call.
        limited_sender = SimpleNamespace(
            send=lambda *args, **kwargs: self._wait_for_reply(
                sender.send(*args, **kwargs)
            )
        )
        attempt = 0
        while True:
            attempt += 1
            try:
                # Zero threshold: Telethon gives up after a few waits in a row and
                # does not wait on FLOOD_PREMIUM_WAIT at all.
                result = await self.client._call(
                    limited_sender, request, flood_sleep_threshold=0
                )
                return result.bytes
            except (FloodError, TimedOutError) as exc:
                wait_seconds = self._get_wait_seconds(exc)
                if (
                    attempt >= self.MAX_PART_ATTEMPTS
                    or wait_seconds > self.MAX_WAIT_SECONDS
                ):
                    raise
            self.logger.debug(f"Waiting {wait_seconds}s before retrying a file part")
            await asyncio.sleep(wait_seconds)

    @staticmethod
    def _get_wait_seconds(exc: Any) -> int:
        seconds = getattr(exc, "seconds", None)
        if seconds is None:
            match = re.search(r"WAIT_(\d+)", str(exc))
            seconds = int(match.group(1)) if match else 1
        return max(seconds, 1)

    async def _connect(self, dc_id: int) -> Any:
        # Exporting a login mutates state shared by the whole client.
        async with self._connect_lock:
            sender = await self._wait_for_reply(self._create_sender(dc_id))
            self._open.append(sender)
            self.logger.debug(f"Opened download connection {len(self._open)} to DC {dc_id}")
            return sender

    async def _create_sender(self, dc_id: int) -> Any:
        client = self.client
        if dc_id != client.session.dc_id:
            return await client._create_exported_sender(dc_id)

        dc = await client._get_dc(dc_id)
        sender = MTProtoSender(client.session.auth_key, loggers=client._log)
        await sender.connect(
            client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=client._log,
                proxy=client._proxy,
                local_addr=client._local_addr,
            )
        )
        return sender


class TelegramDocumentLocator:
    def __init__(self):
        self.logger = get_logger()

    def create_message_for_request(self, payload: Any) -> Optional[Any]:
        request = DownloadRequest.from_payload(payload)
        if not request.has_locator:
            missing_fields = ", ".join(request.missing_locator_fields()) or "unknown"
            self.logger.error(
                f"Missing Telegram locator fields for message {request.message_id}: {missing_fields}"
            )
            return None

        document = Document(
            id=request.document_id,
            access_hash=request.access_hash,
            file_reference=request.file_reference,
            size=request.file_size,
            dc_id=request.dc_id or 1,
            mime_type=request.mime_type,
            attributes=[],
            date=None,
            thumbs=None,
            video_thumbs=None,
        )

        class MockMessage:
            def __init__(self, doc):
                self.media = doc
                self.media.document = doc

        return MockMessage(document)


def create_telegram_locator() -> TelegramDocumentLocator:
    return TelegramDocumentLocator()
