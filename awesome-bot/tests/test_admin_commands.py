"""Administrator commands remain gated after command matching."""

import importlib
import sys
from pathlib import Path
from types import ModuleType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from nonebot.adapters.onebot.v11 import PrivateMessageEvent

PACKAGE = "_xiaoli_admin_test"
package = ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).resolve().parents[1] / "awesome_bot/plugins/ai_agent")
]
matcher = Mock()
matcher.handle.return_value = lambda handler: handler
with (
    patch.dict(sys.modules, {PACKAGE: package}),
    patch("nonebot.get_plugin_config", side_effect=lambda model: model()),
    patch("nonebot.on_command", return_value=matcher) as register,
):
    admin = importlib.import_module(f"{PACKAGE}.admin")
    registrations = tuple(register.call_args_list)


class AdminCommandTests(IsolatedAsyncioTestCase):
    async def test_denied_command_cannot_read_or_change_personality(self) -> None:
        event = PrivateMessageEvent.model_construct(self_id=123, user_id=555)
        with (
            patch.object(admin, "is_admin_private", return_value=False),
            patch.object(admin, "load_personality", new_callable=AsyncMock) as load,
        ):
            result = await admin.run_admin_command(event, "重置风格")
        self.assertIn("仅供管理员", result)
        load.assert_not_awaited()
        self.assertTrue(all("rule" not in call.kwargs for call in registrations))

    async def test_administrator_cannot_mutate_fixed_personality(self) -> None:
        event = PrivateMessageEvent.model_construct(self_id=123, user_id=555)
        with patch.object(admin, "is_admin_private", return_value=True):
            result = await admin.run_admin_command(event, "重置风格")
        self.assertIn("不会因聊天改变", result)

    async def test_status_shows_whether_focus_is_scheduled_today(self) -> None:
        event = PrivateMessageEvent.model_construct(self_id=123, user_id=555)
        with (
            patch.object(admin, "is_admin_private", return_value=True),
            patch.object(admin.persona_config, "muse_auto_life_enabled", new=True),
            patch.object(admin, "focus_window", return_value=None),
        ):
            result = await admin.run_admin_command(event, "状态")
        self.assertIn("今天没有专注时段", result)
