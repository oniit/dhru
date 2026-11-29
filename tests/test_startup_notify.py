from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main as bot_main
from bot import settings


def _make_mock_app() -> MagicMock:
    app = MagicMock()
    db = MagicMock()
    conn = MagicMock()
    db.connect = AsyncMock(return_value=conn)
    app.bot_data = {"db": db}
    app.bot = MagicMock()
    app.bot.send_message = AsyncMock()
    app.bot.edit_message_text = AsyncMock()
    return app


class TestStartupOwnerNotification(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()

    async def test_startup_without_restart_json_notifies_owner(self) -> None:
        app = _make_mock_app()
        with (
            patch.object(settings, "OWNER_ID", 99999),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.edit_message_text.assert_not_awaited()
        app.bot.send_message.assert_awaited_once()
        kwargs = app.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 99999)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIn("Bot aktif", kwargs["text"])
        self.assertIn("startup / restart sistem", kwargs["text"])

    async def test_reload_in_owner_pm_edits_without_duplicate_dm(self) -> None:
        with open(".restart.json", "w") as f:
            json.dump({"chat_id": 99999, "message_id": 777}, f)

        app = _make_mock_app()
        with (
            patch.object(settings, "OWNER_ID", 99999),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.edit_message_text.assert_awaited_once_with(
            "✅ <b>Bot siap digunakan!</b>",
            chat_id=99999,
            message_id=777,
            parse_mode="HTML",
        )
        app.bot.send_message.assert_not_awaited()
        self.assertFalse(os.path.exists(".restart.json"))

    async def test_reload_in_group_edits_group_and_notifies_owner_pm(self) -> None:
        with open(".restart.json", "w") as f:
            json.dump({"chat_id": -100123456, "message_id": 888}, f)

        app = _make_mock_app()
        with (
            patch.object(settings, "OWNER_ID", 99999),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.edit_message_text.assert_awaited_once_with(
            "✅ <b>Bot siap digunakan!</b>",
            chat_id=-100123456,
            message_id=888,
            parse_mode="HTML",
        )
        app.bot.send_message.assert_awaited_once()
        kwargs = app.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 99999)
        self.assertIn("command /reload", kwargs["text"])
        self.assertFalse(os.path.exists(".restart.json"))

    async def test_reload_edit_failure_falls_back_to_owner_dm(self) -> None:
        with open(".restart.json", "w") as f:
            json.dump({"chat_id": 99999, "message_id": 777}, f)

        app = _make_mock_app()
        app.bot.edit_message_text = AsyncMock(side_effect=RuntimeError("Message gone"))
        with (
            patch.object(settings, "OWNER_ID", 99999),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.send_message.assert_awaited_once()
        kwargs = app.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 99999)
        self.assertIn("command /reload", kwargs["text"])
        self.assertFalse(os.path.exists(".restart.json"))

    async def test_zero_owner_id_skips_notification(self) -> None:
        app = _make_mock_app()
        with (
            patch.object(settings, "OWNER_ID", 0),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.send_message.assert_not_awaited()

    async def test_send_message_failure_does_not_crash_startup(self) -> None:
        app = _make_mock_app()
        app.bot.send_message = AsyncMock(side_effect=RuntimeError("Forbidden"))
        with (
            patch.object(settings, "OWNER_ID", 99999),
            patch("main.sync_roles_from_env", new=AsyncMock()),
        ):
            await bot_main.post_init(app)

        app.bot.send_message.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
