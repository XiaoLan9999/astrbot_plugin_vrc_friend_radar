"""Offline tests for the VRChat status monitor and its AstrBot entry points."""
from __future__ import annotations

import importlib.util
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core import official_status
from core.config import PluginConfig
from core.official_status import OfficialStatusService, OfficialStatusSnapshot


def load_handlers(send):
    def decorator(*args, **kwargs):
        return lambda func: func

    filters = SimpleNamespace(
        permission_type=decorator, command=decorator,
        PermissionType=SimpleNamespace(ADMIN="admin"),
    )
    modules = {
        "astrbot.api": SimpleNamespace(logger=logging.getLogger("status-test")),
        "astrbot.api.event": SimpleNamespace(filter=filters),
        "astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event": SimpleNamespace(
            AiocqhttpMessageEvent=object,
        ),
        "astrbot.core.message.components": SimpleNamespace(Plain=str),
        "astrbot.core.message.message_event_result": SimpleNamespace(MessageChain=list),
        "astrbot.core.star.star_tools": SimpleNamespace(
            StarTools=SimpleNamespace(send_message_by_id=send),
        ),
        "radar.core.official_status": official_status,
    }
    with patch.dict(sys.modules, modules):
        from core.event_dispatch import EventDispatchMixin
        path = Path(__file__).resolve().parents[1] / "commands" / "official_status_commands.py"
        spec = importlib.util.spec_from_file_location("radar.commands.official_status_commands", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    class Handlers(EventDispatchMixin, module.OfficialStatusCommandsMixin):
        pass

    return Handlers()


class OfficialStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = PluginConfig({
            "vrchat_contact_info": "test@example.invalid",
            "official_status_notify_group_ids": ["a", "b"],
        }, None)
        self.repo = Mock()
        self.repo.get_official_status_notify_groups.return_value = ["a", "b"]
        self.service = OfficialStatusService(self.cfg, self.repo)
        self.service.fetch_once = AsyncMock(return_value=OfficialStatusSnapshot(indicator="major"))
        self.send = AsyncMock(return_value=None)
        self.handlers = load_handlers(self.send)
        self.handlers.official_status = self.service
        self.service.set_change_callback(self.handlers._handle_official_status_change)

    def groups(self):
        return [call.kwargs["id"] for call in self.send.await_args_list]

    async def test_retry_only_failed_group_then_stop(self):
        self.send.side_effect = [None, RuntimeError("offline"), None]
        for _ in range(3):
            await self.service.check_once()
        self.assertEqual(self.groups(), ["a", "b", "b"])

    async def test_negative_receipt_is_retried_at_most_twice(self):
        self.send.side_effect = [False, None, False, False]
        for _ in range(6):
            await self.service.check_once()
        self.assertEqual(self.groups(), ["a", "b", "a", "a"])

    async def test_unsubscribed_group_no_longer_receives_retries(self):
        self.send.side_effect = [None, RuntimeError("offline")]
        await self.service.check_once()
        self.repo.get_official_status_notify_groups.return_value = ["a"]
        await self.service.check_once()
        self.assertEqual(self.groups(), ["a", "b"])

    async def test_recovery_replaces_old_pending_alert(self):
        self.send.side_effect = [None, RuntimeError("offline"), None, None]
        await self.service.check_once()
        self.service.fetch_once.return_value = OfficialStatusSnapshot(indicator="none")
        await self.service.check_once()
        await self.service.check_once()
        self.assertEqual(self.groups(), ["a", "b", "a", "b"])
        self.assertIn("正常", self.send.await_args_list[-1].kwargs["message_chain"][0])

    async def test_silent_check_does_not_deliver_or_consume_retry(self):
        self.send.side_effect = [False, None, None]
        await self.service.check_once()
        await self.service.check_once(allow_notify=False)
        self.assertEqual(self.groups(), ["a", "b"])
        await self.service.check_once()
        self.assertEqual(self.groups(), ["a", "b", "a"])

    async def test_command_unsubscribe_during_delivery_skips_removed_group(self):
        async def unsubscribe(**kwargs):
            self.repo.remove_official_status_notify_group.return_value = ["a"]
            self.service.remove_notify_group("b")

        self.send.side_effect = unsubscribe
        await self.service.check_once()
        self.assertEqual(self.groups(), ["a"])

    async def test_manual_query_does_not_echo_proxy_parse_error(self):
        event = SimpleNamespace(plain_result=str)
        self.service.fetch_once.side_effect = ValueError("Invalid proxy http://proxy.invalid")
        for cached in (None, OfficialStatusSnapshot(indicator="minor")):
            self.service._last_snapshot = cached
            replies = [text async for text in self.handlers.official_status_query(event)]
            self.assertIn("失败", replies[0])
            self.assertNotIn("proxy.invalid", replies[0])
            if cached:
                self.assertIn("缓存", replies[0])

    async def test_summary_command_exposes_only_proxy_mode(self):
        event = SimpleNamespace(plain_result=str)
        proxy_url = "http://proxy-user:example-pass@proxy.invalid:8080/path?query=private"
        for url, trust_env, mode in (
            (proxy_url, True, "显式代理"), ("", True, "环境变量代理"), ("", False, "直连"),
        ):
            self.cfg.official_status_proxy_url = url
            self.cfg.official_status_trust_env_proxy = trust_env
            self.service._last_error = f"Invalid proxy {proxy_url}"
            replies = [text async for text in self.handlers.show_official_status_groups(event)]
            self.assertEqual(len(replies), 1)
            self.assertIn(f"代理模式：{mode}", replies[0])
            for value in ("proxy-user", "example-pass", "proxy.invalid", "query=private"):
                self.assertNotIn(value, replies[0])
