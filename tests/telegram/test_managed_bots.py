from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse

import pytest
from telethon import functions, types

from tgdrive.core.config import Settings
from tgdrive.settings.managed_settings import SettingsProblem
from tgdrive.telegram.bot_mode import BotMode
from tgdrive.telegram.clients import Client
from tgdrive.telegram.managed_bots import (
    creation_link,
    parse_bot_count,
    suggested_username,
    valid_bot_username,
)

CHANNEL = -1001234567890
ADMIN = 1


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        MONGODB_URI="mongodb://synthetic.invalid",
        API_ID=12345,
        API_HASH="a" * 32,
        BOT_TOKENS="123456:" + "x" * 30,
        MAIN_BOT_TOKEN="123456:" + "x" * 30,
        STORAGE_CHANNEL=CHANNEL,
        ADMIN_PASSWORD="correct horse battery staple",
        SESSION_SECRET="s" * 48,
        TELEGRAM_ADMIN_IDS=str(ADMIN),
        DATA_DIR=tmp_path / "data",
        CACHE_DIR=tmp_path / "cache",
    )


class FakeNative:
    def __init__(
        self, *, add_admins: bool = True, edit_admin_error: Exception | None = None
    ) -> None:
        self.add_admins = add_admins
        self.edit_admin_error = edit_admin_error
        self.requests: list[Any] = []
        self.sent: list[tuple[int, str]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=123456, username="tgdrive_manager_bot", bot=True)

    async def get_input_entity(self, entity: Any) -> Any:
        if entity == CHANNEL:
            return types.InputPeerChannel(channel_id=1234567890, access_hash=999)
        if isinstance(entity, int):
            return types.InputPeerUser(user_id=entity, access_hash=777)
        raise ValueError("unknown entity")

    async def send_message(self, user_id: int, text: str) -> None:
        self.sent.append((user_id, text))

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        if isinstance(request, functions.bots.ExportBotTokenRequest):
            assert request.revoke is False
            return SimpleNamespace(token=f"{request.bot.user_id}:" + "t" * 30)
        if isinstance(request, functions.channels.GetFullChannelRequest):
            chat = types.Channel(
                id=1234567890,
                title="Storage",
                photo=types.ChatPhotoEmpty(),
                date=None,
                broadcast=True,
                admin_rights=types.ChatAdminRights(add_admins=self.add_admins),
            )
            return SimpleNamespace(chats=[chat], full_chat=SimpleNamespace())
        if isinstance(request, functions.channels.EditAdminRequest):
            if self.edit_admin_error is not None:
                raise self.edit_admin_error
            return SimpleNamespace()
        raise AssertionError(f"unexpected request {request!r}")


class FakeMessage:
    def __init__(self, text: str, user_id: int = ADMIN) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.replies: list[tuple[str, Any]] = []

    async def reply_text(self, text: str, reply_markup: Any = None) -> None:
        self.replies.append((text, reply_markup))


def make_mode(
    tmp_path: Path,
    native: FakeNative,
    add_storage_bot: Any,
    bot_api_promote: Any = None,
) -> BotMode:
    if bot_api_promote is None:
        bot_api_promote = AsyncMock()
    mode = BotMode(
        client=SimpleNamespace(native=native),
        settings=make_settings(tmp_path),
        store=SimpleNamespace(),
        folder_settings=SimpleNamespace(
            snapshot=AsyncMock(return_value={"folder_label": "/", "settings_url": ""})
        ),
        add_storage_bot=add_storage_bot,
        bot_api_promote=bot_api_promote,
    )
    mode.bot_api_promote = bot_api_promote
    return mode


@pytest.mark.parametrize(
    "text,expected",
    [("5", 5), (" 1 ", 1), ("10", 10), ("/addbots 3", 3), ("/addbots@mybot 2", 2)],
)
def test_parse_bot_count_valid(text, expected):
    assert parse_bot_count(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "0",
        "11",
        "-1",
        "/addbots",
        "/addbots 0",
        "/addbots 11",
        "/addbots x",
        "/addbots 2 3",
    ],
)
def test_parse_bot_count_invalid(text):
    with pytest.raises(ValueError):
        parse_bot_count(text)


@pytest.mark.parametrize("text", ["", "hello", "/help", "5 bots", "3.5"])
def test_parse_bot_count_unrelated(text):
    assert parse_bot_count(text) is None


def test_suggested_usernames_and_creation_links_are_valid_and_unique():
    usernames = {suggested_username() for _ in range(50)}
    assert len(usernames) == 50
    assert all(valid_bot_username(name) for name in usernames)
    link = creation_link("manager_bot", "tgdrive_abc_bot", "TGDrive Storage 1")
    parsed = urlparse(link)
    assert parsed.path == "/newbot/manager_bot/tgdrive_abc_bot"
    assert parse_qs(parsed.query) == {"name": ["TGDrive Storage 1"]}


@pytest.mark.asyncio
async def test_add_bots_sends_creation_buttons(tmp_path):
    native = FakeNative()
    mode = make_mode(tmp_path, native, AsyncMock(return_value={"duplicate": False}))
    message = FakeMessage("3")
    await mode._add_bots(mode.client, message)
    text, buttons = message.replies[-1]
    assert "אשר" in text
    assert len(buttons) == 3
    urls = [row[0].type.url for row in buttons]
    assert all("/newbot/tgdrive_manager_bot/tgdrive_" in url for url in urls)
    assert len({urlparse(url).path for url in urls}) == 3
    assert mode._bot_batches[ADMIN].requested == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["0", "11", "/addbots x"])
async def test_add_bots_rejects_invalid_count_in_hebrew(tmp_path, text):
    native = FakeNative()
    mode = make_mode(tmp_path, native, AsyncMock())
    message = FakeMessage(text)
    await mode._add_bots(mode.client, message)
    assert "בין 1 ל־10" in message.replies[-1][0]
    assert ADMIN not in mode._bot_batches


@pytest.mark.asyncio
async def test_managed_bot_success_promotes_saves_and_reports_progress(tmp_path):
    native = FakeNative()
    saved: list[tuple[str, str]] = []

    async def add_storage_bot(label: str, token: str) -> dict:
        saved.append((label, token))
        return {"duplicate": False, "restart_required": True}

    mode = make_mode(tmp_path, native, add_storage_bot)
    await mode._add_bots(mode.client, FakeMessage("/addbots 2"))
    for bot_id in (900001, 900002):
        await mode._managed_bot(
            mode.client,
            types.UpdateManagedBot(user_id=ADMIN, bot_id=bot_id, qts=1),
        )
    exports = [
        r
        for r in native.requests
        if isinstance(r, functions.bots.ExportBotTokenRequest)
    ]
    promotions = [
        r for r in native.requests if isinstance(r, functions.channels.EditAdminRequest)
    ]
    assert [r.bot.user_id for r in exports] == [900001, 900002]
    assert promotions == []
    assert [call.args[0] for call in mode.bot_api_promote.await_args_list] == [
        900001,
        900002,
    ]
    assert [token.split(":", 1)[0] for _label, token in saved] == ["900001", "900002"]
    assert "(1/2)" in native.sent[0][1]
    assert "(2/2)" in native.sent[1][1]
    assert "סיום: 2 הוגדרו, 0 נכשלו" in native.sent[1][1]
    assert all(token not in text for _uid, text in native.sent for _l, token in saved)
    assert ADMIN not in mode._bot_batches
    # A replayed update is ignored.
    await mode._managed_bot(
        mode.client, types.UpdateManagedBot(user_id=ADMIN, bot_id=900001, qts=2)
    )
    assert len(saved) == 2


@pytest.mark.asyncio
async def test_managed_bot_from_unauthorized_owner_is_fully_ignored(tmp_path):
    native = FakeNative()
    add_storage_bot = AsyncMock(return_value={"duplicate": False})
    mode = make_mode(tmp_path, native, add_storage_bot)
    await mode._managed_bot(
        mode.client, types.UpdateManagedBot(user_id=999, bot_id=900003, qts=1)
    )
    assert native.requests == []
    assert native.sent == []
    add_storage_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_managed_bot_without_add_admins_right_is_not_saved(tmp_path):
    native = FakeNative(add_admins=False)
    add_storage_bot = AsyncMock(return_value={"duplicate": False})
    mode = make_mode(tmp_path, native, add_storage_bot)
    await mode._add_bots(mode.client, FakeMessage("1"))
    await mode._managed_bot(
        mode.client, types.UpdateManagedBot(user_id=ADMIN, bot_id=900004, qts=1)
    )
    assert not any(
        isinstance(r, functions.channels.EditAdminRequest) for r in native.requests
    )
    add_storage_bot.assert_not_awaited()
    assert "הוספת מנהלים" in native.sent[-1][1]
    assert "לא נשמר" in native.sent[-1][1]


@pytest.mark.asyncio
async def test_managed_bot_duplicate_and_one_failure_do_not_block_batch(tmp_path):
    native = FakeNative()
    calls = 0

    async def add_storage_bot(_label: str, _token: str) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SettingsProblem("busy", code="SETTINGS_BUSY", status=409)
        return {"duplicate": True, "restart_required": True}

    mode = make_mode(tmp_path, native, add_storage_bot)
    await mode._add_bots(mode.client, FakeMessage("2"))
    for bot_id in (900005, 900006):
        await mode._managed_bot(
            mode.client,
            types.UpdateManagedBot(user_id=ADMIN, bot_id=bot_id, qts=1),
        )
    assert calls == 2
    assert "כבר מוגדר" in native.sent[-1][1]
    assert "סיום: 1 הוגדרו, 1 נכשלו" in native.sent[-1][1]


@pytest.mark.asyncio
async def test_dispatch_admin_gate_and_managed_bot_handler():
    native = SimpleNamespace(add_event_handler=Mock())
    client = Client.__new__(Client)
    client.native = native
    handlers = {
        name: AsyncMock()
        for name in (
            "_help",
            "_set_folder",
            "_current_folder",
            "_cancel",
            "_folder_query",
            "_file",
            "_add_bots",
            "_managed_bot",
        )
    }
    mode = SimpleNamespace(
        settings=SimpleNamespace(telegram_admin_ids=(ADMIN,)), **handlers
    )
    client.register_bot(mode)
    assert native.add_event_handler.call_count == 2
    dispatch = native.add_event_handler.call_args_list[0].args[0]
    managed = native.add_event_handler.call_args_list[1].args[0]

    def event(text: str, *, private: bool = True, sender: int = ADMIN) -> Any:
        return SimpleNamespace(
            is_private=private,
            sender_id=sender,
            message=SimpleNamespace(
                id=1,
                chat_id=ADMIN,
                sender_id=sender,
                raw_text=text,
                photo=None,
                file=None,
            ),
        )

    await dispatch(event("5"))
    await dispatch(event("/addbots 2"))
    assert handlers["_add_bots"].await_count == 2
    await dispatch(event("5", sender=999))
    await dispatch(event("5", private=False))
    assert handlers["_add_bots"].await_count == 2
    update = types.UpdateManagedBot(user_id=ADMIN, bot_id=900007, qts=1)
    await managed(update)
    handlers["_managed_bot"].assert_awaited_once()


@pytest.mark.asyncio
async def test_bot_api_promotion_failure_falls_back_to_mtproto(tmp_path, caplog):
    from tgdrive.telegram.bot_mode import _BotApiProblem

    native = FakeNative()
    add_storage_bot = AsyncMock(return_value={"duplicate": False})
    mode = make_mode(
        tmp_path,
        native,
        add_storage_bot,
        bot_api_promote=AsyncMock(
            side_effect=_BotApiProblem("Bad Request: chat not found")
        ),
    )
    await mode._add_bots(mode.client, FakeMessage("1"))
    with caplog.at_level("WARNING"):
        await mode._managed_bot(
            mode.client, types.UpdateManagedBot(user_id=ADMIN, bot_id=900008, qts=1)
        )
    promotions = [
        r for r in native.requests if isinstance(r, functions.channels.EditAdminRequest)
    ]
    assert [r.user_id.user_id for r in promotions] == [900008]
    rights = promotions[0].admin_rights
    assert rights.post_messages and rights.edit_messages and rights.delete_messages
    add_storage_bot.assert_awaited_once()
    assert "chat not found" in caplog.text
    assert "נוסף לערוץ האחסון ונשמר" in native.sent[-1][1]


@pytest.mark.asyncio
async def test_double_promotion_failure_logs_and_skips_restart_note(tmp_path, caplog):
    from telethon.errors import RPCError

    from tgdrive.telegram.bot_mode import _BotApiProblem

    native = FakeNative(edit_admin_error=RPCError(None, "USER_ID_INVALID", 400))
    add_storage_bot = AsyncMock(return_value={"duplicate": False})
    mode = make_mode(
        tmp_path,
        native,
        add_storage_bot,
        bot_api_promote=AsyncMock(
            side_effect=_BotApiProblem("Bad Request: user not found")
        ),
    )
    await mode._add_bots(mode.client, FakeMessage("1"))
    with caplog.at_level("WARNING"):
        await mode._managed_bot(
            mode.client, types.UpdateManagedBot(user_id=ADMIN, bot_id=900009, qts=1)
        )
    add_storage_bot.assert_not_awaited()
    assert "user not found" in caplog.text
    assert "USER_ID_INVALID" in caplog.text
    assert "הוספת הבוט לערוץ האחסון נכשלה" in native.sent[-1][1]
    assert "סיום: 0 הוגדרו, 1 נכשלו" in native.sent[-1][1]
    assert "הפעל מחדש" not in native.sent[-1][1]


@pytest.mark.asyncio
async def test_promotion_rights_failure_explains_permission_in_hebrew(tmp_path):
    from telethon.errors import RPCError

    from tgdrive.telegram.bot_mode import _BotApiProblem

    native = FakeNative(edit_admin_error=RPCError(None, "RIGHT_FORBIDDEN", 403))
    mode = make_mode(
        tmp_path,
        native,
        AsyncMock(return_value={"duplicate": False}),
        bot_api_promote=AsyncMock(
            side_effect=_BotApiProblem(
                "Bad Request: not enough rights to promote chat member"
            )
        ),
    )
    await mode._add_bots(mode.client, FakeMessage("1"))
    await mode._managed_bot(
        mode.client, types.UpdateManagedBot(user_id=ADMIN, bot_id=900010, qts=1)
    )
    assert "הוספת מנהלים" in native.sent[-1][1]
    assert "לא נשמר" in native.sent[-1][1]
