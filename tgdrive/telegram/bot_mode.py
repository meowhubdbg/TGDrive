"""Forward-to-save Telegram interface with a website-managed upload folder."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import aiohttp
from telethon import Button, functions, types, utils
from telethon.errors import ChatForwardsRestrictedError, FloodWaitError, RPCError

from tgdrive.core.config import Settings
from tgdrive.core.security import safe_name
from tgdrive.recovery.backup import BackupError
from tgdrive.settings.bot_settings import BotSettings
from tgdrive.settings.managed_settings import SettingsProblem
from tgdrive.storage.store import DriveStore
from tgdrive.telegram.clients import Client
from tgdrive.telegram.managed_bots import (
    MAX_MANAGED_BOTS_PER_BATCH,
    ManagedBotBatch,
    creation_link,
    parse_bot_count,
    suggested_username,
)

Message = Any

logger = logging.getLogger(__name__)


class _ManagedBotProblem(RuntimeError):
    """A Hebrew, token-free explanation safe to send to the admin."""


class _BotApiProblem(RuntimeError):
    """A token-free Bot API failure description, safe to log."""


_MEDIA_ATTRIBUTES = (
    "document",
    "video",
    "audio",
    "photo",
    "sticker",
    "animation",
    "voice",
    "video_note",
)


class BotMode:
    def __init__(
        self,
        *,
        client: Client,
        settings: Settings,
        store: DriveStore,
        before_write: Callable[[], Awaitable[None] | None] | None = None,
        before_delete: Callable[[], Awaitable[None]] | None = None,
        folder_settings: BotSettings | None = None,
        add_storage_bot: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        bot_api_promote: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.store = store
        self.before_write = before_write
        self.before_delete = before_delete
        # Persists a verified storage bot (ConnectionManager.add_storage_bot).
        self.add_storage_bot = add_storage_bot
        # Injectable for tests; defaults to the official Bot API promotion.
        self._bot_api_promote = bot_api_promote or self._promote_via_bot_api
        self.active_imports = 0
        self._bot_batches: dict[int, ManagedBotBatch] = {}
        self._handled_managed_bots: set[int] = set()
        self._managed_bot_lock = asyncio.Lock()
        if folder_settings is None:
            from tgdrive.storage.mongo import for_settings

            folder_settings = BotSettings(
                settings, SimpleNamespace(store=store, mongo=for_settings(settings))
            )
        self.folder_settings = folder_settings
        self._registered = False
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        if not self._registered:
            self.client.register_bot(self)
            self._registered = True
        await self.client.start()
        self._started = True
        logger.info("Telegram bot mode started")

    async def stop(self) -> None:
        if getattr(self.client, "is_connected", False):
            await self.client.stop()
        self._started = False
        logger.info("Telegram bot mode stopped")

    def close(self) -> None:
        """Folder preferences have no open local handles."""

    @staticmethod
    def _menu() -> list[list[Any]]:
        return [
            [
                Button.text("Current folder", resize=True, persistent=True),
                Button.text("Help", resize=True, persistent=True),
            ]
        ]

    async def _help(self, _client: Client, message: Message) -> None:
        value = await self.folder_settings.snapshot()
        await message.reply_text(
            "Save files to TGDrive\n\n"
            "Send or forward files, photos, videos or audio here. "
            "They will appear in your drive once saved.\n\n"
            f"Saving to: {value['folder_label']}\n\n"
            "Use /set_folder to change the upload folder on the TGDrive website.\n"
            "Tip: send photos as files to keep their original quality.\n\n"
            "בוטי אחסון: שלח מספר בין 1 ל־10 (למשל 5) או /addbots 5, "
            "אשר את יצירת כל בוט, והשאר יוגדר אוטומטית.",
            reply_markup=self._menu(),
        )

    async def _set_folder(self, _client: Client, message: Message) -> None:
        value = await self.folder_settings.snapshot()
        text = (
            f"Bot upload folder: {value['folder_label']}\n\n"
            "Choose the upload folder on the TGDrive website under "
            "Configuration → Transfer limits → Bot uploads. "
            "Your next forwarded file will be saved there."
        )
        if value["settings_url"]:
            text += "\n\n" + value["settings_url"]
        await message.reply_text(
            text,
            reply_markup=(
                [[Button.url("Set upload folder", value["settings_url"])]]
                if value["settings_url"]
                else self._menu()
            ),
        )

    async def _cancel(self, _client: Client, message: Message) -> None:
        await message.reply_text(
            "There is no folder selection to cancel. "
            "Use /set_folder to manage the upload folder on the website.",
            reply_markup=self._menu(),
        )

    async def _add_bots(self, client: Client, message: Message) -> None:
        """Send official creation links for N managed storage bots."""
        try:
            count = parse_bot_count(message.text)
        except ValueError:
            count = None
        if count is None:
            await message.reply_text(
                f"שלח מספר בין 1 ל־{MAX_MANAGED_BOTS_PER_BATCH}, למשל 5 או /addbots 5.",
                reply_markup=self._menu(),
            )
            return
        if self.add_storage_bot is None:
            await message.reply_text(
                "יצירת בוטי אחסון לא מוגדרת בשרת הזה.",
                reply_markup=self._menu(),
            )
            return
        admin_id = message.from_user.id
        active = self._bot_batches.get(admin_id)
        if active is not None and not active.done:
            await message.reply_text(
                f"כבר יש בקשה פעילה: {active.finished}/{active.requested} "
                "הושלמו. אשר את הבוטים שנותרו או המתן לסיום.",
                reply_markup=self._menu(),
            )
            return
        try:
            me = await client.native.get_me()
        except Exception:
            logger.warning("Could not resolve manager bot identity", exc_info=True)
            me = None
        manager_username = getattr(me, "username", None)
        if not manager_username:
            await message.reply_text(
                "לא הצלחתי לזהות את שם המשתמש של הבוט הראשי. נסה שוב בעוד רגע.",
                reply_markup=self._menu(),
            )
            return
        usernames: list[str] = []
        while len(usernames) < count:
            candidate = suggested_username()
            if candidate not in usernames:
                usernames.append(candidate)
        self._bot_batches[admin_id] = ManagedBotBatch(
            admin_id=admin_id, requested=count, usernames=usernames
        )
        buttons = [
            [
                Button.url(
                    f"יצירת בוט אחסון {index}/{count}",
                    creation_link(
                        manager_username, username, f"TGDrive Storage {index}"
                    ),
                )
            ]
            for index, username in enumerate(usernames, 1)
        ]
        await message.reply_text(
            f"אשר את יצירת {count} הבוטים, אחד־אחד. "
            "כל בוט שייווצר יתווסף אוטומטית לערוץ האחסון ויוגדר ב־TGDrive. "
            "אחרי הגדרה מוצלחת יהיה צורך בהפעלה מחדש של TGDrive כדי שייכנסו לעבודה.",
            reply_markup=buttons,
        )

    async def _managed_bot(self, client: Client, update: Any) -> None:
        """Configure a newly created managed bot, for authorized owners only.

        A creation link can be forwarded, so the bot belongs to whoever
        approved it. If that account is not a configured admin, ignore the
        bot completely: no token export, no promotion, no save, no reply.
        """
        owner_id = getattr(update, "user_id", None)
        bot_id = getattr(update, "bot_id", None)
        if owner_id not in self.settings.telegram_admin_ids:
            return
        if type(bot_id) is not int or bot_id <= 0:
            return
        async with self._managed_bot_lock:
            if bot_id in self._handled_managed_bots:
                return
            self._handled_managed_bots.add(bot_id)
            batch = self._bot_batches.get(owner_id)
            if batch is not None and batch.done:
                batch = None
            try:
                duplicate = await self._configure_managed_bot(client, bot_id, batch)
            except _ManagedBotProblem as problem:
                await self._report_managed_bot(
                    owner_id, batch, ok=False, detail=str(problem)
                )
            except Exception:
                logger.warning("Managed storage bot setup failed", exc_info=True)
                await self._report_managed_bot(
                    owner_id,
                    batch,
                    ok=False,
                    detail="ההגדרה נכשלה. בדוק את חיבור TGDrive ונסה ליצור בוט חדש.",
                )
            else:
                detail = (
                    "הבוט כבר מוגדר ב־TGDrive, לא נוסף כפול."
                    if duplicate
                    else "הבוט נוסף לערוץ האחסון ונשמר ב־TGDrive."
                )
                await self._report_managed_bot(
                    owner_id, batch, ok=True, detail=detail, duplicate=duplicate
                )

    async def _report_managed_bot(
        self,
        owner_id: int,
        batch: ManagedBotBatch | None,
        *,
        ok: bool,
        detail: str,
        duplicate: bool = False,
    ) -> None:
        if batch is not None:
            if ok:
                batch.completed += 1
                batch.duplicates += int(duplicate)
            else:
                batch.failed += 1
            text = f"{detail} ({batch.finished}/{batch.requested})"
            if batch.done:
                text += (
                    "\n" + f"סיום: {batch.completed} הוגדרו, {batch.failed} נכשלו."
                )
                if batch.completed > batch.duplicates:
                    text += " הפעל מחדש את TGDrive כדי שהבוטים החדשים ייכנסו לעבודה."
                self._bot_batches.pop(owner_id, None)
        else:
            text = detail
            if ok and not duplicate:
                text += " הפעל מחדש את TGDrive כדי שייכנס לעבודה."
        try:
            await self.client.native.send_message(owner_id, text)
        except Exception:
            logger.warning("Could not report managed bot progress", exc_info=True)

    async def _configure_managed_bot(
        self, client: Client, bot_id: int, batch: ManagedBotBatch | None
    ) -> bool:
        """Export token, promote in the storage channel, then save. Returns
        True when the bot was already configured (duplicate)."""
        if self.add_storage_bot is None:
            raise _ManagedBotProblem("יצירת בוטי אחסון לא מוגדרת בשרת הזה.")
        native = client.native
        input_user = await self._managed_bot_input_user(native, bot_id, batch)
        try:
            exported = await native(
                functions.bots.ExportBotTokenRequest(bot=input_user, revoke=False)
            )
        except RPCError as error:
            logger.warning(
                "Managed bot token export failed: %s: %s",
                type(error).__name__,
                error,
            )
            raise _ManagedBotProblem(
                "לא הצלחתי לקבל את פרטי הבוט החדש. ודא שמצב ניהול בוטים "
                "מופעל לבוט הראשי ב־BotFather ונסה שוב."
            ) from None
        token = getattr(exported, "token", None)
        if (
            not isinstance(token, str)
            or token.split(":", 1)[0] != str(bot_id)
            or ":" not in token
        ):
            raise _ManagedBotProblem("טלגרם החזיר פרטי בוט לא תקינים, לא נשמר כלום.")
        await self._promote_storage_bot(native, input_user, bot_id)
        label = f"Storage bot {bot_id}"
        try:
            result = await self.add_storage_bot(label, token)
        except SettingsProblem:
            raise _ManagedBotProblem(
                "הבוט נוסף לערוץ אבל השמירה ב־TGDrive נכשלה. "
                "בדוק בהגדרות החיבורים שאין העלאות פעילות ונסה שוב."
            ) from None
        return bool(result.get("duplicate"))

    async def _managed_bot_input_user(
        self, native: Any, bot_id: int, batch: ManagedBotBatch | None
    ) -> Any:
        """Resolve the new bot to an InputUser, preferring a real access hash."""
        candidates: list[Any] = [bot_id]
        if batch is not None:
            candidates.extend(f"@{username}" for username in batch.usernames)
        for candidate in candidates:
            try:
                entity = await native.get_input_entity(candidate)
            except Exception:
                logger.debug("Managed bot entity lookup failed", exc_info=True)
                continue
            if isinstance(entity, types.InputPeerUser) and entity.user_id == bot_id:
                return types.InputUser(user_id=bot_id, access_hash=entity.access_hash)
            if isinstance(entity, types.InputUser) and entity.user_id == bot_id:
                return entity
        # The manager relationship may let Telegram resolve the bare id.
        return types.InputUser(user_id=bot_id, access_hash=0)

    async def _promote_via_bot_api(self, bot_id: int) -> None:
        """Promote through the official Bot API, by numeric ids only.

        MTProto EditAdmin needs a real access_hash for the brand-new bot,
        which the manager may not have; promoteChatMember does not.
        """
        token = self.settings.main_bot_token_value
        if not token:
            raise _BotApiProblem("main bot token is not configured")
        payload = {
            "chat_id": self.settings.storage_channel,
            "user_id": bot_id,
            "can_post_messages": True,
            "can_edit_messages": True,
            "can_delete_messages": True,
        }
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            ) as session, session.post(
                f"https://api.telegram.org/bot{token}/promoteChatMember",
                json=payload,
            ) as response:
                data = await response.json(content_type=None)
        except Exception as error:
            # Never log the exception text: it can embed the request URL,
            # which contains the main bot token.
            raise _BotApiProblem(type(error).__name__) from None
        if not isinstance(data, dict) or not data.get("ok"):
            description = ""
            if isinstance(data, dict):
                description = str(data.get("description") or "")
            raise _BotApiProblem(description or "promoteChatMember failed")

    async def _promote_storage_bot(
        self, native: Any, input_user: Any, bot_id: int
    ) -> None:
        channel = self.settings.storage_channel
        try:
            peer = await native.get_input_entity(channel)
            result = await native(
                functions.channels.GetFullChannelRequest(utils.get_input_channel(peer))
            )
        except Exception as error:
            logger.warning(
                "Storage channel lookup failed: %s: %s",
                type(error).__name__,
                error,
            )
            raise _ManagedBotProblem(
                "הבוט הראשי לא מצליח לגשת לערוץ האחסון. ודא שהוא מנהל בערוץ "
                "עם הרשאת הוספת מנהלים, ונסה ליצור בוט חדש."
            ) from None
        chat = next(
            (
                item
                for item in getattr(result, "chats", [])
                if utils.get_peer_id(item) == channel
            ),
            None,
        )
        rights = getattr(chat, "admin_rights", None)
        if not getattr(chat, "creator", False) and not getattr(
            rights, "add_admins", False
        ):
            raise _ManagedBotProblem(
                "לבוט הראשי חסרה הרשאת הוספת מנהלים בערוץ האחסון. "
                "הוסף אותו כמנהל בערוץ עם ההרשאה הזו ונסה ליצור בוט חדש. "
                "הבוט לא נשמר."
            )
        reasons: list[str] = []
        try:
            await self._bot_api_promote(bot_id)
            return
        except Exception as error:
            reasons.append(str(error))
            logger.warning(
                "Bot API promotion of managed storage bot failed: %s: %s",
                type(error).__name__,
                error,
            )
        try:
            await native(
                functions.channels.EditAdminRequest(
                    channel=utils.get_input_channel(peer),
                    user_id=input_user,
                    admin_rights=types.ChatAdminRights(
                        post_messages=True,
                        edit_messages=True,
                        delete_messages=True,
                    ),
                    rank="TGDrive",
                )
            )
            return
        except RPCError as error:
            reasons.append(str(error))
            logger.warning(
                "MTProto promotion of managed storage bot failed: %s: %s",
                type(error).__name__,
                error,
            )
        joined = " ".join(reasons).lower()
        if any(
            marker in joined
            for marker in (
                "not enough rights",
                "chat_admin_required",
                "right_forbidden",
                "admin rights",
            )
        ) and "user" not in joined:
            raise _ManagedBotProblem(
                "לבוט הראשי חסרה הרשאת הוספת מנהלים בערוץ האחסון. "
                "הוסף אותו כמנהל בערוץ עם ההרשאה הזו ונסה ליצור בוט חדש. "
                "הבוט לא נשמר."
            )
        raise _ManagedBotProblem(
            "הוספת הבוט לערוץ האחסון נכשלה, והבוט לא נשמר. נסה ליצור בוט חדש."
        )

    async def _folder_query(self, _client: Client, message: Message) -> None:
        await message.reply_text(
            "Send or forward a file to save it. "
            "Use /set_folder to change its destination on the website.",
            reply_markup=self._menu(),
        )

    async def _current_folder(self, _client: Client, message: Message) -> None:
        value = await self.folder_settings.snapshot()
        await message.reply_text(
            f"Saving new files to: {value['folder_label']}\n\n"
            "Use /set_folder to change it on the website.",
            reply_markup=self._menu(),
        )

    async def _feedback(
        self, message: Message, status: Message | None, text: str
    ) -> None:
        if status is not None:
            try:
                await status.edit_text(text)
                return
            except Exception:
                logger.warning("Could not update bot upload feedback", exc_info=True)
        await message.reply_text(text, reply_markup=self._menu())

    async def _file(self, _client: Client, message: Message) -> None:
        self.active_imports += 1
        try:
            await self._import_file(_client, message)
        finally:
            self.active_imports -= 1

    async def _import_file(self, _client: Client, message: Message) -> None:
        source_chat = getattr(
            getattr(message, "native", None), "chat_id", message.from_user.id
        )
        bot_id = self.settings.main_bot_token_value.split(":", 1)[0]
        operation_id = hashlib.sha256(
            f"bot:{bot_id}:{source_chat}:{message.id}".encode()
        ).hexdigest()
        legacy_operation_id = hashlib.sha256(
            f"bot:{source_chat}:{message.id}".encode()
        ).hexdigest()
        copied: Message | None = None
        status: Message | None = None
        metadata_started = False
        try:
            if self.before_write is not None:
                check = self.before_write()
                if inspect.isawaitable(check):
                    await check
            path, folder_name = await self.folder_settings.destination()
            status = await message.reply_text(
                f"Saving your file to: {folder_name}…",
                reply_markup=self._menu(),
            )
            copied = await message.copy(
                self.settings.storage_channel,
                disable_notification=True,
            )
            media = self._media(copied)
            if media is None:
                raise RuntimeError("copied message contains no media")
            filename = self._media_name(media, copied)
            if await asyncio.to_thread(
                self.store.has_file_operation,
                legacy_operation_id,
                message_id=copied.id,
            ):
                operation_id = legacy_operation_id
            if self.before_write is not None:
                check = self.before_write()
                if inspect.isawaitable(check):
                    await check
            metadata_started = True
            item = await asyncio.to_thread(
                self.store.add_file,
                path,
                filename,
                copied.id,
                getattr(media, "file_size", 0) or 0,
                operation_id=operation_id,
                keep_both=True,
            )
        except Exception as error:
            rolled_back = copied is None
            # A failed acknowledgement can follow a successful catalog commit.
            if copied is not None and not metadata_started:
                try:
                    if self.before_delete is not None:
                        await self.before_delete()
                    if not (
                        await asyncio.to_thread(
                            self.store.has_file_operation, operation_id
                        )
                        or await asyncio.to_thread(
                            self.store.has_file_operation, legacy_operation_id
                        )
                    ):
                        await self.client.delete_messages(
                            self.settings.storage_channel, copied.id
                        )
                        rolled_back = True
                except Exception:
                    logger.exception("Failed to roll back copied bot-mode media")
            logger.exception("Bot-mode upload failed")
            if not rolled_back:
                text = (
                    "Upload could not be confirmed. Check your drive in TGDrive "
                    "before sending this file again."
                )
            elif isinstance(error, SettingsProblem):
                text = (
                    f"Upload paused. {error}\n"
                    "Open TGDrive to resolve this, then resend."
                )
            elif isinstance(error, BackupError):
                text = (
                    "Upload paused while drive protection needs attention. "
                    "Open TGDrive → Storage & Backups, then send this file again."
                )
            elif isinstance(error, FloodWaitError):
                text = (
                    f"Telegram needs a pause. Wait {max(1, error.seconds)} seconds, "
                    "then send this file again."
                )
            elif isinstance(error, ChatForwardsRestrictedError):
                text = (
                    "This chat protects its files from copying. "
                    "If you have the original file, send it here as a new attachment."
                )
            else:
                text = (
                    "Upload failed. Try sending this file again. "
                    "If it keeps failing, check Telegram connections in TGDrive."
                )
            await self._feedback(message, status, text)
            return
        await self._feedback(
            message,
            status,
            f"Uploaded {item['name']}\nSaved to: {folder_name}\n\n"
            "Send another file to save it here, or use /set_folder.",
        )

    @staticmethod
    def _media(message: Message) -> Any | None:
        for attribute in _MEDIA_ATTRIBUTES:
            media = getattr(message, attribute, None)
            if media is not None:
                return media
        return None

    @staticmethod
    def _media_name(media: Any, message: Message) -> str:
        explicit = getattr(media, "file_name", None)
        if explicit:
            return safe_name(explicit)
        kind = getattr(getattr(message, "media", None), "value", "file")
        timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        extensions = {
            "photo": ".jpg",
            "voice": ".ogg",
            "video": ".mp4",
            "video_note": ".mp4",
            "animation": ".mp4",
            "sticker": ".webp",
        }
        return f"{kind}-{timestamp}-{message.id}{extensions.get(kind, '')}"
