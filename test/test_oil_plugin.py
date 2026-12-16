"""油价插件自动化测试（astrbot_plugin_oil_price v1.3.1）。

运行方式（容器内）：
    cd /AstrBot/data/plugins && python3 -m unittest astrbot_plugin_oil_price.tests.test_oil_plugin -v

本地（无容器，Windows 开发机）：python test/run_local.py
（用 test/_local 的最小 astrbot 桩满足 import 面，逻辑为真实实现）

隔离策略：
    - 全部读写走测试临时目录，不触碰真实配置/历史/配额；
    - ShowAPI 请求默认全部 mock（OIL_LIVE=1 时额外执行真实冒烟，消耗 1 次配额）；
    - 推送目标使用 MockContext，不发送真实 QQ 消息。
"""

import asyncio
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# 容器内真实路径仅作「追加」而非置顶：本地/临时目录运行测试套件时，
# 优先解析当前仓库副本，避免被 /AstrBot/data/plugins 下的旧版插件抢先
PLUGINS_DIR = "/AstrBot/data/plugins"
if PLUGINS_DIR not in sys.path:
    sys.path.append(PLUGINS_DIR)

TEST_ROOT = "/tmp/oil_plugin_test"

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot_plugin_oil_price import main as plugin_main
from astrbot_plugin_oil_price.config import Prefs
from astrbot_plugin_oil_price.modules import (
    charts,
    datasource,
    feishu,
    genservice,
    netguard,
    pushtarget,
    reporting,
)
from astrbot_plugin_oil_price.modules.constants import PROVINCES
from astrbot_plugin_oil_price.modules.storage import Store

# ======================= 测试基础设施 =======================


class MockProvider:
    """模拟 bot 已配置的模型提供者（插件已不再用它找生图端点，仅保留兼容）。"""

    def __init__(self, api_base="https://example.invalid/api/v4"):
        self.provider_config = {"key": ["test-img-key"], "api_base": api_base}


class FakePluginServiceError(RuntimeError):
    """模拟对方服务的 PluginServiceError：带稳定错误码 code。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class FakeStarMeta:
    """模拟 AstrBot 的 StarMetadata（name / activated / star_cls）。"""

    def __init__(self, name: str, star_cls, activated: bool = True):
        self.name = name
        self.star_cls = star_cls
        self.activated = activated


class FakeStarCls:
    """模拟对方插件类：get_service(api_version=1) 返回假服务实例。"""

    def __init__(self, service):
        self.service = service
        self.api_versions = []

    def get_service(self, api_version: int = 1):
        self.api_versions.append(api_version)
        return self.service


class FakeServiceRegistry:
    """模拟 AstrBot 的 context.service（v4.2.0+ 的 require / probe）。"""

    def __init__(self, service=None):
        self._service = service
        self.required = []

    def probe(self, provider, service_id):
        return self._service is not None

    async def require(self, provider, service_id, *, timeout=5):
        if self._service is None:
            raise RuntimeError("service unavailable")
        self.required.append((provider, service_id))
        return self._service


class FakeImageService:
    """外部生图插件 API v1 的假实现。

    可编排的行为（mode）：
      ok              成功，image_paths 给出本地源图
      failed          任务失败（status=failed）
      partial_success 部分成功（status=partial_success，仍带图）
      url_only        只有 image_urls（走下载兜底）
      not_ready       首次 submit 抛 not_ready，wait_ready 后重试成功
      error           submit 直接抛指定错误码（queue_full 等）
      timeout         wait_task 超时（抛 TimeoutError）
    """

    def __init__(
        self,
        mode: str = "ok",
        src_image: str = None,
        image_url: str = None,
        error_code: str = "",
        error_message: str = "",
        task_id: str = "task-1",
    ):
        self.mode = mode
        self.src_image = src_image if src_image is not None else _fake_src_png()
        self.image_url = image_url
        self.error_code = error_code
        self.error_message = error_message
        self.task_id = task_id
        self.submits = []  # submit 的入参记录
        self.cancelled = []  # 被取消的 task_id
        self.ready_calls = 0
        self.closed = False
        self._submit_count = 0

    # ---------- 服务接口 ----------

    def get_status(self) -> dict:
        return {
            "protocol_version": 1,
            "status": "ready",
            "accepting_tasks": True,
            "active_tasks": 0,
            "queued_tasks": 0,
        }

    async def wait_ready(self, timeout: float = None):
        self.ready_calls += 1
        return True

    def capabilities(self) -> dict:
        return {
            "api_version": 1,
            "features": ["image_generation"],
            "max_images_per_task": 4,
            "providers": [{"name": "gemini", "capabilities": ["image_generation"]}],
        }

    async def submit(self, **kwargs) -> dict:
        self.submits.append(kwargs)
        self._submit_count += 1
        if self.mode == "error":
            raise FakePluginServiceError(self.error_code, self.error_message)
        if self.mode == "not_ready" and self._submit_count == 1:
            raise FakePluginServiceError("not_ready", "服务初始化中")
        return {
            "task_id": self.task_id,
            "status": "queued",
            "instance_id": "fake-instance",
        }

    async def get_task(self, task_id: str, *, plugin_id: str) -> dict:
        return self._record()

    async def wait_task(
        self, task_id: str, *, plugin_id: str, timeout: float = None
    ) -> dict:
        if self.mode == "timeout":
            raise TimeoutError("等待生图任务超时")
        return self._record()

    async def cancel_task(self, task_id: str, *, plugin_id: str):
        self.cancelled.append(task_id)

    async def remove_callback(self, task_id: str, *, plugin_id: str):
        return None

    async def close(self):
        self.closed = True

    # ---------- 内部 ----------

    def _record(self) -> dict:
        record = {
            "task_id": self.task_id,
            "plugin_id": genservice.PLUGIN_ID,
            "status": "succeeded",
            "requested_images": 1,
            "generated_images": 1,
            "image_paths": [],
            "image_urls": [],
            "stats": {"provider": "gemini", "model": "gemini-3-pro"},
        }
        if self.mode == "failed":
            record["status"] = "failed"
            record["generated_images"] = 0
            record["error"] = "生成失败：上游返回空结果"
            return record
        if self.mode == "partial_success":
            record["status"] = "partial_success"
            record["image_paths"] = [self.src_image]
            return record
        if self.mode == "url_only":
            record["image_urls"] = [self.image_url]
            return record
        record["image_paths"] = [self.src_image]
        return record


class MockPlatform:
    """模拟已装载的平台实例（只需 meta().id / config["id"] 两个取 id 的入口）。"""

    def __init__(self, pid: str):
        self.config = {"id": pid}

    def meta(self):
        class _Meta:
            id = self.config["id"]

        return _Meta()


class MockPlatformManager:
    def __init__(self, ids):
        self._insts = [MockPlatform(i) for i in ids]

    def get_insts(self):
        return list(self._insts)


class MockContext:
    def __init__(
        self,
        gen_service=None,
        gen_installed: bool = True,
        gen_activated: bool = True,
        platform_ids=None,
    ):
        self.apis = []
        self.sent_messages = []
        self.gen_installed = gen_installed
        self.gen_activated = gen_activated
        self.star_cls = FakeStarCls(gen_service) if gen_service is not None else None
        # 未传 platform_ids 时不挂 platform_manager：模拟"取不到平台集合"，
        # 会话列表按原行为不过滤
        if platform_ids is not None:
            self.platform_manager = MockPlatformManager(platform_ids)

    def register_web_api(self, route, handler, methods, desc):
        self.apis.append((route, tuple(methods), desc))

    async def send_message(self, umo, mc):
        self.sent_messages.append((umo, mc))

    def get_using_provider(self):
        return MockProvider()

    def get_all_providers(self):
        return [MockProvider()]

    # ---------- 生图插件注册表（对方插件 astrbot_plugin_gemini_image_generation） ----------

    def get_registered_star(self, name: str):
        if not self.gen_installed or name != genservice.TARGET_PLUGIN:
            return None
        return FakeStarMeta(name, self.star_cls, activated=self.gen_activated)

    def get_all_stars(self):
        if not self.gen_installed:
            return []
        return [
            FakeStarMeta(
                genservice.TARGET_PLUGIN, self.star_cls, activated=self.gen_activated
            )
        ]


class MockEvent:
    def __init__(self, sender="tester", umo="default:GroupMessage:10001", message_str=""):
        self.sender = sender
        self.unified_msg_origin = umo
        self.message_str = message_str
        self.sent = []

    def get_sender_id(self):
        return self.sender

    def plain_result(self, text):
        return {"type": "plain", "text": text}

    def chain_result(self, parts):
        return {"type": "chain", "parts": parts}

    async def send(self, msg):
        self.sent.append(msg)


class FakeConfig(dict):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.saved = 0

    def save_config(self, indent=None):
        self.saved += 1


class FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self, default=None):
        return self._payload


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def base_config(appkey="test-key-123"):
    return {
        "basic": {
            "provinces": ["江苏", "上海"],
            "push_hour": 9,
            "push_minute": 0,
            "monthly_push": True,
            "push_group_targets": [
                {"id": "10001", "frequency": "", "time": "", "limit": None}
            ],
            "push_private_targets": [],
            "user_daily_limit": 5,
            "default_fuels": ["92", "95"],
        },
        "api": {"app_key": appkey},
    }


def fake_price_data(p92=8.09, ch92=0.10, before_days_ago=1):
    """before_days_ago: 上次调价距今天数（默认 1 = 生效次日，last 口径）。"""
    return {
        "fuels": {
            "92": {"price": p92, "before": p92 - ch92, "change": ch92, "pct": 1.2},
            "95": {"price": 8.62, "before": 8.67, "change": -0.05, "pct": -0.6},
            "98": {"price": 9.98, "before": 9.98, "change": 0.0, "pct": 0.0},
            "0": {"price": 7.71, "before": 7.71, "change": None, "pct": None},
        },
        "before_change_time": (
            datetime.now().date() - timedelta(days=before_days_ago)
        ).strftime("%Y%m%d"),
        # 动态未来生效日（窗口=生效日前一天），避免跨天后倒计时文案消失导致测试脆弱
        "next_change_time": (datetime.now().date() + timedelta(days=5)).strftime("%Y%m%d"),
    }


def _fake_src_png(name: str = "source.png") -> str:
    """假生图插件产出的源图（供 genservice 复制落盘用）。"""
    path = os.path.join(TEST_ROOT, "_gensrc", name)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 2000)
    return path


async def _fake_genservice_generate(
    service=None, prompt="", *, out_dir="/tmp", name="gen.png", **kw
):
    """生图假实现：不联网，直接落一张最小 PNG。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 2000)
    return str(path)


def make_plugin(
    name="t",
    config=None,
    appkey="test-key-123",
    gen_service=None,
    gen_installed: bool = True,
):
    sub = os.path.join(TEST_ROOT, name.replace(".", "_"))
    shutil.rmtree(sub, ignore_errors=True)
    plugin_main.DATA_DIR = os.path.join(sub, "data")
    plugin_main.HISTORY_FILE = os.path.join(sub, "history.json")
    plugin_main.QUOTA_FILE = os.path.join(sub, "quota.json")
    plugin_main.EVENTS_FILE = os.path.join(sub, "events.json")
    plugin_main.SESSIONS_FILE = os.path.join(sub, "sessions.json")
    plugin_main.TMP_DIR = os.path.join(sub, "tmp")
    cfg = config if config is not None else base_config(appkey=appkey)
    if gen_service is None and gen_installed:
        gen_service = FakeImageService()
    ctx = MockContext(gen_service=gen_service, gen_installed=gen_installed)
    pl = plugin_main.OilPricePlugin(ctx, cfg)
    return pl, ctx, cfg


def fetch_with_window(days_ahead: int, p92: float = 8.09, before_days_ago: int = 1):
    """构造返回指定调价窗口天数的 fetch 假实现（矩阵/提醒用例用）。"""
    target = (datetime.now().date() + timedelta(days=days_ahead)).strftime("%Y%m%d")

    def fake(prov, key):
        d = fake_price_data(
            p92 if prov != "上海" else 8.05, before_days_ago=before_days_ago
        )
        d["next_change_time"] = target
        return d

    return fake


async def run_cmd(gen):
    out = []
    async for r in gen:
        out.append(r)
    return out


def png_ok(path_or_bytes):
    data = (
        path_or_bytes
        if isinstance(path_or_bytes, bytes)
        else open(path_or_bytes, "rb").read()
    )
    return data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) > 1000


def seed_history(store: Store, prov: str, days=5, base=8.0):
    today = datetime.now().date()
    for i in range(days):
        d = today - timedelta(days=i)
        key = d.isoformat()
        price = round(base + i * 0.01, 2)
        data = {
            "fuels": {
                "92": {
                    "price": price,
                    "change": 0.01,
                    "pct": None,
                    "before": price - 0.01,
                },
                "95": {
                    "price": price + 0.5,
                    "change": 0.0,
                    "pct": None,
                    "before": price + 0.5,
                },
            },
            "before_change_time": "",
            "next_change_time": "20261030",
        }
        store.store_prices(prov, data)
        h = store.history()
        entry = h[prov].pop(store.today(), None)
        if entry is not None:
            h[prov][key] = entry
            store._save(store.history_file, h)


# ======================= Prefs 配置校验（TC-C01~C15） =======================


class TestPrefsValidation(unittest.TestCase):
    def setUp(self):
        self.prefs = Prefs(base_config())

    def valid_payload(self):
        return {
            "provinces": ["江苏", "上海", "江苏"],
            "push_hour": 8,
            "push_minute": 30,
            "monthly_push": False,
            "push_group_targets": [
                {"id": "10001", "frequency": "", "time": "", "limit": None},
                {
                    "id": "default:GroupMessage:20002",
                    "frequency": "daily",
                    "time": "08:30",
                    "limit": 0,
                },
            ],
            "push_private_targets": [
                {"id": "123456001", "frequency": "", "time": "", "limit": 10}
            ],
            "user_daily_limit": 3,
            "default_fuels": ["92", "95", "92"],
            "app_key": "  abc123  ",
        }

    def test_c01_valid_full_payload(self):
        errs = self.prefs.apply_web_update(self.valid_payload())
        self.assertEqual(errs, [])
        b = self.prefs.config["basic"]
        self.assertEqual(b["provinces"], ["江苏", "上海"])
        self.assertEqual((b["push_hour"], b["push_minute"]), (8, 30))
        self.assertFalse(b["monthly_push"])
        self.assertEqual(
            b["push_private_targets"],
            [{"id": "123456001", "name": "", "frequency": "", "time": "", "limit": 10}],
        )
        self.assertEqual(
            b["push_group_targets"],
            [
                {"id": "10001", "name": "", "frequency": "", "time": "", "limit": None},
                {
                    "id": "default:GroupMessage:20002",
                    "name": "",
                    "frequency": "daily",
                    "time": "08:30",
                    "limit": 0,
                },
            ],
        )
        self.assertEqual(b["user_daily_limit"], 3)
        self.assertEqual(b["default_fuels"], ["92", "95"])
        self.assertEqual(self.prefs.config["api"]["app_key"], "abc123")

    def test_c03_empty_provinces(self):
        p = self.valid_payload()
        p["provinces"] = []
        self.assertTrue(any("省份" in e for e in self.prefs.apply_web_update(p)))

    def test_c04_invalid_province(self):
        p = self.valid_payload()
        p["provinces"] = ["江苏", "火星"]
        self.assertTrue(any("火星" in e for e in self.prefs.apply_web_update(p)))

    def test_c05_time_boundaries_ok(self):
        for h, m in ((0, 0), (23, 59)):
            p = self.valid_payload()
            p["push_hour"], p["push_minute"] = h, m
            self.assertEqual(self.prefs.apply_web_update(p), [])

    def test_c06_time_invalid(self):
        for h, m in ((24, 0), (0, 60), (-1, 0), ("abc", 0)):
            p = self.valid_payload()
            p["push_hour"], p["push_minute"] = h, m
            self.assertNotEqual(self.prefs.apply_web_update(p), [])

    def test_c08_targets_mixed_and_dedup(self):
        p = self.valid_payload()
        p["push_group_targets"] = [
            {"id": "10001", "frequency": "", "time": "", "limit": 4},
            {"id": "10001", "frequency": "", "time": "", "limit": 9},
            {
                "id": "default:GroupMessage:30003",
                "frequency": "",
                "time": "",
                "limit": None,
            },
        ]
        self.assertEqual(self.prefs.apply_web_update(p), [])
        self.assertEqual(
            self.prefs.config["basic"]["push_group_targets"],
            [
                {"id": "10001", "name": "", "frequency": "", "time": "", "limit": 4},
                {
                    "id": "default:GroupMessage:30003",
                    "name": "",
                    "frequency": "",
                    "time": "",
                    "limit": None,
                },
            ],
        )

    def test_c08b_row_schedule_override_and_errors(self):
        """行内调度覆盖：weekly:N 与 HH:MM 合法，非法格式报错不落盘。"""
        p = self.valid_payload()
        before = list(self.prefs.config["basic"]["push_group_targets"])
        p["push_group_targets"] = [
            {"id": "10001", "frequency": "weekly:5", "time": "20:30", "limit": None},
            {"id": "10002", "frequency": "hourly", "time": "", "limit": None},
            {"id": "10003", "frequency": "", "time": "25:00", "limit": None},
        ]
        errs = self.prefs.apply_web_update(p)
        self.assertTrue(any("频率" in e for e in errs))
        self.assertTrue(any("时刻" in e for e in errs))
        # 校验失败整体不落盘（errors 非空直接返回），旧行保持不变
        self.assertEqual(self.prefs.config["basic"]["push_group_targets"], before)

    def test_c10_limit_zero_ok(self):
        p = self.valid_payload()
        p["user_daily_limit"] = 0
        self.assertEqual(self.prefs.apply_web_update(p), [])
        self.assertEqual(self.prefs.config["basic"]["user_daily_limit"], 0)

    def test_c11_limit_not_int(self):
        p = self.valid_payload()
        p["user_daily_limit"] = "很多"
        self.assertTrue(any("上限" in e for e in self.prefs.apply_web_update(p)))

    def test_c13_fuels_invalid_or_empty(self):
        p = self.valid_payload()
        p["default_fuels"] = ["92", "93"]
        self.assertTrue(any("非法油号" in e for e in self.prefs.apply_web_update(p)))
        p["default_fuels"] = []
        self.assertTrue(any("油号" in e for e in self.prefs.apply_web_update(p)))

    def test_c14_empty_payload(self):
        self.assertGreaterEqual(len(self.prefs.apply_web_update({})), 3)

    def test_c15_save_called(self):
        cfg = FakeConfig(base_config())
        prefs = Prefs(cfg)
        self.assertEqual(prefs.apply_web_update(self.valid_payload()), [])
        prefs.save()
        self.assertEqual(cfg.saved, 1)

    def test_c18_c19_structured_limits_and_fallback(self):
        self.assertEqual(self.prefs.apply_web_update(self.valid_payload()), [])
        self.assertEqual(self.prefs.quota_limit_for("default:FriendMessage:123456001"), 10)
        self.assertEqual(self.prefs.quota_limit_for("default:GroupMessage:10001"), 3)
        self.assertEqual(self.prefs.quota_limit_for("default:GroupMessage:20002"), 0)

    def test_c21_invalid_target_limit_and_id(self):
        p = self.valid_payload()
        p["push_private_targets"] = [
            {"id": "123456001", "frequency": "", "time": "", "limit": -1}
        ]
        self.assertTrue(any("限额" in e for e in self.prefs.apply_web_update(p)))
        p = self.valid_payload()
        p["push_private_targets"] = [{"id": "abc", "frequency": "", "time": "", "limit": 1}]
        self.assertTrue(any("无法识别" in e for e in self.prefs.apply_web_update(p)))
        p = self.valid_payload()
        p["push_private_targets"] = [
            {"id": "123456001", "frequency": "", "time": "", "limit": "很多"}
        ]
        self.assertTrue(any("整数" in e for e in self.prefs.apply_web_update(p)))

    def test_c22_limits_survive_prefs_rebuild(self):
        self.assertEqual(self.prefs.apply_web_update(self.valid_payload()), [])
        rebuilt = Prefs(self.prefs.config)
        self.assertEqual(rebuilt.quota_limit_for("default:FriendMessage:123456001"), 10)
        payload = rebuilt.web_payload()
        self.assertEqual(
            payload["push_private_targets"],
            [{"id": "123456001", "name": "", "frequency": "", "time": "", "limit": 10}],
        )

    def test_c23_unknown_target_uses_global_default(self):
        self.assertEqual(self.prefs.apply_web_update(self.valid_payload()), [])
        self.assertEqual(self.prefs.quota_limit_for("default:GroupMessage:99999"), 3)

    def test_c24_real_schema_persists_dynamic_target_limits(self):
        plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(plugin_root, "_conf_schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        d = os.path.join(TEST_ROOT, "schema_roundtrip")
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "config.json")
        cfg = AstrBotConfig(config_path=path, schema=schema)
        prefs = Prefs(cfg)
        self.assertEqual(prefs.apply_web_update(self.valid_payload()), [])
        prefs.save()
        rebuilt = AstrBotConfig(config_path=path, schema=schema)
        self.assertEqual(
            rebuilt["basic"]["push_private_targets"],
            [{"id": "123456001", "name": "", "frequency": "", "time": "", "limit": 10}],
        )
        self.assertEqual(
            Prefs(rebuilt).quota_limit_for("default:FriendMessage:123456001"), 10
        )


# ======================= 存储层（TC-E01~E08） =======================


class TestStorage(unittest.TestCase):
    def setUp(self):
        d = os.path.join(TEST_ROOT, "storage", self.id().split(".")[-1])
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
        self.store = Store(os.path.join(d, "history.json"), os.path.join(d, "quota.json"))

    @staticmethod
    def _data(price=8.0):
        return {
            "fuels": {"92": {"price": price, "change": 0.0, "pct": None, "before": price}},
            "before_change_time": "",
            "next_change_time": "",
        }

    def test_e01_store_and_get(self):
        self.store.store_prices("江苏", self._data())
        day = self.store.today()
        got = self.store.get_day("江苏", day)
        self.assertIsNotNone(got)
        self.assertEqual(got["fuels"]["92"]["price"], 8.0)

    def test_e02_get_prev_skips_today(self):
        today = datetime.now().strftime("%Y-%m-%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.store.store_prices("江苏", self._data())
        h = self.store.history()
        h["江苏"][yesterday] = h["江苏"].pop(today)
        self.store._save(self.store.history_file, h)
        self.assertIsNotNone(self.store.get_prev("江苏"))

    def test_e03_trend_series_window(self):
        seed_history(self.store, "江苏", days=10)
        series = self.store.trend_series("江苏", 7)
        self.assertLessEqual(len(series), 7)
        self.assertTrue(all(len(x) == 2 for x in series))

    def test_e04_month_series(self):
        seed_history(self.store, "江苏", days=40)
        now = datetime.now()
        series = self.store.month_series("江苏", now.year, now.month)
        self.assertTrue(all(k.startswith(now.strftime("%Y-%m")) for k, _ in series))

    def test_e05_quota_unlimited(self):
        for _ in range(10):
            ok, _, _ = self.store.quota_consume("u1", 0)
            self.assertTrue(ok)

    def test_e06_quota_counting(self):
        ok, used, _ = self.store.quota_consume("u1", 2)
        self.assertTrue(ok and used == 1)
        ok, used, _ = self.store.quota_consume("u1", 2)
        self.assertTrue(ok and used == 2)

    def test_e07_quota_exceeded(self):
        self.store.quota_consume("u1", 1)
        ok, used, limit = self.store.quota_consume("u1", 1)
        self.assertFalse(ok)
        self.assertEqual((used, limit), (1, 1))

    def test_e08_quota_per_user(self):
        self.store.quota_consume("u1", 1)
        self.store.quota_consume("u1", 1)
        ok, _, _ = self.store.quota_consume("u2", 1)
        self.assertTrue(ok)


# ======================= 查询偏好事件与省份聚合（oil_1001 F7/F8） =======================


class TestQueryEvents(unittest.TestCase):
    def setUp(self):
        d = os.path.join(TEST_ROOT, "events", self.id().split(".")[-1])
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
        self.store = Store(
            os.path.join(d, "history.json"),
            os.path.join(d, "quota.json"),
            os.path.join(d, "events.json"),
        )

    def test_f07_record_and_rolling_50(self):
        for i in range(55):
            self.store.record_query("umo1", f"u{i % 3}", [f"省{i}"])
        events = self.store.query_events("umo1")
        self.assertEqual(len(events), 50)
        self.assertEqual(events[0]["p"], ["省5"])  # 最旧的 5 条被挤出
        self.assertEqual(events[-1]["p"], ["省54"])
        self.assertEqual(self.store.query_events("umo2"), [])

    def test_f07_no_events_file_noop(self):
        store = Store("a.json", "b.json")  # 未启用事件文件的旧构造方式
        store.record_query("umo", "u", ["江苏"])
        self.assertEqual(store.query_events("umo"), [])

    def test_oil1004_manage_update_delete_clear(self):
        """记忆管理（oil_1004）：按 (u,p,t) 精确匹配改/删，清空目标。"""
        self.store.record_query("umo1", "u1", ["江苏"])
        self.store.record_query("umo1", "u2", ["上海"])
        ev1 = self.store.query_events("umo1")[0]

        # 改：匹配事件省份集更新，其余不动
        self.assertTrue(self.store.update_query_event("umo1", ev1, ["广东", "四川"]))
        events = self.store.query_events("umo1")
        self.assertEqual(events[0]["p"], ["广东", "四川"])
        self.assertEqual(events[1]["p"], ["上海"])
        # 不匹配/空省份 → False 且不落盘
        self.assertFalse(
            self.store.update_query_event("umo1", {"u": "x", "p": [], "t": ""}, ["江苏"])
        )
        self.assertFalse(self.store.update_query_event("umo1", ev1, []))

        # 删：匹配删除；目标删空后键移除
        ev2 = self.store.query_events("umo1")[1]
        self.assertTrue(self.store.delete_query_event("umo1", ev2))
        self.assertEqual(len(self.store.query_events("umo1")), 1)
        self.assertTrue(
            self.store.delete_query_event("umo1", self.store.query_events("umo1")[0])
        )
        self.assertEqual(self.store.query_events("umo1"), [])
        self.assertNotIn("umo1", self.store.all_query_events())

        # 清空：无键时返回 False
        self.assertFalse(self.store.clear_query_events("umo1"))
        self.store.record_query("umo1", "u1", ["江苏"])
        self.assertTrue(self.store.clear_query_events("umo1"))
        self.assertEqual(self.store.query_events("umo1"), [])

    def test_f08_picker_fallback_and_top(self):
        from astrbot_plugin_oil_price.modules.storage import (
            pick_preferred_provinces as pick,
        )

        self.assertIsNone(pick([]))
        self.assertIsNone(pick([{"u": "a", "p": ["江苏"]}, {"u": "a", "p": ["上海"]}]))
        # 4 个近期省份只取前 3
        events = [
            {"u": "a", "p": ["江苏"]},
            {"u": "a", "p": ["上海"]},
            {"u": "a", "p": ["浙江"]},
            {"u": "a", "p": ["安徽"]},
        ]
        self.assertEqual(pick(events), ["安徽", "浙江", "上海"])

    def test_f08_picker_private_recency(self):
        """私聊：按本人每省最近一次，最新查询的省排前。"""
        from astrbot_plugin_oil_price.modules.storage import (
            pick_preferred_provinces as pick,
        )

        events = [
            {"u": "me", "p": ["江苏"]},
            {"u": "me", "p": ["广东"]},
            {"u": "me", "p": ["江苏"]},  # 江苏更近
        ]
        self.assertEqual(pick(events), ["江苏", "广东"])

    def test_f08_picker_group_member_dedup(self):
        """群聊：单人高频刷屏不能淹没其他成员的省份（按成员×省份去重 + 近期优先）。"""
        from astrbot_plugin_oil_price.modules.storage import (
            pick_preferred_provinces as pick,
        )

        events = [{"u": "刷子", "p": ["广东"]}] * 15
        events.insert(5, {"u": "路人甲", "p": ["广东"]})
        events.insert(6, {"u": "路人乙", "p": ["上海"]})  # 仅查 1 次
        picked = pick(events)
        # 上海仅 1 次仍入选（不被 15 次刷屏挤出）——去重后频次不再起作用
        self.assertEqual(picked, ["广东", "上海"])

    def test_f08_picker_window_20(self):
        """只看最近 20 条：更早查过的省不再参与。"""
        from astrbot_plugin_oil_price.modules.storage import (
            pick_preferred_provinces as pick,
        )

        events = [{"u": "a", "p": ["四川"]}] * 5 + [{"u": "a", "p": ["广东"]}] * 20
        self.assertEqual(pick(events), ["广东"])


# ======================= 数据源（TC-G01~G05） =======================


class TestDatasource(unittest.TestCase):
    def test_g01_no_appkey(self):
        with self.assertRaises(datasource.ShowApiError):
            datasource.fetch_province("江苏", "")

    def _run_with_resp(self, body: bytes):
        """模拟出网守卫链路：guarded_request 直接返回预设响应体。"""
        with mock.patch.object(
            datasource, "guarded_request", return_value=(200, body)
        ) as mk_req:
            data = datasource.fetch_province("江苏", "k")
        # 请求必须打到官方域名与数据源接口，带 Host 头（SSRF 守卫细节在 TestNetGuard）
        self.assertEqual(mk_req.call_args.args[0], "route.showapi.com")
        self.assertEqual(mk_req.call_args.args[1], "GET")
        self.assertIn("appKey=k", mk_req.call_args.args[2])
        self.assertEqual(mk_req.call_args.kwargs.get("timeout"), datasource.API_TIMEOUT)
        self.assertEqual(
            mk_req.call_args.kwargs["headers"]["Host"],
            "route.showapi.com",
        )
        return data

    def test_g02_normal_response(self):
        body = json.dumps(
            {
                "showapi_res_code": 0,
                "showapi_res_body": {
                    "ret_code": 0,
                    "p92": {
                        "price": "8.09",
                        "change": "0.10",
                        "change_percent": "1.2",
                        "before_change_price": "7.99",
                    },
                    "p95": {"price": "8.62", "change": "", "change_percent": ""},
                },
            }
        ).encode()
        data = self._run_with_resp(body)
        self.assertEqual(data["fuels"]["92"]["price"], 8.09)
        self.assertEqual(data["fuels"]["92"]["change"], 0.10)
        self.assertIsNone(data["fuels"]["95"]["change"])
        self.assertEqual(data["next_change_time"], "")

    def test_g03_platform_error(self):
        body = json.dumps(
            {"showapi_res_code": -1, "showapi_res_error": "key 无效"}
        ).encode()
        with self.assertRaises(datasource.ShowApiError):
            self._run_with_resp(body)

    def test_g04_business_error(self):
        body = json.dumps(
            {"showapi_res_code": 0, "showapi_res_body": {"ret_code": 1}}
        ).encode()
        with self.assertRaises(datasource.ShowApiError):
            self._run_with_resp(body)

    def test_g05_network_error(self):
        with mock.patch.object(datasource, "guarded_request", side_effect=OSError("超时")):
            with self.assertRaises(datasource.ShowApiError):
                datasource.fetch_province("江苏", "k")

    def test_g06_private_ip_rejected(self):
        """SSRF 守卫（netguard）：数据源解析到私网/环回地址时拒绝请求。"""
        with mock.patch.object(
            netguard.socket,
            "getaddrinfo",
            return_value=[(0, 0, 0, "", ("127.0.0.1", 443))],
        ):
            with self.assertRaises(datasource.ShowApiError):
                datasource.fetch_province("江苏", "k")


# ======================= 调价预测（oil_1008） =======================


class TestForecast(unittest.TestCase):
    """调价预测测算：均价环比、搁浅阈值、错期守卫、接口解析与缓存。"""

    def setUp(self):
        from astrbot_plugin_oil_price.modules import forecast

        self.fc = forecast
        self.fc._CACHE.update(date=None, value=None)

    def tearDown(self):
        self.fc._CACHE.update(date=None, value=None)

    @staticmethod
    def _closes(*prices, start=(2026, 10, 1)):
        """合成升序日线序列（日期连续即可，estimate 只用顺序与终点日期）。"""
        from datetime import date, timedelta

        d0 = date(*start)
        return [((d0 + timedelta(days=i)).isoformat(), p) for i, p in enumerate(prices)]

    def test_estimate_drop(self):
        """两期均价环比为负：方向=drop、元/吨与每升折算正确。"""
        # 前 12 根 100（上期均价），本期 10 根 90 → -10% → -10×0.62×100 = -620 元/吨
        closes = self._closes(*([100.0] * 12 + [90.0] * 10))
        out = self.fc.estimate(closes, "2026-10-13")
        self.assertEqual(out["dir"], "drop")
        self.assertEqual(out["rate"], -10.0)
        self.assertEqual(out["per_ton"], -620)
        self.assertEqual(out["delta"]["92"], -0.49)
        self.assertEqual(out["delta"]["95"], -0.52)
        self.assertEqual(out["delta"]["0"], -0.53)
        self.assertEqual(out["base_eff"], "2026-10-13")
        self.assertEqual(out["est_date"], "2026-10-22")

    def test_estimate_rise(self):
        """两期均价环比为正：方向=rise。"""
        closes = self._closes(*([90.0] * 12 + [99.0] * 10))
        out = self.fc.estimate(closes, "2026-10-13")
        self.assertEqual(out["dir"], "rise")
        self.assertEqual(out["per_ton"], 558)
        self.assertEqual(out["delta"]["92"], 0.44)

    def test_estimate_flat(self):
        """环比 +0.4% → 25 元/吨 < 50 搁浅线 → 方向=flat。"""
        closes = self._closes(*([100.0] * 12 + [100.4] * 10))
        out = self.fc.estimate(closes, "2026-10-13")
        self.assertEqual(out["dir"], "flat")
        # per_ton 保留原始测算值；dir=flat 时文案不标每升涨跌
        self.assertEqual(out["per_ton"], 25)

    def test_estimate_guards(self):
        """数据不足与错期守卫：返回 None 而非错值。"""
        # 数据不足（<22 根）
        self.assertIsNone(self.fc.estimate(self._closes(*([100.0] * 15)), "2026-10-11"))
        # 错期守卫：上期终点距本期终点 <5 或 >20 个交易日 → None
        closes = self._closes(*([100.0] * 30))
        self.assertIsNone(self.fc.estimate(closes, "2026-10-27"))  # gap=4
        self.assertIsNone(self.fc.estimate(closes, "2026-10-06"))  # gap=25
        # 正常周期（gap=5、9、10）均可算（oil_1011：下限 8→5，约一周即可用）
        self.assertIsNotNone(self.fc.estimate(closes, "2026-10-26"))  # gap=5
        self.assertIsNotNone(self.fc.estimate(closes, "2026-10-21"))  # gap=10
        self.assertIsNotNone(self.fc.estimate(closes, "2026-10-22"))  # gap=9

    def test_fetch_parse(self):
        """NYMEX/调价历史接口解析（含坏行跳过、降序反转）与 build_forecast 串接。"""
        # 接口降序返回：30 根全部 100.0 → 环比 0 → 搁浅
        nymex = [
            {"DATE": f"2026-10-{d:02d} 00:00:00", "CLOSE": "100.0"}
            for d in range(30, 0, -1)
        ]

        def fake_http(url, *a, **k):
            if "RPTA_WEB_JY_HQ" in url:
                return {"result": {"data": nymex}}
            return {"result": {"data": [{"DIM_DATE": "2026-10-21 00:00:00", "QY_FD": 345}]}}

        with mock.patch.object(self.fc, "_http_json", side_effect=fake_http):
            self.assertEqual(
                self.fc.fetch_wti_closes(),
                [(f"2026-10-{d:02d}", 100.0) for d in range(1, 31)],
            )
            self.assertEqual(
                self.fc.fetch_last_adjust(),
                {"eff": "2026-10-21", "qy_fd": 345.0, "cy_fd": None},
            )
            # 生效日(10-21) ≠ 明天(今天传 10-19) → 走估算：环比 0 → 搁浅
            out = self.fc.build_forecast("2026-10-19")
        self.assertIsNotNone(out)
        self.assertEqual(out["dir"], "flat")
        self.assertNotIn("official", out)

    def test_build_forecast_official_branch(self):
        """公告已出（生效日=明天）：直接采用官方每吨幅度，不再估算。"""
        nymex = [
            {"DATE": f"2026-10-{d:02d} 00:00:00", "CLOSE": "100.0"}
            for d in range(30, 0, -1)
        ]

        def fake_http(url, *a, **k):
            if "RPTA_WEB_JY_HQ" in url:
                return {"result": {"data": nymex}}
            return {
                "result": {
                    "data": [
                        {
                            "DIM_DATE": "2026-10-21 00:00:00",
                            "QY_FD": -645,
                            "CY_FD": -625,
                        }
                    ]
                }
            }

        with mock.patch.object(self.fc, "_http_json", side_effect=fake_http):
            # 今天 10-20，生效日 10-21 = 明天 → 官方分支
            out = self.fc.build_forecast("2026-10-20")
        self.assertEqual(out["dir"], "drop")
        self.assertTrue(out["official"])
        self.assertEqual(out["per_ton"], -645)
        self.assertEqual(out["delta"]["92"], -0.51)
        self.assertEqual(out["delta"]["95"], -0.54)
        self.assertEqual(out["delta"]["0"], -0.53)

    def test_build_forecast_qy_fd_missing_falls_back(self):
        """公告行缺 QY_FD（异常态）：不进官方分支，估算守卫兜底返回 None。"""

        def fake_http(url, *a, **k):
            return {"result": {"data": [{"DIM_DATE": "2026-10-21 00:00:00"}]}}

        with mock.patch.object(self.fc, "_http_json", side_effect=fake_http):
            out = self.fc.build_forecast("2026-10-20")  # 生效日=明天但缺幅度
        self.assertIsNone(out)

    def test_http_json_host_allowlist(self):
        """SSRF 守卫：仅东财数据域放行，其余主机拒绝且不发起请求。"""
        with mock.patch.object(self.fc.urllib.request, "urlopen") as fake_open:
            with self.assertRaises(self.fc.ForecastError):
                self.fc._http_json("https://evil.example.com/api")
            fake_open.assert_not_called()
        # 白名单域正常走到 urlopen（用 mock 拦截网络）
        with mock.patch.object(
            self.fc.urllib.request,
            "urlopen",
            side_effect=self.fc.ForecastError("stop"),
        ):
            with self.assertRaises(self.fc.ForecastError):
                self.fc._http_json(self.fc._NYMEX_URL)

    def test_fetch_error_raises(self):
        """_http_json 异常时底层保留 ForecastError，build_forecast 吞掉降级为 None。"""
        with mock.patch.object(
            self.fc, "_http_json", side_effect=self.fc.ForecastError("网络炸了")
        ):
            self.assertIsNone(self.fc.build_forecast("2026-10-19"))
            with self.assertRaises(self.fc.ForecastError):
                self.fc.fetch_wti_closes()

    def test_cache_by_day(self):
        """同日命中缓存不重复拉行情；跨天重算；官方探针不受估算缓存挡。"""
        kline_calls = []

        def fake_http(url, *a, **k):
            # 调价历史：生效日 10-30（非明天）→ 走估算分支；
            # 行情需覆盖锚点（10-29）之后 ≥8 根：10-02..11-11 共 40 根
            if "RPTA_WEB_JY_HQ" in url:
                kline_calls.append(1)
                dates = [f"2026-10-{d:02d}" for d in range(2, 32)] + [
                    f"2026-11-{d:02d}" for d in range(1, 12)
                ]
                return {
                    "result": {
                        "data": [
                            {"DATE": f"{d} 00:00:00", "CLOSE": "100.0"}
                            for d in reversed(dates)
                        ]
                    }
                }
            return {"result": {"data": [{"DIM_DATE": "2026-10-30 00:00:00", "QY_FD": 345}]}}

        with mock.patch.object(self.fc, "_http_json", side_effect=fake_http):
            v1 = self.fc.get_today_forecast("2026-11-12")
            v2 = self.fc.get_today_forecast("2026-11-12")  # 同日：估算命中缓存
            self.fc.get_today_forecast("2026-11-13")  # 跨天：重算（第二次 NYMEX）
        self.assertEqual(v1["dir"], "flat")
        self.assertEqual(v1, v2)
        self.assertEqual(len(kline_calls), 2)  # 每天最多拉一次 NYMEX 行情

    def test_official_probe_not_blocked_by_estimate_cache(self):
        """估算已缓存后公告才落地：官方探针现查并立即切换官方口径。"""
        est_http_called = []

        def est_http(url, *a, **k):
            est_http_called.append(1)
            if "RPTA_WEB_JY_HQ" in url:
                return {
                    "result": {
                        "data": [
                            {"DATE": f"2026-10-{d:02d} 00:00:00", "CLOSE": "100.0"}
                            for d in range(30, 0, -1)
                        ]
                    }
                }
            return {"result": {"data": [{"DIM_DATE": "2026-10-30 00:00:00", "QY_FD": 345}]}}

        with mock.patch.object(self.fc, "_http_json", side_effect=est_http):
            self.fc.get_today_forecast("2026-11-12")  # 公告前：估算入缓存
        self.assertEqual(len(est_http_called), 2)  # 调价历史 + NYMEX

        # 下午公告落地：调价历史出现 生效日=明天 的行（QY_FD 已填）
        def ann_http(url, *a, **k):
            if "RPTA_WEB_JY_HQ" in url:
                return {"result": {"data": []}}  # 公告后不再拉行情
            return {
                "result": {"data": [{"DIM_DATE": "2026-11-13 00:00:00", "QY_FD": -645}]}
            }

        with mock.patch.object(self.fc, "_http_json", side_effect=ann_http):
            v = self.fc.get_today_forecast("2026-11-12")
        self.assertTrue(v["official"])
        self.assertEqual(v["per_ton"], -645)

    def test_cache_failure_not_pinned(self):
        """接口失败不缓存：同日内可重试。"""
        calls = []

        def fail_http(url, *a, **k):
            calls.append(1)
            raise self.fc.ForecastError("网络炸了")

        with mock.patch.object(self.fc, "_http_json", side_effect=fail_http):
            self.assertIsNone(self.fc.get_today_forecast("2026-11-12"))
            self.assertIsNone(self.fc.get_today_forecast("2026-11-12"))
        self.assertEqual(len(calls), 2)  # 失败不缓存，可重试


# ======================= 文案 =======================


class TestReporting(unittest.TestCase):
    def test_fuel_line_branches(self):
        self.assertIn("↑已涨", reporting.fuel_line("92", {"price": 8.09, "change": 0.1}))
        self.assertIn("↓已降", reporting.fuel_line("92", {"price": 8.09, "change": -0.1}))
        self.assertIn("持平", reporting.fuel_line("92", {"price": 8.09, "change": 0.0}))
        self.assertNotIn("（", reporting.fuel_line("92", {"price": 8.09, "change": None}))
        # 措辞消歧（oil_1011）：预测/公告口径标「预测/公告」，last 标「已涨/已降」
        e = {"price": 8.34, "change": -0.51}
        self.assertIn(
            "（预测 ↓降约 0.51）", reporting.fuel_line("92", e, "forecast", -0.51)
        )
        self.assertIn(
            "（公告 ↓降约 0.51）", reporting.fuel_line("92", e, "official", -0.51)
        )
        self.assertNotIn("↓", reporting.fuel_line("92", e, "neutral"))

    def test_countdown_branches(self):
        """倒计时按「生效日前一日 = 窗口日」计算（oil_1006 修复 ShowAPI 生效日口径）。"""
        today = datetime.now().date()
        self.assertIn(
            "7 天",
            reporting.adjust_countdown_text((today + timedelta(days=8)).strftime("%Y%m%d")),
        )
        self.assertIn(
            "明晚",
            reporting.adjust_countdown_text((today + timedelta(days=2)).strftime("%Y%m%d")),
        )
        self.assertIn(
            "就是今晚",
            reporting.adjust_countdown_text((today + timedelta(days=1)).strftime("%Y%m%d")),
        )
        self.assertEqual(reporting.adjust_countdown_text(""), "")
        # 生效日=今天 → 窗口已过，不再提示
        self.assertEqual(reporting.adjust_countdown_text(today.strftime("%Y%m%d")), "")
        # 日期串为窗口日（生效日前一天）
        days, d_str = reporting.days_until((today + timedelta(days=3)).strftime("%Y%m%d"))
        self.assertEqual(days, 2)
        self.assertEqual(d_str, (today + timedelta(days=2)).strftime("%m月%d日"))

    def test_text_report_rise_and_fuels_filter(self):
        data = {
            "fuels": {
                "92": {"price": 8.09, "change": 0.1, "pct": None},
                "95": {"price": 8.62, "change": -0.05, "pct": None},
                "98": {"price": 9.98, "change": 0.0, "pct": None},
            },
            "next_change_time": "",
        }
        text = reporting.build_text_report("江苏", data, fuels=["92"])
        self.assertIn("92号", text)
        self.assertNotIn("95号", text)
        self.assertIn("油价上涨提醒", text)

    def test_text_report_drop_and_flat(self):
        drop = {
            "fuels": {
                "92": {"price": 8.26, "change": -0.32, "pct": None},
                "95": {"price": 8.79, "change": -0.33, "pct": None},
                "98": {"price": 10.86, "change": -0.33, "pct": None},
            },
            "next_change_time": "20261107",
        }
        text = reporting.build_text_report("江苏", drop, fuels=["92", "95", "98"])
        self.assertIn("油价下调提醒", text)
        self.assertIn("下调！", text)
        self.assertIn("更省钱", text)

        flat = {
            "fuels": {
                "92": {"price": 8.58, "change": 0.0, "pct": None},
                "95": {"price": 9.12, "change": 0.0, "pct": None},
                "98": {"price": 11.19, "change": 0.0, "pct": None},
            },
            "next_change_time": "20261107",
        }
        text2 = reporting.build_text_report("江苏", flat, fuels=["92", "95", "98"])
        self.assertNotIn("上涨提醒", text2)
        self.assertNotIn("下调提醒", text2)
        self.assertIn("💡", text2)

    def test_oil1007_query_neutral_no_alarm(self):
        """alarm=False（查询路径）：不加警报标题与 ⚡ 提示，涨跌留在价格行标注。"""
        data = {
            "fuels": {
                "92": {"price": 8.09, "change": 0.10, "pct": None},
                "95": {"price": 8.62, "change": -0.05, "pct": None},
                "98": {"price": 9.98, "change": 0.0, "pct": None},
            },
            "next_change_time": (datetime.now().date() + timedelta(days=5)).strftime(
                "%Y%m%d"
            ),
        }
        text = reporting.build_text_report(
            "江苏", data, fuels=["92", "95", "98"], alarm=False
        )
        self.assertNotIn("提醒", text)
        self.assertNotIn("⚡", text)
        self.assertNotIn("💡", text)  # 非持平日不出持平提示
        self.assertIn("↑已涨 0.10", text)  # 涨跌保留在价格行（oil_1011 已发生措辞）
        self.assertIn("↓已降 0.05", text)
        self.assertIn("📅", text)  # 倒计时保留

    def test_oil1007_query_neutral_flat_keeps_notice(self):
        """alarm=False 且持平日：仍带 💡 持平提示，且无警报标题。"""
        flat = {
            "fuels": {
                "92": {"price": 8.58, "change": 0.0, "pct": None},
                "95": {"price": 9.12, "change": 0.0, "pct": None},
                "98": {"price": 11.19, "change": 0.0, "pct": None},
            },
            "next_change_time": (datetime.now().date() + timedelta(days=5)).strftime(
                "%Y%m%d"
            ),
        }
        text = reporting.build_text_report("江苏", flat, fuels=["92"], alarm=False)
        self.assertIn("💡", text)
        self.assertNotIn("提醒", text)

    # ---------- oil_1011 涨跌额口径分型 ----------

    def _mode_data(self, before_days_ago=10, next_days=5, ch=-0.51):
        """口径测试数据工厂：可控上次调价距今与窗口距离。"""
        d = fake_price_data(before_days_ago=before_days_ago)
        d["next_change_time"] = (
            datetime.now().date() + timedelta(days=next_days)
        ).strftime("%Y%m%d")
        for e in d["fuels"].values():
            if e.get("change") is not None:
                e["change"] = ch
        return d

    def test_oil1011_text_forecast_mode(self):
        """last 窗口外（>2 天）有预测：中性播报——无警报标题，逐行挂「预测 ↓降约」标注，尾部预计摘要。"""
        fc = {
            "dir": "drop",
            "official": False,
            "per_ton": -100,
            "delta": {"92": -0.08, "95": -0.08},
        }
        text = reporting.build_text_report(
            "江苏", self._mode_data(), fuels=["92", "95"], mode="forecast", forecast=fc
        )
        self.assertNotIn("提醒", text)
        self.assertNotIn("↓已降", text)  # 不把上次涨跌当行情标注
        self.assertIn("（预测 ↓降约 0.08）", text)
        self.assertIn("预计每吨下调约 100 元", text)
        self.assertIn("以发改委公告为准", text)
        self.assertIn("📅", text)  # 倒计时保留

    def test_oil1011_text_official_mode(self):
        """窗口日公告后：官方口径——逐行挂「公告 ↓降约」标注 + 官方每吨摘要。"""
        fc = {
            "dir": "drop",
            "official": True,
            "per_ton": -645,
            "per_ton_diesel": -615,
            "delta": {"92": -0.51},
        }
        text = reporting.build_text_report(
            "江苏", self._mode_data(), fuels=["92"], mode="official", forecast=fc
        )
        self.assertNotIn("提醒", text)
        self.assertIn("（公告 ↓降约 0.51）", text)
        self.assertIn("官方公告：汽油每吨下调 645 元", text)
        self.assertIn("今晚 24 时起执行", text)

    def test_oil1011_text_neutral_mode(self):
        """last 窗口外（>2 天）预测不可得：中性回退——标注上次调价，不用「今天」措辞。"""
        text = reporting.build_text_report(
            "江苏", self._mode_data(before_days_ago=30), fuels=["92"], mode="neutral"
        )
        self.assertNotIn("提醒", text)
        self.assertNotIn("⚡", text)
        self.assertIn("上次调价（", text)
        self.assertIn("↓降 0.51", text)
        self.assertIn("下轮预测暂不可得", text)

    def test_oil1011_multi_forecast_mode(self):
        """多省速览 forecast 口径：省份行挂「(预测↓约)」紧凑标注，尾部预计摘要。"""
        fc = {
            "dir": "drop",
            "official": False,
            "per_ton": -100,
            "delta": {"92": -0.08},
        }
        rows = [("江苏", self._mode_data()), ("上海", self._mode_data())]
        text = reporting.build_multi_text(rows, fuels=["92"], mode="forecast", forecast=fc)
        self.assertNotIn("(↓已降", text)  # 不把上次涨跌当行情标注
        self.assertIn("92#8.09(预测↓约0.08)", text)
        self.assertIn("预计每吨下调约 100 元", text)
        self.assertIn("📅", text)

    def test_multi_text_format_and_filter(self):
        rows = [("江苏", fake_price_data()), ("上海", fake_price_data(8.05))]
        text = reporting.build_multi_text(rows, fuels=["92", "95"])
        self.assertIn("【江苏】", text)
        self.assertIn("【上海】", text)
        self.assertNotIn("98#", text)

    def test_oil1003_remind_text_price_details(self):
        """调价提醒全文：单省=倒计时+无前缀价格行；多省=价格行带省份前缀；
        无窗口省份整行跳过；全无倒计时返回空串。"""
        rows = [("江苏", fake_price_data(8.09))]
        text = reporting.build_remind_text(rows, fuels=["92", "95"])
        self.assertIn("调价提醒", text)
        self.assertIn("调价窗口", text)
        self.assertIn("92号汽油：现价 8.09 元/升", text)
        self.assertIn("95号汽油", text)
        self.assertNotIn("98号", text)  # fuels 过滤
        self.assertNotIn("江苏 92号", text)  # 单省不加前缀
        # 兜底（无预测）不带任何涨跌标注——上次调价的涨跌额不得冒充下次调整
        self.assertNotIn("↑涨", text)
        self.assertNotIn("↓降", text)

        multi = reporting.build_remind_text(
            [("江苏", fake_price_data(8.09)), ("上海", fake_price_data(8.05))],
            fuels=["92"],
        )
        self.assertIn("江苏 92号汽油：", multi)
        self.assertIn("上海 92号汽油：", multi)
        # oil_1011：多省仅首省带倒计时行（各省窗口相同，省略重复）
        self.assertEqual(multi.count("调价窗口"), 1)
        self.assertEqual(multi.count("⛽ "), 1)

        no_window = fake_price_data(8.09)
        no_window["next_change_time"] = ""
        self.assertEqual(
            reporting.build_remind_text([("江苏", no_window)], fuels=["92"]), ""
        )

    def test_oil1008_countdown_direction_variants(self):
        """倒计时建议按预测方向分型：涨=赶油，降=等降价，未知/搁浅=中性。"""
        t = reporting.adjust_countdown_text
        d = datetime.now().date()
        eff1 = (d + timedelta(days=2)).strftime("%Y%m%d")  # 生效日=后天 → 明晚窗口
        eff0 = (d + timedelta(days=1)).strftime("%Y%m%d")  # 生效日=明天 → 今晚窗口
        eff7 = (d + timedelta(days=8)).strftime("%Y%m%d")  # 窗口还有 7 天
        self.assertEqual(
            t(eff1, "rise"), "明晚 24 时调价窗口开启！预计涨价，要加油的今晚抓紧"
        )
        self.assertEqual(
            t(eff1, "drop"),
            "明晚 24 时调价窗口开启！预计降价，等明晚降价后再加更划算",
        )
        self.assertEqual(t(eff1, None), "明晚 24 时调价窗口开启")
        self.assertEqual(t(eff1, "flat"), "明晚 24 时调价窗口开启")
        self.assertEqual(
            t(eff0, "drop"),
            "就是今晚 24 时调价窗口开启！预计降价，明天起加油更划算",
        )
        self.assertEqual(
            t(eff0, "rise"),
            "就是今晚 24 时调价窗口开启！预计涨价，要加油的今晚抓紧",
        )
        self.assertEqual(t(eff0, None), "就是今晚 24 时！调价窗口开启")
        # days>1 与无窗口不受方向影响
        self.assertIn("还有 7 天", t(eff7, "drop"))
        self.assertEqual(t("", "rise"), "")

    def test_oil1008_remind_text_with_forecast(self):
        """带预测的调价提醒：价格行预测标注 + 每吨摘要行 + 方向建议。"""
        d = datetime.now().date()
        eff1 = (d + timedelta(days=2)).strftime("%Y%m%d")  # 生效日=后天 → 明晚窗口
        fc = {
            "dir": "drop",
            "rate": -9.36,
            "per_ton": -382,
            "delta": {"92": -0.3, "95": -0.32, "98": -0.32, "0": -0.33, "89": -0.3},
        }
        row = fake_price_data(8.85)
        row["next_change_time"] = eff1
        text = reporting.build_remind_text([("江苏", row)], fuels=["92", "0"], forecast=fc)
        self.assertIn("明晚 24 时调价窗口开启！预计降价", text)
        self.assertIn("92号汽油：现价 8.85 元/升（预计 ↓降约 0.30）", text)
        self.assertIn("0号柴油：现价 7.71 元/升（预计 ↓降约 0.33）", text)
        self.assertIn("⚡ 预计每吨下调约 382 元，以发改委公告为准", text)
        self.assertNotIn("↑涨", text)

        rise = reporting.build_remind_text(
            [("江苏", row)],
            fuels=["92"],
            forecast={"dir": "rise", "per_ton": 120, "delta": {"92": 0.09}},
        )
        self.assertIn("要加油的今晚抓紧", rise)
        self.assertIn("（预计 ↑涨约 0.09）", rise)
        self.assertIn("⚡ 预计每吨上调约 120 元", rise)

        flat = reporting.build_remind_text(
            [("江苏", row)],
            fuels=["92"],
            forecast={"dir": "flat", "per_ton": 20, "delta": {"92": 0.02}},
        )
        self.assertIn("92号汽油：现价 8.85 元/升\n", flat)  # 搁浅不标涨跌
        self.assertNotIn("预计 ↑涨", flat)
        self.assertNotIn("预计 ↓降", flat)
        self.assertIn("大概率搁浅维持现价", flat)

    def test_oil1008_remind_text_multi_forecast(self):
        """多省带预测：价格行省份前缀 + 单条每吨摘要行。"""
        fc = {"dir": "drop", "per_ton": -280, "delta": {"92": -0.22}}
        multi = reporting.build_remind_text(
            [("江苏", fake_price_data(8.85)), ("上海", fake_price_data(8.05))],
            fuels=["92"],
            forecast=fc,
        )
        self.assertIn("江苏 92号汽油：现价 8.85 元/升（预计 ↓降约 0.22）", multi)
        self.assertIn("上海 92号汽油：现价 8.05 元/升（预计 ↓降约 0.22）", multi)
        self.assertEqual(multi.count("以发改委公告为准"), 1)

    def test_oil1008_remind_text_no_delta_keeps_price_only(self):
        """预测 dict 里该油号缺 delta 键：该行退化为仅现价，不报错。"""
        fc = {"dir": "drop", "per_ton": -280, "delta": {}}
        text = reporting.build_remind_text(
            [("江苏", fake_price_data(8.85))], fuels=["92"], forecast=fc
        )
        self.assertIn("92号汽油：现价 8.85 元/升\n", text)
        self.assertIn("以发改委公告为准", text)

    def test_oil1008_remind_text_official(self):
        """官方公告（生效日=明天，今晚 24 时落地）：直接用官方数，措辞不带「预计」。"""
        fc = {
            "dir": "drop",
            "per_ton": -645,
            "delta": {"92": -0.51, "95": -0.54, "98": -0.54, "0": -0.53},
            "official": True,
        }
        d = datetime.now().date()
        eff0 = (d + timedelta(days=1)).strftime("%Y%m%d")  # 生效日=明天 → 今晚窗口
        row = fake_price_data(8.85)
        row["next_change_time"] = eff0
        text = reporting.build_remind_text([("江苏", row)], fuels=["92", "95"], forecast=fc)
        self.assertIn("就是今晚 24 时调价窗口开启！已公告降价", text)
        self.assertIn("92号汽油：现价 8.85 元/升（↓降约 0.51）", text)
        self.assertIn("95号汽油：现价 8.62 元/升（↓降约 0.54）", text)
        self.assertIn("⚡ 官方公告：汽油每吨下调 645 元，今晚 24 时起执行", text)
        self.assertNotIn("预计", text)  # 官方口径全篇不带「预计」


# ======================= 渲染（TC-F01~F09） =======================


# ======================= 渲染（TC-F01~F09） =======================


class TestCharts(unittest.TestCase):
    def setUp(self):
        self.out = os.path.join(TEST_ROOT, "charts", self.id().split(".")[-1])
        os.makedirs(self.out, exist_ok=True)

    @staticmethod
    def png_ok(path):
        with open(path, "rb") as f:
            head = f.read(8)
        return head == b"\x89PNG\r\n\x1a\n" and os.path.getsize(path) > 1000

    @staticmethod
    def png_height(path):
        from PIL import Image

        with Image.open(path) as im:
            return im.size[1]

    def _data(self):
        return fake_price_data()

    def test_f05_receipt(self):
        p = charts.render_receipt(
            30, 8.09, 242.7, "江苏", "92号汽油", 3.0, "2026-10-23", self.out
        )
        self.assertTrue(self.png_ok(p))

    def test_f06_line_chart_multi_lines(self):
        store = Store(os.path.join(self.out, "h.json"), os.path.join(self.out, "q.json"))
        seed_history(store, "江苏", days=10)
        seed_history(store, "上海", days=10)
        end = datetime.now().date().isoformat()
        start = (datetime.now().date() - timedelta(days=9)).isoformat()
        lines = charts.build_lines(
            store.history, ["江苏", "上海"], ["92", "95"], start, end
        )
        self.assertEqual(len(lines), 4)
        buf = charts.png_bytes(charts.line_chart_image(lines, "油价走势", "近 10 天"))
        self.assertTrue(buf[:8] == b"\x89PNG\r\n\x1a\n")

    def test_f10_line_chart_ui_mode(self):
        """F10：WebUI 页面模式窄画布（760），QQ 推送默认版式（1040）不变。"""
        lines = [
            {
                "label": "江苏 92#",
                "points": [("2026-10-01", 8.0), ("2026-10-02", 8.2), ("2026-10-03", 8.1)],
            },
            {
                "label": "上海 92#",
                "points": [("2026-10-01", 8.1), ("2026-10-02", 8.0), ("2026-10-03", 8.3)],
            },
        ]
        for theme in ("light", "dark"):
            img = charts.line_chart_image(
                lines, "油价走势", "近 3 天", theme=theme, ui=True
            )
            self.assertEqual(img.size, (760, 600))
            self.assertTrue(charts.png_bytes(img)[:8] == b"\x89PNG\r\n\x1a\n")
        img_qq = charts.line_chart_image(lines, "油价走势", "近 3 天")
        self.assertEqual(img_qq.size, (1040, 620))

    def test_f07_line_chart_empty(self):
        buf = charts.png_bytes(charts.line_chart_image([], "油价走势", ""))
        self.assertTrue(buf[:8] == b"\x89PNG\r\n\x1a\n")

    def test_f08_build_lines_filters(self):
        hist = {
            "江苏": {
                "2026-10-01": {"fuels": {"92": {"price": 8.0}}},
                "2026-10-02": {"fuels": {}},
                "2026-10-03": {"fuels": {"92": {"price": 8.1}}},
                "2026-09-30": {"fuels": {"92": {"price": 7.9}}},
            }
        }
        lines = charts.build_lines(
            lambda: hist, ["江苏"], ["92"], "2026-10-01", "2026-10-31"
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual([p for p, _ in lines[0]["points"]], ["2026-10-01", "2026-10-03"])
        self.assertEqual(
            charts.build_lines(lambda: hist, ["江苏"], ["95"], "2026-10-01", "2026-10-31"),
            [],
        )

    def test_f09_summarize(self):
        lines = [
            {
                "label": "江苏 92#",
                "points": [
                    ("2026-10-01", 8.0),
                    ("2026-10-02", 8.2),
                    ("2026-10-03", 8.1),
                ],
            }
        ]
        s = charts.summarize_lines(lines)[0]
        self.assertEqual((s["first"], s["last"]), (8.0, 8.1))
        self.assertAlmostEqual(s["diff"], 0.1)
        self.assertEqual((s["min"], s["max"]), (8.0, 8.2))
        self.assertAlmostEqual(s["avg"], 8.1)


# ======================= AI 生图（图文同源） =======================


class TestGenImage(unittest.TestCase):
    def test_prompt_keeps_text_verbatim(self):
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 油价上涨提醒 🚨🚨\n⛽ 江苏油价（10-24）\n92号汽油：8.58 元/升（↑涨 0.32）"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("92号汽油：8.58 元/升（↑涨 0.32）", prompt)
        self.assertIn("江苏油价（10-24）", prompt)
        self.assertIn("油价上涨提醒", prompt)
        with self.assertRaises(genimage.GenImageError):
            genimage.prompt_from_text("   ")

    def test_oil1001_prompt_multi_countdown_lines(self):
        """F6：多省调价提醒的每一条倒计时行都进提示词（修复只取第一行的缺陷）。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 调价提醒 🚨🚨\n"
            "⛽ 江苏：距下次调价窗口（10月30日 24时）还有 1 天\n"
            "⛽ 广东：明晚 24 时调价窗口开启！要加油的今晚抓紧"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("江苏：距下次调价窗口（10月30日 24时）还有 1 天", prompt)
        self.assertIn("广东：明晚 24 时调价窗口开启！要加油的今晚抓紧", prompt)
        self.assertIn("第1行", prompt)
        self.assertIn("第2行", prompt)
        self.assertIn("无油价数据区", prompt)  # 无价格行时不画空面板

    def test_oil1008_prompt_forecast_pill_and_notice(self):
        """oil_1008：预测标注进数据行胶囊，「预计 ↓降约 X」绿色胶囊；每吨摘要进提示区。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 调价提醒 🚨🚨\n"
            "⛽ 江苏：明晚 24 时调价窗口开启！预计降价，等明晚降价后再加更划算\n"
            "92号汽油：现价 8.85 元/升（预计 ↓降约 0.30）\n"
            "0号柴油：现价 7.71 元/升（预计 ↓降约 0.33）\n"
            "⚡ 预计每吨下调约 382 元，以发改委公告为准"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("92号汽油：现价 8.85 元/升", prompt)
        self.assertIn("「预计 ↓降约 0.30」", prompt)  # 预测胶囊原文进提示词
        self.assertIn("绿色实色大号圆角胶囊", prompt)
        self.assertIn("第1行", prompt)
        self.assertIn("第2行", prompt)
        self.assertIn("2 行油价数据", prompt)  # 预测行归数据面板
        self.assertIn("⚡ 预计每吨下调约 382 元，以发改委公告为准", prompt)
        self.assertIn("4. 提示区", prompt)  # 每吨摘要归提示区
        self.assertIn("若含「下调」，用绿色加粗放大突出", prompt)

    def test_oil1012_pill_arrow_direction_uniform_down(self):
        """oil_1012：四行全为下跌时，胶囊箭头方向写死为统一向下；每行都要求文字写全。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 油价下跌提醒 🚨🚨\n"
            "⛽ 江苏油价（12-10）\n"
            "92号汽油：8.28 元/升（↓已降 0.35）\n"
            "95号汽油：9.05 元/升（↓已降 0.33）\n"
            "98号汽油：10.11 元/升（↓已降 0.40）\n"
            "0号柴油：7.35 元/升（↓已降 0.21）"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("方向统一", prompt)
        self.assertIn("绿色", prompt)
        # 四行胶囊描述都要写全文字、禁止只画箭头
        pill_lines = [ln for ln in prompt.splitlines() if "实色大号圆角胶囊" in ln]
        self.assertEqual(len(pill_lines), 4)
        for ln in pill_lines:
            self.assertIn("严禁只画箭头不写文字", ln)
            self.assertIn("向下的绿色箭头 ↓", ln)

    def test_oil1012_pill_arrow_direction_mixed_rows(self):
        """oil_1012：涨跌混合时逐行照抄原文方向，不写「统一」约束。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 油价播报 🚨🚨\n"
            "⛽ 江苏油价（12-10）\n"
            "92号汽油：8.58 元/升（↑涨 0.32）\n"
            "95号汽油：9.05 元/升（↓已降 0.33）\n"
            "98号汽油：10.11 元/升（↑涨 0.20）\n"
            "0号柴油：7.35 元/升（↓已降 0.21）"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("每一行胶囊的箭头方向必须与该行原文一致", prompt)
        self.assertNotIn("本图所有胶囊的箭头方向统一", prompt)
        pill_lines = [ln for ln in prompt.splitlines() if "实色大号圆角胶囊" in ln]
        self.assertEqual(len(pill_lines), 4)
        self.assertTrue(any("向上的红色箭头 ↑" in ln for ln in pill_lines))
        self.assertTrue(any("向下的绿色箭头 ↓" in ln for ln in pill_lines))

    def test_oil1012_countdown_calendar_icon(self):
        """oil_1012：底部倒计时区的日历图标写具体（台历 + 挂环），单行/多行都覆盖。"""
        from astrbot_plugin_oil_price.modules import genimage

        one = genimage.prompt_from_text(
            "🚨🚨 调价提醒 🚨🚨\n"
            "⛽ 江苏：距下次调价窗口（12月12日 24时）还有 2 天\n"
            "92号汽油：8.58 元/升（↑涨 0.32）"
        )
        self.assertIn("台历", one)
        self.assertIn("挂环", one)
        multi = genimage.prompt_from_text(
            "🚨🚨 调价提醒 🚨🚨\n"
            "⛽ 江苏：距下次调价窗口（12月12日 24时）还有 2 天\n"
            "⛽ 广东：明晚 24 时调价窗口开启！要加油的今晚抓紧"
        )
        self.assertIn("台历", multi)
        self.assertIn("挂环", multi)

    def test_oil1012_no_countdown_skipped(self):
        """oil_1012：无倒计时行时仍走「无倒计时区，跳过」分支，不画日历。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = (
            "🚨🚨 油价播报 🚨🚨\n"
            "⛽ 江苏油价（12-10）\n"
            "92号汽油：8.58 元/升（↑涨 0.32）\n"
            "⚡ 今日油价已更新"
        )
        prompt = genimage.prompt_from_text(text)
        self.assertIn("无倒计时区，跳过", prompt)
        self.assertNotIn("台历", prompt)

    def test_oil1012_prompt_price_column_left_aligned(self):
        """数据面板价格列必须左对齐：位数不同（7.99 / 10.56）时左边缘对齐（oil_1012）。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = "⛽ 江苏油价（12-10）\n92号汽油：7.99 元/升\n98号汽油：10.56 元/升"
        prompt = genimage.prompt_from_text(text)
        self.assertIn("价格数字必须左对齐", prompt)
        self.assertIn("严禁居中或右对齐", prompt)
        self.assertIn("三列", prompt)

    def test_oil1012_prompt_no_change_forbids_arrows(self):
        """数据行没有涨跌标注时，提示词明确禁止模型自行添加箭头/胶囊（oil_1012）。

        现场：12-10 是窗口日、价格行无涨跌，模型却自行画了箭头胶囊。
        """
        from astrbot_plugin_oil_price.modules import genimage

        text = "⛽ 江苏油价（12-10）\n92号汽油：7.99 元/升\n95号汽油：8.49 元/升"
        prompt = genimage.prompt_from_text(text)
        self.assertIn("严禁自行添加", prompt)
        self.assertNotIn("实色大号圆角胶囊", prompt)
        self.assertNotIn("涨跌胶囊：箭头方向和颜色", prompt)  # 硬性规则条目不下发

    def test_oil1012_prompt_with_change_keeps_pill(self):
        """有涨跌标注时仍下发胶囊指令（回归）。"""
        from astrbot_plugin_oil_price.modules import genimage

        text = "⛽ 江苏油价（12-09）\n92号汽油：7.99 元/升（↓已降 0.35）"
        prompt = genimage.prompt_from_text(text)
        self.assertIn("实色大号圆角胶囊", prompt)
        self.assertIn("绿色", prompt)
        self.assertIn("涨跌胶囊", prompt)
        self.assertNotIn("严禁自行添加任何箭头", prompt)

    def test_oil1012_forecast_and_official_rows_become_pills(self):
        """预测/公告口径的标注同样识别为涨跌胶囊（此前正则只认「预计」→ 画成灰色小字）。"""
        from astrbot_plugin_oil_price.modules import genimage

        for tag in ("预测", "公告"):
            text = f"⛽ 江苏油价（12-15）\n92号汽油：7.99 元/升（{tag} ↓降约 0.09）"
            prompt = genimage.prompt_from_text(text)
            self.assertIn("实色大号圆角胶囊", prompt)
            self.assertIn(f"「{tag} ↓降约 0.09」", prompt)
            self.assertIn("绿色", prompt)
            self.assertIn("严禁写成灰色或浅色小字", prompt)

    def test_oil1005_daily_style_rotation(self):
        """风格按天轮换（oil_1005）：同一天内所有海报同一风格；跨天才换，
        且与前一日不同。oil_1012 起按**风格名**记录当日所用风格。"""
        pl, _ctx, _cfg = make_plugin(name=self.id().split(".")[-1])
        s1 = pl._daily_style("2026-10-28")
        s2 = pl._daily_style("2026-10-28")  # 同日再取：不变
        self.assertEqual(s1, s2)
        st = pl._load_push_state()
        self.assertEqual(st["style_date"], "2026-10-28")
        name28 = st["style_name"]
        s3 = pl._daily_style("2026-10-29")  # 跨天：换且必与前一日不同
        self.assertNotEqual(s3, s1)
        st = pl._load_push_state()
        self.assertEqual(st["style_date"], "2026-10-29")
        self.assertNotEqual(st["style_name"], name28)
        s4 = pl._daily_style("2026-10-29")  # 当日仍不变
        self.assertEqual(s4, s3)

    def test_styles_and_random_no_repeat(self):
        """内置风格库仍为 5 条且字段完整；pick_style 不与上次重复。"""
        from astrbot_plugin_oil_price.modules import genimage

        self.assertEqual(len(genimage.STYLES), 5)
        names = [s["name"] for s in genimage.STYLES]
        for s in genimage.STYLES:
            self.assertTrue(s.get("name") and s.get("text"))
            self.assertGreaterEqual(len(s["text"]), 120)  # 内置风格描述已扩充
            # 风格描述不提涨跌符号，避免诱导模型臆造箭头/胶囊（oil_1012）
            self.assertNotIn("箭头", s["text"])
            self.assertNotIn("胶囊", s["text"])
        for last in (None, *names):
            for _ in range(30):
                picked = genimage.pick_style(genimage.STYLES, last)
                self.assertIn(picked["name"], names)
                if last:
                    self.assertNotEqual(picked["name"], last)

    def test_oil1012_gen_styles_default_builtin(self):
        """未配置 gen_styles 时回退内置 5 种风格，且全部启用（升级后行为不变）。"""
        from astrbot_plugin_oil_price.config import Prefs
        from astrbot_plugin_oil_price.modules import genimage

        prefs = Prefs(base_config())
        styles = prefs.gen_styles()
        self.assertEqual(len(styles), 5)
        self.assertEqual([s["name"] for s in styles], [s["name"] for s in genimage.STYLES])
        self.assertTrue(all(s["enabled"] for s in styles))
        self.assertEqual(len(prefs.gen_style_pool()), 5)
        # 显式空列表同样回退内置
        self.assertEqual(len(Prefs({"basic": {"gen_styles": []}}).gen_styles()), 5)
        # 非列表同样回退内置
        self.assertEqual(len(Prefs({"basic": {"gen_styles": "x"}}).gen_styles()), 5)

    def test_oil1012_gen_styles_clean(self):
        """风格列表清洗：空字段丢弃、重名去重、超长截断、条数上限 20。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(
            {
                "basic": {
                    "gen_styles": [
                        {"name": "  ", "text": "x"},  # 名称为空 → 丢弃
                        {"name": "A", "text": "  "},  # 提示词为空 → 丢弃
                        {"name": " A ", "text": "第一条"},  # 去空白后保留
                        {"name": "A", "text": "重复名"},  # 重名 → 只留第一条
                        {
                            "name": "B",
                            "text": "很长的提示词" * 200,
                            "enabled": False,
                        },
                    ]
                }
            }
        )
        styles = prefs.gen_styles()
        self.assertEqual([s["name"] for s in styles], ["A", "B"])
        self.assertEqual(styles[0]["text"], "第一条")
        self.assertTrue(styles[0]["enabled"])  # enabled 缺省视为 True
        self.assertFalse(styles[1]["enabled"])
        self.assertEqual(len(styles[1]["text"]), 600)  # 超长截断

        # 条数上限 20（超出丢弃）
        many = [{"name": f"风格{i}", "text": f"提示{i}"} for i in range(30)]
        capped = Prefs({"basic": {"gen_styles": many}}).gen_styles()
        self.assertEqual(len(capped), 20)
        self.assertEqual(capped[0]["name"], "风格0")
        self.assertEqual(capped[-1]["name"], "风格19")

    def test_oil1012_gen_style_pool_min_enabled(self):
        """勾选数不足 4 种时兜底返回全部风格（不阻断生图）。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(
            {
                "basic": {
                    "gen_styles": [
                        {"name": f"S{i}", "text": f"t{i}", "enabled": i < 3}
                        for i in range(5)
                    ]
                }
            }
        )
        pool = prefs.gen_style_pool()
        self.assertEqual(len(pool), 5)  # 兜底：全部风格
        # 勾选达标时只返回勾选的那些
        prefs2 = Prefs(
            {
                "basic": {
                    "gen_styles": [
                        {"name": f"S{i}", "text": f"t{i}", "enabled": i < 4}
                        for i in range(6)
                    ]
                }
            }
        )
        pool2 = prefs2.gen_style_pool()
        self.assertEqual(len(pool2), 4)
        self.assertTrue(all(s["enabled"] for s in pool2))

    def test_oil1012_gen_styles_web_update(self):
        """设置页提交风格：勾选不足 4 种 / 非法条目报错且不写配置；正常提交写入 basic。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(base_config())
        payload = self._valid_push_payload()
        # 勾选 3 种 → 报错、不写配置
        payload["gen_styles"] = [
            {"name": f"S{i}", "text": f"t{i}", "enabled": i < 3} for i in range(4)
        ]
        errs = prefs.apply_web_update(payload)
        self.assertTrue(errs)
        self.assertTrue(any("至少勾选 4 种" in e for e in errs))
        self.assertNotIn("gen_styles", prefs.config["basic"])

        # 正常提交 → 写入 basic 段
        payload["gen_styles"] = [
            {"name": f"S{i}", "text": f"t{i}", "enabled": True} for i in range(4)
        ]
        self.assertEqual(prefs.apply_web_update(payload), [])
        saved = prefs.config["basic"]["gen_styles"]
        self.assertEqual(len(saved), 4)
        self.assertTrue(all(s["enabled"] for s in saved))
        self.assertEqual(len(prefs.gen_style_pool()), 4)

        # 非法条目：空名称 / 重名 / 非列表 / 超 20 条
        bad_cases = (
            ([{"name": "", "text": "t"}] * 4, "名称与提示词"),
            ([{"name": "X", "text": "t"}] * 4, "重复"),
            ("not-a-list", "列表"),
            ([{"name": f"N{i}", "text": "t"} for i in range(21)], "最多"),
        )
        for bad, expect in bad_cases:
            p2 = Prefs(base_config())
            pay = self._valid_push_payload()
            pay["gen_styles"] = bad
            errs2 = p2.apply_web_update(pay)
            self.assertTrue(any(expect in e for e in errs2), (bad, errs2))
            self.assertNotIn("gen_styles", p2.config["basic"])

        # 页面未提交该键（旧页面缓存）→ 不校验、不写入，保持原样
        p3 = Prefs(base_config())
        self.assertEqual(p3.apply_web_update(self._valid_push_payload()), [])
        self.assertNotIn("gen_styles", p3.config["basic"])

    def test_oil1012_daily_style_by_name(self):
        """当日风格按名称记录：同日不变、跨天不与前一日重复；
        当日风格被删除或取消勾选时立即重挑。"""
        cfg = base_config()
        cfg["basic"]["gen_styles"] = [
            {"name": f"风格{i}", "text": f"提示词{i}", "enabled": True} for i in range(5)
        ]
        pl, _ctx, _cfg = make_plugin(name=self.id().split(".")[-1], config=cfg)

        s1 = pl._daily_style("2026-12-01")
        st = pl._load_push_state()
        self.assertEqual(st["style_date"], "2026-12-01")
        name1 = st["style_name"]
        self.assertIn(name1, [f"风格{i}" for i in range(5)])
        self.assertEqual(s1, f"提示词{name1[-1]}")
        self.assertEqual(pl._daily_style("2026-12-01"), s1)  # 同日不变

        # 跨天：必与前一日不同
        prev = name1
        for day in range(2, 9):
            date = f"2026-12-{day:02d}"
            pl._daily_style(date)
            st = pl._load_push_state()
            self.assertEqual(st["style_date"], date)
            self.assertNotEqual(st["style_name"], prev)
            prev = st["style_name"]

        # 当日风格被取消勾选 → 同日立即重挑（不再用旧风格）
        st = pl._load_push_state()
        cur, cur_date = st["style_name"], st["style_date"]
        cfg["basic"]["gen_styles"] = [
            {
                "name": f"风格{i}",
                "text": f"提示词{i}",
                "enabled": i != int(cur[-1]),
            }
            for i in range(5)
        ]
        txt = pl._daily_style(cur_date)
        st2 = pl._load_push_state()
        self.assertNotEqual(st2["style_name"], cur)
        self.assertNotEqual(txt, f"提示词{cur[-1]}")

        # 当日风格被整条删除 → 同日立即重挑
        cur2, cur_date2 = st2["style_name"], st2["style_date"]
        cfg["basic"]["gen_styles"] = [
            {"name": f"风格{i}", "text": f"提示词{i}", "enabled": True}
            for i in range(5)
            if f"风格{i}" != cur2
        ]
        txt2 = pl._daily_style(cur_date2)
        st3 = pl._load_push_state()
        self.assertNotEqual(st3["style_name"], cur2)
        self.assertNotEqual(txt2, f"提示词{cur2[-1]}")

    def test_oil1012_pick_style_exclude_last_name(self):
        """genimage.pick_style：排除上次风格名；池空返回 None；只剩一种时直接用它。"""
        from astrbot_plugin_oil_price.modules import genimage

        pool = [
            {"name": "A", "text": "a", "enabled": True},
            {"name": "B", "text": "b", "enabled": True},
            {"name": "C", "text": "c", "enabled": True},
        ]
        for last in ("A", "B", "C", None):
            for _ in range(30):
                picked = genimage.pick_style(pool, last)
                self.assertIn(picked["name"], ("A", "B", "C"))
                if last:
                    self.assertNotEqual(picked["name"], last)
        # 池为空 → None（调用方兜底）
        self.assertIsNone(genimage.pick_style([], "A"))
        self.assertIsNone(genimage.pick_style(None, None))
        # 只剩一种风格时无法避开重复，直接用它
        one = [{"name": "A", "text": "a", "enabled": True}]
        self.assertEqual(genimage.pick_style(one, "A")["name"], "A")

    def test_prefs_push_weekdays_multi(self):
        """每周推送日多选（oil_1014）：列表升序去重；旧单值兼容；空/非法回退默认。"""
        from astrbot_plugin_oil_price.config import Prefs

        p = Prefs(
            {
                "basic": {
                    "push_frequency": "weekly",
                    "push_weekdays": [4, 0, 2, 0, 9, "x"],
                }
            }
        )
        self.assertEqual(p.push_weekdays(), [0, 2, 4])
        self.assertEqual(p.push_weekday(), 0)  # 旧接口返回首个
        self.assertEqual(Prefs({"basic": {"push_weekday": 3}}).push_weekdays(), [3])
        self.assertEqual(Prefs({"basic": {"push_weekdays": []}}).push_weekdays(), [0])
        self.assertEqual(Prefs({"basic": {"push_weekdays": "bad"}}).push_weekdays(), [0])

    def test_prefs_push_weekdays_web_update(self):
        """Web 保存：push_weekdays 落盘并同步旧键；weekly 空选/非法值报错。"""
        from astrbot_plugin_oil_price.config import Prefs

        payload = {
            "provinces": ["江苏"],
            "default_fuels": ["92"],
            "push_hour": 9,
            "push_minute": 0,
            "push_frequency": "weekly",
            "push_weekdays": [0, 2, 4],
        }
        cfg = {"basic": {}, "api": {}}
        self.assertEqual(Prefs(cfg).apply_web_update(payload), [])
        self.assertEqual(cfg["basic"]["push_weekdays"], [0, 2, 4])
        self.assertEqual(cfg["basic"]["push_weekday"], 0)

        errs = Prefs({"basic": {}, "api": {}}).apply_web_update(
            dict(payload, push_weekdays=[])
        )
        self.assertTrue(any("至少选择一天" in e for e in errs))

        errs3 = Prefs({"basic": {}, "api": {}}).apply_web_update(
            dict(payload, push_weekdays=[0, 9])
        )
        self.assertTrue(any("0~6" in e for e in errs3))

    def test_prefs_push_rows_inherit_weekdays_multi(self):
        """目标行未单独设置频率时继承全局多选周几。"""
        from astrbot_plugin_oil_price.config import Prefs

        cfg = {
            "basic": {
                "push_frequency": "weekly",
                "push_weekdays": [1, 3],
                "push_group_targets": [
                    {"id": "10001", "frequency": "", "time": "", "limit": None}
                ],
            }
        }
        rows = Prefs(cfg).push_rows()
        self.assertEqual(rows[0]["frequency"], "weekly")
        self.assertEqual(rows[0]["weekdays"], [1, 3])
        self.assertEqual(rows[0]["weekday"], 1)

    def test_prefs_push_fields(self):
        from astrbot_plugin_oil_price.config import Prefs

        p = Prefs(
            {
                "basic": {
                    "push_frequency": "weekly",
                    "push_weekday": 5,
                    "change_remind_days": 2,
                }
            }
        )
        self.assertEqual(p.push_frequency(), "weekly")
        self.assertEqual(p.push_weekday(), 5)
        self.assertEqual(p.change_remind_days(), 2)
        self.assertFalse(p.auto_provinces())
        p2 = Prefs(
            {
                "basic": {
                    "push_frequency": "bad",
                    "push_weekday": 9,
                    "change_remind_days": 7,
                }
            }
        )
        self.assertEqual(p2.push_frequency(), "daily")
        self.assertEqual(p2.push_weekday(), 0)
        self.assertEqual(p2.change_remind_days(), 1)

    def test_oil1001_on_change_migration(self):
        """F5：旧值 on_change 读取与 Web 提交均自动迁移为 off。"""
        from astrbot_plugin_oil_price.config import Prefs

        self.assertEqual(
            Prefs({"basic": {"push_frequency": "on_change"}}).push_frequency(), "off"
        )
        self.assertEqual(
            Prefs({"basic": {"push_frequency": "off"}}).push_frequency(), "off"
        )
        prefs = Prefs(base_config())
        payload = self._valid_push_payload()
        payload["push_frequency"] = "on_change"
        self.assertEqual(prefs.apply_web_update(payload), [])
        self.assertEqual(prefs.config["basic"]["push_frequency"], "off")
        payload["push_frequency"] = "sometimes"
        self.assertTrue(any("推送频率" in e for e in prefs.apply_web_update(payload)))

    def test_oil1001_auto_provinces_web_roundtrip(self):
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(base_config())
        payload = self._valid_push_payload()
        payload["auto_provinces"] = True
        self.assertEqual(prefs.apply_web_update(payload), [])
        self.assertTrue(prefs.config["basic"]["auto_provinces"])
        rebuilt = Prefs(prefs.config)
        self.assertTrue(rebuilt.auto_provinces())
        self.assertTrue(rebuilt.web_payload()["auto_provinces"])

    @staticmethod
    def _valid_push_payload():
        return {
            "provinces": ["江苏"],
            "push_hour": 9,
            "push_minute": 0,
            "push_frequency": "off",
            "change_remind_days": 1,
            "monthly_push": True,
            "push_private_targets": [],
            "push_group_targets": [
                {"id": "10001", "frequency": "", "time": "", "limit": None}
            ],
            "user_daily_limit": 5,
            "default_fuels": ["92"],
            "app_key": "k",
        }

    def test_gen_fields_defaults_and_roundtrip(self):
        """生图行为参数：开关/缓存默认开、超时默认 180；保存后写入 basic 段。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(base_config())
        self.assertTrue(prefs.gen_enable())
        self.assertTrue(prefs.gen_cache())
        self.assertEqual(prefs.gen_timeout(), 180)
        payload = self._valid_push_payload()
        payload["gen_enable"] = False
        payload["gen_cache"] = False
        payload["gen_timeout"] = 300
        self.assertEqual(prefs.apply_web_update(payload), [])
        rebuilt = Prefs(prefs.config)
        self.assertFalse(rebuilt.gen_enable())
        self.assertFalse(rebuilt.gen_cache())
        self.assertEqual(rebuilt.gen_timeout(), 300)
        web = rebuilt.web_payload()
        self.assertFalse(web["gen_enable"])
        self.assertFalse(web["gen_cache"])
        self.assertEqual(web["gen_timeout"], 300)
        # 三个生图参数落到 basic 段（不再是接口配置段）
        basic = prefs.config.get("basic", {})
        self.assertFalse(basic.get("gen_enable"))
        self.assertFalse(basic.get("gen_cache"))
        self.assertEqual(basic.get("gen_timeout"), 300)
        # 页面不再有模型/供应商覆盖项
        self.assertNotIn("gen_model", web)
        self.assertNotIn("gen_provider", web)

    def test_gen_fields_read_basic_first_fallback_api(self):
        """生图参数优先读 basic 段；旧配置仍在 api 段时按旧值继续生效。"""
        from astrbot_plugin_oil_price.config import Prefs

        # 旧配置（api 段）继续生效
        old = Prefs(
            {
                "api": {"gen_enable": False, "gen_cache": False, "gen_timeout": 90},
                "basic": {},
            }
        )
        self.assertFalse(old.gen_enable())
        self.assertFalse(old.gen_cache())
        self.assertEqual(old.gen_timeout(), 90)
        # basic 段优先于 api 段
        new = Prefs(
            {
                "api": {"gen_enable": False, "gen_cache": False, "gen_timeout": 90},
                "basic": {"gen_enable": True, "gen_cache": True, "gen_timeout": 240},
            }
        )
        self.assertTrue(new.gen_enable())
        self.assertTrue(new.gen_cache())
        self.assertEqual(new.gen_timeout(), 240)
        # 两段都没有 → 默认值
        empty = Prefs({"basic": {}, "api": {}})
        self.assertTrue(empty.gen_enable())
        self.assertTrue(empty.gen_cache())
        self.assertEqual(empty.gen_timeout(), 180)

    def test_gen_fields_save_keeps_old_api_keys(self):
        """保存只写 basic 段，api 段里已有的旧键不删（不破坏用户数据）。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(
            {"api": {"gen_enable": False, "gen_cache": False, "gen_timeout": 120}}
        )
        payload = self._valid_push_payload()
        payload["gen_enable"] = True
        payload["gen_cache"] = True
        payload["gen_timeout"] = 300
        self.assertEqual(prefs.apply_web_update(payload), [])
        self.assertTrue(prefs.config["basic"]["gen_enable"])
        self.assertTrue(prefs.config["basic"]["gen_cache"])
        self.assertEqual(prefs.config["basic"]["gen_timeout"], 300)
        # api 段旧值原样保留
        self.assertFalse(prefs.config["api"]["gen_enable"])
        self.assertFalse(prefs.config["api"]["gen_cache"])
        self.assertEqual(prefs.config["api"]["gen_timeout"], 120)
        # basic 段优先，旧值不生效
        self.assertTrue(prefs.gen_enable())
        self.assertTrue(prefs.gen_cache())
        self.assertEqual(prefs.gen_timeout(), 300)

    def test_gen_model_provider_overrides_removed(self):
        """模型/供应商覆盖项已彻底删除：配置里残留旧键也不再生效。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs({"api": {"gen_model": "qwen-image-3.0", "gen_provider": "gemini"}})
        self.assertFalse(hasattr(prefs, "gen_model"))
        self.assertFalse(hasattr(prefs, "gen_provider"))
        web = prefs.web_payload()
        self.assertNotIn("gen_model", web)
        self.assertNotIn("gen_provider", web)
        # 旧键不参与保存，也不被清掉（保留用户数据，但不再读取）
        self.assertEqual(prefs.apply_web_update(self._valid_push_payload()), [])
        self.assertEqual(prefs.config["api"]["gen_model"], "qwen-image-3.0")
        self.assertEqual(prefs.config["api"]["gen_provider"], "gemini")
        self.assertNotIn("gen_model", prefs.config.get("basic", {}))
        self.assertNotIn("gen_provider", prefs.config.get("basic", {}))

    def test_gen_timeout_out_of_range_rejected(self):
        """超时越界：给出错误提示并拒绝本次提交。"""
        from astrbot_plugin_oil_price.config import Prefs

        prefs = Prefs(base_config())
        payload = self._valid_push_payload()
        payload["gen_timeout"] = 10
        errors = prefs.apply_web_update(payload)
        self.assertTrue(any("生图超时" in e for e in errors))
        payload["gen_timeout"] = 9999
        errors = prefs.apply_web_update(payload)
        self.assertTrue(any("生图超时" in e for e in errors))
        payload["gen_timeout"] = "abc"
        errors = prefs.apply_web_update(payload)
        self.assertTrue(any("生图超时" in e for e in errors))
        # 越界值不落盘
        self.assertEqual(prefs.config.get("basic", {}).get("gen_timeout"), None)

    def test_gen_timeout_reader_clamps_to_default(self):
        """读取时越界回退默认 180（脏配置不炸）。"""
        from astrbot_plugin_oil_price.config import Prefs

        self.assertEqual(Prefs({"api": {"gen_timeout": 5}}).gen_timeout(), 180)
        self.assertEqual(Prefs({"api": {"gen_timeout": 5000}}).gen_timeout(), 180)
        self.assertEqual(Prefs({"api": {"gen_timeout": "x"}}).gen_timeout(), 180)
        self.assertEqual(Prefs({"api": {"gen_timeout": 60}}).gen_timeout(), 60)

    def test_oil1002_norm_provs_canonical_order(self):
        """多省行序按省份表归一：与输入顺序解耦（缓存共享的前提）。"""
        norm = plugin_main.OilPricePlugin._norm_provs
        self.assertEqual(norm(["上海", "广东", "江苏"]), ["广东", "江苏", "上海"])
        self.assertEqual(norm(["江苏"]), ["江苏"])
        self.assertEqual(norm(["广东", "江苏"]), norm(["江苏", "广东"]))

    def test_oil1002_flat_notice_deterministic(self):
        """持平日提示语按（日期, 省份）确定选取：当天内文本稳定可作缓存键。"""
        flat = {
            "fuels": {
                "92": {"price": 8.0, "before": 8.0, "change": 0.0, "pct": 0.0},
                "95": {"price": 8.6, "before": 8.6, "change": 0.0, "pct": 0.0},
                "98": {"price": 9.9, "before": 9.9, "change": 0.0, "pct": 0.0},
                "0": {"price": 7.7, "before": 7.7, "change": 0.0, "pct": 0.0},
            },
            "next_change_time": "",
        }
        t1 = reporting.build_text_report("江苏", flat)
        t2 = reporting.build_text_report("江苏", flat)
        self.assertEqual(t1, t2)
        notice_line = [ln for ln in t1.splitlines() if "💡" in ln][0]
        self.assertTrue(any(n in notice_line for n in reporting.FLAT_NOTICES))


# ======================= 生图服务对接（外部生图插件 API v1） =======================


class TestGenService(unittest.IsolatedAsyncioTestCase):
    """modules/genservice：提交任务 → 等结果 → 落盘的契约与错误处理。"""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="oil_genservice_")
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)

    async def _gen(self, service, prompt="提示词", **kw):
        kw.setdefault("out_dir", self.td)
        kw.setdefault("name", "poster.png")
        return await genservice.generate(service, prompt, **kw)

    # ---------- 服务解析 ----------

    async def test_resolve_service_installed_and_activated(self):
        svc = FakeImageService()
        ctx = MockContext(gen_service=svc)
        self.assertIs(await genservice.resolve_service(ctx), svc)
        self.assertEqual(ctx.star_cls.api_versions, [1])  # 只请求协议版本 1

    async def test_resolve_service_not_installed(self):
        ctx = MockContext(gen_service=FakeImageService(), gen_installed=False)
        self.assertIsNone(await genservice.resolve_service(ctx))

    async def test_resolve_service_not_activated(self):
        ctx = MockContext(gen_service=FakeImageService(), gen_activated=False)
        self.assertIsNone(await genservice.resolve_service(ctx))

    async def test_resolve_service_fallback_via_get_all_stars(self):
        """没有 get_registered_star 时按 name 遍历已加载插件兜底。"""
        svc = FakeImageService()
        ctx = MockContext(gen_service=svc)
        ctx.get_registered_star = None  # 触发兜底分支
        self.assertIs(await genservice.resolve_service(ctx), svc)

    async def test_resolve_service_without_context(self):
        self.assertIsNone(await genservice.resolve_service(None))

    async def test_resolve_service_new_api_require(self):
        """对方 v4.2.0+：优先走 context.service.require(provider, service_id)。"""
        svc = FakeImageService()
        ctx = MockContext(gen_service=FakeImageService())
        ctx.service = FakeServiceRegistry(svc)
        self.assertIs(await genservice.resolve_service(ctx), svc)
        self.assertEqual(
            ctx.service.required,
            [(genservice.SERVICE_PROVIDER, genservice.SERVICE_ID)],
        )
        self.assertTrue(genservice.service_available(ctx))

    async def test_resolve_service_new_api_unavailable_falls_back(self):
        """新 API require 失败（服务未发布）→ 回退旧 API 注册表。"""
        legacy = FakeImageService()
        ctx = MockContext(gen_service=legacy)
        ctx.service = FakeServiceRegistry(None)
        self.assertIs(await genservice.resolve_service(ctx), legacy)
        self.assertTrue(genservice.service_available(ctx))

    def test_service_available_false_when_nothing(self):
        ctx = MockContext(gen_service=FakeImageService(), gen_installed=False)
        ctx.service = FakeServiceRegistry(None)
        self.assertFalse(genservice.service_available(ctx))
        self.assertFalse(genservice.service_available(None))

    # ---------- 提交与参数 ----------

    async def test_submit_arguments_and_wait(self):
        svc = FakeImageService()
        await self._gen(svc, "画一张海报")
        self.assertEqual(len(svc.submits), 1)
        kw = svc.submits[0]
        self.assertEqual(kw["plugin_id"], "astrbot_plugin_oil_price")
        self.assertEqual(kw["plugin_name"], "油价插件")
        self.assertEqual(kw["prompt"], "画一张海报")
        self.assertEqual(kw["image_count"], 1)
        self.assertEqual(kw["aspect_ratio"], "3:4")
        self.assertFalse(kw["use_rate_limit"])
        self.assertIsNone(kw["umo"])

    async def test_submit_has_no_provider_or_model(self):
        """供应商与模型由生图插件自行路由：submit 入参里不含这两个键。"""
        svc = FakeImageService()
        await self._gen(svc, "p")
        kw = svc.submits[0]
        self.assertNotIn("provider", kw)
        self.assertNotIn("model", kw)

    # ---------- 成功路径 ----------

    async def test_success_copies_local_image(self):
        svc = FakeImageService()
        path = await self._gen(svc)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(os.path.basename(path), "poster.png")
        self.assertGreaterEqual(os.path.getsize(path), 1024)
        # 落盘内容与源图一致（真拷贝，不是同一路径）
        self.assertNotEqual(os.path.abspath(path), os.path.abspath(svc.src_image))
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(b"\x89PNG"))

    async def test_partial_success_accepted(self):
        svc = FakeImageService(mode="partial_success")
        path = await self._gen(svc)
        self.assertTrue(os.path.isfile(path))

    async def test_no_tmp_file_left_behind(self):
        svc = FakeImageService()
        path = await self._gen(svc)
        self.assertFalse(os.path.exists(path + ".tmp"))

    async def test_source_too_small_rejected(self):
        small = os.path.join(self.td, "small.png")
        Path(small).write_bytes(b"\x89PNG" + b"0" * 10)
        svc = FakeImageService(src_image=small)
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc)
        self.assertIn("过小", str(cm.exception))

    # ---------- URL 兜底 ----------

    async def test_url_fallback_downloads(self):
        svc = FakeImageService(mode="url_only", image_url="https://cdn.example.com/a.png")
        payload = b"\x89PNG\r\n\x1a\n" + b"0" * 2000
        with mock.patch.object(
            genservice, "guarded_request", return_value=(200, payload)
        ) as g:
            path = await self._gen(svc)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(os.path.getsize(path), len(payload))
        self.assertEqual(g.call_args[0][0], "cdn.example.com")
        self.assertEqual(g.call_args[0][1], "GET")

    async def test_url_fallback_rejects_non_https(self):
        svc = FakeImageService(mode="url_only", image_url="http://cdn.example.com/a.png")
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc)
        self.assertIn("https", str(cm.exception))

    async def test_url_fallback_http_error(self):
        svc = FakeImageService(mode="url_only", image_url="https://cdn.example.com/a.png")
        with mock.patch.object(genservice, "guarded_request", return_value=(404, b"")):
            with self.assertRaises(genservice.GenServiceError) as cm:
                await self._gen(svc)
        self.assertIn("404", str(cm.exception))

    # ---------- 失败与错误码 ----------

    async def test_failed_task_raises_with_error_detail(self):
        svc = FakeImageService(mode="failed")
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc)
        self.assertIn("生成失败", str(cm.exception))

    async def test_task_without_image_raises(self):
        svc = FakeImageService()
        svc.mode = "ok"
        svc.src_image = ""  # 记录里既无 paths 也无 urls
        svc._record = lambda: {
            "task_id": svc.task_id,
            "status": "succeeded",
            "image_paths": [],
            "image_urls": [],
        }
        with self.assertRaises(genservice.GenServiceError):
            await self._gen(svc)

    async def test_queue_full_fails_without_retry(self):
        svc = FakeImageService(
            mode="error", error_code="queue_full", error_message="队列已满"
        )
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc)
        self.assertIn("queue_full", str(cm.exception))
        self.assertEqual(len(svc.submits), 1)  # 不重试
        self.assertEqual(svc.ready_calls, 0)

    async def test_not_ready_waits_then_retries_once(self):
        svc = FakeImageService(mode="not_ready")
        path = await self._gen(svc)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(len(svc.submits), 2)  # 重试一次
        self.assertEqual(svc.ready_calls, 1)

    async def test_service_closed_fails(self):
        svc = FakeImageService(
            mode="error", error_code="service_closed", error_message="服务已关闭"
        )
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc)
        self.assertIn("service_closed", str(cm.exception))

    async def test_permission_error_wrapped(self):
        class Denied(FakeImageService):
            async def submit(self, **kwargs):
                raise PermissionError("无权访问该任务")

        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(Denied())
        self.assertIn("无权访问该任务", str(cm.exception))

    async def test_timeout_cancels_task(self):
        svc = FakeImageService(mode="timeout")
        with self.assertRaises(genservice.GenServiceError) as cm:
            await self._gen(svc, timeout=1)
        self.assertIn("超时", str(cm.exception))
        self.assertEqual(svc.cancelled, [svc.task_id])  # 超时后尽力取消

    # ---------- 文件名安全 ----------

    async def test_illegal_name_rejected(self):
        svc = FakeImageService()
        for bad in ("", "..", "../evil.png", os.path.abspath("x.png")):
            with self.assertRaises(genservice.GenServiceError):
                await self._gen(svc, name=bad)
        self.assertEqual(svc.submits, [])  # 校验在提交之前

    async def test_empty_prompt_rejected(self):
        svc = FakeImageService()
        with self.assertRaises(genservice.GenServiceError):
            await self._gen(svc, "   ")
        self.assertEqual(svc.submits, [])

    async def test_none_service_rejected(self):
        with self.assertRaises(genservice.GenServiceError):
            await self._gen(None)


# ======================= 指令 + 推送 + WebAPI（异步） =======================


class AsyncPluginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        name = self.id().split(".")[-1]
        self.plugin, self.ctx, self.cfg = make_plugin(name=name)
        self.fetch_patcher = mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=lambda prov, key: fake_price_data(8.05 if prov == "上海" else 8.09),
        )
        self.gen_patcher = mock.patch.object(
            plugin_main.genservice, "generate", _fake_genservice_generate
        )
        # 调价预测统一打桩：默认无预测（中性文案）；预测内容用例自行覆盖
        self.fc_patcher = mock.patch.object(
            plugin_main.forecast, "get_today_forecast", side_effect=lambda today: None
        )
        self.fetch_patcher.start()
        self.gen_patcher.start()
        self.fc_patcher.start()

    async def asyncTearDown(self):
        self.fetch_patcher.stop()
        self.gen_patcher.stop()
        self.fc_patcher.stop()
        for t in self.plugin._tasks:
            t.cancel()

    # ---------- 指令（TC-A） ----------
    async def test_a01_oil_price_with_province(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.oil_price_cmd(ev, "广东"))
        self.assertIn("广东", out[0]["text"])
        self.assertIn("92号", out[0]["text"])

    async def test_a02_oil_price_default_multi(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.oil_price_cmd(ev, ""))
        self.assertIn("【江苏】", out[0]["text"])
        self.assertIn("【上海】", out[0]["text"])

    async def test_a03_oil_price_fetch_error(self):
        ev = MockEvent()
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=RuntimeError("接口炸了"),
        ):
            out = await run_cmd(self.plugin.oil_price_cmd(ev, "广东"))
        self.assertIn("失败", out[0]["text"])

    async def test_a04_today_single_province_image(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.today_cmd(ev, "广东"))
        self.assertEqual(out[-1]["type"], "chain")

    async def test_a05_today_default_multi_image(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.today_cmd(ev, ""))
        self.assertEqual(out[-1]["type"], "chain")

    async def test_a05b_today_multi_province_args(self):
        seen = []
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=lambda prov, key: (seen.append(prov), fake_price_data(8.09))[1],
        ):
            ev = MockEvent(message_str="今日油价 广东 上海")
            out = await run_cmd(self.plugin.today_cmd(ev, ""))
        self.assertEqual(out[-1]["type"], "chain")
        self.assertIn("广东", seen)
        self.assertIn("上海", seen)
        self.assertNotIn("江苏", seen)

    async def test_a05c_today_single_arg_still_works(self):
        seen = []
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=lambda prov, key: (seen.append(prov), fake_price_data(8.09))[1],
        ):
            ev = MockEvent(message_str="今日油价 广东")
            out = await run_cmd(self.plugin.today_cmd(ev, ""))
        self.assertEqual(out[-1]["type"], "chain")
        self.assertEqual(seen, ["广东"])

    async def test_a06_today_render_fail_text_fallback(self):
        """单省出图失败：回退完整多行报告（不再是速览挤一行）+ 失败提示。"""
        ev = MockEvent()
        with mock.patch.object(
            plugin_main.genservice, "generate", side_effect=RuntimeError("生图平台不可用")
        ):
            out = await run_cmd(self.plugin.today_cmd(ev, "广东"))
        text = out[-1]["text"]
        self.assertIn("广东油价", text)
        self.assertIn("92号", text)
        self.assertIn("\n", text)  # 完整报告按油号分行
        self.assertNotIn("今日油价速览", text)
        self.assertIn("海报生成失败", text)

    async def test_a06b_today_render_fail_multi_keeps_summary(self):
        """多省出图失败：仍用紧凑速览 + 失败提示。"""
        ev = MockEvent()
        with mock.patch.object(
            plugin_main.genservice, "generate", side_effect=RuntimeError("生图平台不可用")
        ):
            out = await run_cmd(self.plugin.today_cmd(ev, ""))
        text = out[-1]["text"]
        self.assertIn("今日油价速览", text)
        self.assertIn("【江苏】", text)
        self.assertIn("海报生成失败", text)

    async def test_a06c_push_report_fail_single_prov_full_text(self):
        """单省推送出图失败：回退完整报告而非速览（oil_1001 修复）。"""
        with mock.patch.object(
            plugin_main.genservice, "generate", side_effect=RuntimeError("403")
        ):
            await self.plugin._push_report(
                [("江苏", fake_price_data(8.09))], self.plugin.prefs.push_rows()
            )
        parts = self.ctx.sent_messages[0][1].chain
        text = parts[0].text
        self.assertIn("江苏油价", text)
        self.assertNotIn("今日油价速览", text)
        self.assertIn("海报生成失败", text)

    async def test_a06d_today_fallback_uses_window_mode(self):
        """窗口日回退文字按 forecast 口径（价格行不带已涨/已降）。

        oil_1012 修复：回退分支此前漏传 mode_info，口径漂移成 last，把上一轮
        （十几天前）的涨跌挂到了当天价格行上。
        """
        data = fake_price_data(8.09, -0.35, before_days_ago=1)
        # 生效日=明天 → 窗口日=今天（days==0），与 last 口径的 ≤2 天条件同时成立，
        # 只有正确传了 mode_info 才不会出现「已降」
        data["next_change_time"] = (datetime.now().date() + timedelta(days=1)).strftime(
            "%Y%m%d"
        )
        with (
            mock.patch.object(plugin_main.datasource, "fetch_province", return_value=data),
            mock.patch.object(
                plugin_main.forecast, "get_today_forecast", return_value=None
            ),
            mock.patch.object(
                plugin_main.genservice, "generate", side_effect=RuntimeError("生图不可用")
            ),
        ):
            out = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        text = out[-1]["text"]
        self.assertIn("海报生成失败", text)
        self.assertIn("广东油价", text)
        self.assertNotIn("已降", text)
        self.assertNotIn("已涨", text)

    async def test_a06e_today_fallback_keeps_last_mode(self):
        """调价 ≤2 天且非窗口日：回退文字仍按 last 口径带涨跌标注（回归）。"""
        data = fake_price_data(8.09, -0.35, before_days_ago=1)  # 下次窗口 +5 天
        with (
            mock.patch.object(plugin_main.datasource, "fetch_province", return_value=data),
            mock.patch.object(
                plugin_main.genservice, "generate", side_effect=RuntimeError("生图不可用")
            ),
        ):
            out = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        text = out[-1]["text"]
        self.assertIn("海报生成失败", text)
        self.assertIn("已降", text)

    # ---------- oil_1007：查询与推送文案分型 ----------

    @staticmethod
    def _capturing_gen(seen: dict):
        """包一层记录提示词的假生图，便于断言海报文案。"""

        async def capture(service=None, prompt="", *, out_dir="/tmp", name="g.png", **kw):
            seen["prompt"] = prompt
            return await _fake_genservice_generate(
                service, prompt, out_dir=out_dir, name=name
            )

        return capture

    async def test_oil1007_today_poster_neutral(self):
        """/今日油价 海报文案走中性播报（oil_1007）：提示词不含警报标题与 ⚡。"""
        seen = {}
        with mock.patch.object(
            plugin_main.genservice, "generate", self._capturing_gen(seen)
        ):
            out = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        self.assertEqual(out[-1]["type"], "chain")
        prompt = seen["prompt"]
        self.assertIn("广东油价", prompt)
        self.assertNotIn("油价上涨提醒", prompt)
        self.assertNotIn("上调！", prompt)  # 中性文案无 ⚡ 提示（模板图标说明除外）
        self.assertIn("超大号加粗标题字「今日油价」", prompt)  # 海报标题不再是警报样式

    async def test_oil1007_today_fallback_neutral(self):
        """查询出图失败回退文字同样中性：不带警报标题与 ⚡ 提示。"""
        with mock.patch.object(
            plugin_main.genservice, "generate", side_effect=RuntimeError("x")
        ):
            out = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        text = out[-1]["text"]
        self.assertIn("广东油价", text)
        self.assertNotIn("提醒", text)
        self.assertNotIn("⚡", text)

    async def test_oil1007_push_keeps_alarm(self):
        """同样涨跌数据走推送路径：仍带「油价上涨提醒」警报标题与 ⚡ 提示。"""
        seen = {}
        with mock.patch.object(
            plugin_main.genservice, "generate", self._capturing_gen(seen)
        ):
            await self.plugin._push_report(
                [("广东", fake_price_data())], self.plugin.prefs.push_rows()
            )
        self.assertIn("油价上涨提醒", seen["prompt"])
        self.assertIn("⚡", seen["prompt"])

    # ---------- oil_1002：当日生图缓存 ----------

    def _counting_gen(self, calls: list):
        """包一层计数假的生图实现，返回可 patch 的函数。"""

        async def fake(service=None, prompt="", *, out_dir=None, name="g.png", **kw):
            calls.append(name)
            return await _fake_genservice_generate(
                service, prompt, out_dir=out_dir, name=name
            )

        return fake

    async def test_oil1002_hit_skips_gen_and_wait(self):
        """同日同省两次查询：只真实生图 1 次；第二次无等待语、直接发图。"""
        calls = []
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            out1 = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
            out2 = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["type"] for r in out1], ["plain", "chain"])  # 首次有等待语
        self.assertEqual([r["type"] for r in out2], ["chain"])  # 命中：无等待语直接发图
        meta = calls[0] + ".meta.json"
        self.assertTrue(os.path.isfile(os.path.join(plugin_main.TMP_DIR, meta)))

    async def test_oil1002_push_and_query_share_cache(self):
        """oil_1007 起推送（警报）与查询（中性）文案分型：涨跌日不再共用海报，
        各自真实生图一次；同 kind 重复才命中各自缓存。"""
        calls = []
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            await self.plugin._push_report(
                [("江苏", fake_price_data(8.09))], self.plugin.prefs.push_rows()
            )
            await run_cmd(self.plugin.today_cmd(MockEvent(), "江苏"))
            await run_cmd(self.plugin.today_cmd(MockEvent(), "江苏"))
        # 1 张推送海报（警报文案）+ 1 张查询海报（中性文案）；第二次查询命中缓存
        self.assertEqual(len(calls), 2)

    async def test_oil1002_multi_order_normalized_shared(self):
        """`广东 江苏` 与 `江苏 广东` 归一为同一文本：命中同一张缓存图。"""
        calls = []
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            out1 = await run_cmd(
                self.plugin.today_cmd(MockEvent(message_str="今日油价 广东 江苏"), "")
            )
            out2 = await run_cmd(
                self.plugin.today_cmd(MockEvent(message_str="今日油价 江苏 广东"), "")
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(out1[-1]["type"], "chain")
        self.assertEqual([r["type"] for r in out2], ["chain"])
        self.assertEqual(
            os.path.basename(out1[-1]["parts"][0].path),
            os.path.basename(out2[-1]["parts"][0].path),
        )

    async def test_oil1002_fuels_change_invalidates(self):
        """改默认油号后文本变化：哈希不一致 → 重生成。"""
        calls = []
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
            self.cfg["basic"]["default_fuels"] = ["92"]
            await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        self.assertEqual(len(calls), 2)

    async def test_oil1002_cache_off_keeps_legacy(self):
        """gen_cache 关闭：每次真实生图、保留等待语（行为同 v1.1.1）。"""
        self.cfg["basic"]["gen_cache"] = False
        calls = []
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            out1 = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
            out2 = await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["type"] for r in out1], ["plain", "chain"])
        self.assertEqual([r["type"] for r in out2], ["plain", "chain"])

    async def test_oil1002_metaless_png_regenerates(self):
        """只有 PNG 没有 meta 的历史文件：视为未命中，重生成并补写 meta。"""
        calls = []
        text = self.plugin._report_text("广东", fake_price_data(8.09), alarm=False)
        h = self.plugin._text_hash(text)
        path = Path(plugin_main.TMP_DIR) / (
            f"ai_广东_{self.plugin.store.today()}_{h[:8]}.png"
        )
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 2048)
        with mock.patch.object(
            plugin_main.genservice, "generate", self._counting_gen(calls)
        ):
            await run_cmd(self.plugin.today_cmd(MockEvent(), "广东"))
        self.assertEqual(len(calls), 1)
        self.assertTrue(Path(f"{path}.meta.json").is_file())

    async def test_oil1002_tmp_cleanup(self):
        """mtime TTL 清理：AI 图/meta/单油卡 3 天、月度图 60 天，孤儿元数据一并清走。"""
        tmp = plugin_main.TMP_DIR
        now = time.time()
        expect_kept = {
            "ai_江苏_2026-10-20_ab12cd34.png": False,  # 5 天前 → 过期
            "ai_江苏_2026-10-20_ab12cd34.png.meta.json": False,
            "ai_江苏_today_99ff8811.png": True,  # 刚生成 → 保留
            "receipt_50_2026-10-20.png": False,  # 4 天前 → 过期
            "monthly_2026-08.png": False,  # 61 天前 → 过期
            "monthly_2026-10.png": True,  # 刚生成 → 保留
        }
        ages = {
            "ai_江苏_2026-10-20_ab12cd34.png": 5 * 86400,
            "ai_江苏_2026-10-20_ab12cd34.png.meta.json": 5 * 86400,
            "ai_江苏_today_99ff8811.png": 60,
            "receipt_50_2026-10-20.png": 4 * 86400,
            "monthly_2026-08.png": 61 * 86400,
            "monthly_2026-10.png": 60,
        }
        for name, age in ages.items():
            p = Path(tmp) / name
            p.write_bytes(b"0" * 10)
            os.utime(p, (now - age, now - age))
        self.plugin._cleanup_tmp()
        for name, kept in expect_kept.items():
            self.assertEqual(os.path.isfile(os.path.join(tmp, name)), kept, name)

    # ---------- oil_1003：调价提醒带油价明细 ----------

    async def test_oil1003_remind_single_text_includes_prices(self):
        """单省调价提醒的文字消息：倒计时 + 当前油价明细。"""
        self.cfg["basic"]["change_remind_days"] = 1
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(2)
        ):  # 生效日=后天 → 剩余 1 天（窗口日 days=0 归官方公告推送）
            rows = await self.plugin._collect_today(["江苏"])
            await self.plugin._advance_remind(rows, self.plugin.prefs.push_rows())
        plains = [
            p.text
            for _, mc in self.ctx.sent_messages
            for p in mc.chain
            if type(p).__name__.endswith("Plain")
        ]
        text = "\n".join(plains)
        self.assertIn("调价提醒", text)
        self.assertIn("调价窗口", text)
        self.assertIn("92号汽油：现价 8.09 元/升", text)
        self.assertNotIn("↑涨", text)  # 无预测兜底不带上次调价涨跌标注

    async def test_oil1003_remind_multi_prompt_includes_prices(self):
        """多省调价提醒（仅图片）：海报提示词含带省份前缀的价格行。"""
        self.cfg["basic"]["change_remind_days"] = 1
        prompts = []

        async def fake(service=None, prompt="", *, out_dir=None, name="g.png", **kw):
            prompts.append(prompt)
            return await _fake_genservice_generate(
                service, prompt, out_dir=out_dir, name=name
            )

        with (
            mock.patch.object(
                plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(2)
            ),
            mock.patch.object(plugin_main.genservice, "generate", fake),
        ):
            rows = await self.plugin._collect_today(["江苏", "上海"])
            await self.plugin._advance_remind(rows, self.plugin.prefs.push_rows())
        self.assertEqual(len(prompts), 1)
        self.assertIn("调价提醒", prompts[0])
        self.assertIn("江苏 92号汽油：", prompts[0])
        self.assertIn("上海 92号汽油：", prompts[0])
        # 文字消息与海报同源：多省预告只发图，原文进「播报原文（核对用）」段
        self.assertIn("【播报原文（核对用）】", prompts[0])

    async def test_oil1008_remind_single_with_forecast(self):
        """带预测的单省调价提醒：价格行预测标注 + 每吨摘要 + 方向建议。"""
        self.cfg["basic"]["change_remind_days"] = 1
        fc = {
            "dir": "drop",
            "rate": -5.6,
            "per_ton": -280,
            "delta": {"92": -0.22, "95": -0.24, "98": -0.24, "0": -0.24, "89": -0.22},
        }
        with mock.patch.object(plugin_main.forecast, "get_today_forecast", return_value=fc):
            with mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(2),
            ):
                rows = await self.plugin._collect_today(["江苏"])
                await self.plugin._advance_remind(rows, self.plugin.prefs.push_rows())
        plains = [
            p.text
            for _, mc in self.ctx.sent_messages
            for p in mc.chain
            if type(p).__name__.endswith("Plain")
        ]
        text = "\n".join(plains)
        self.assertIn("预计降价，等明晚降价后再加更划算", text)
        self.assertIn("92号汽油：现价 8.09 元/升（预计 ↓降约 0.22）", text)
        self.assertIn("⚡ 预计每吨下调约 280 元，以发改委公告为准", text)
        self.assertNotIn("↑涨", text)

    async def test_oil1008_adjust_window_cmd_forecast(self):
        """/调价窗口 追加预测摘要行；预测不可用时保持原输出。"""
        fc = {
            "dir": "drop",
            "rate": -5.6,
            "per_ton": -280,
            "delta": {"92": -0.22},
        }
        ev = MockEvent()
        with mock.patch.object(plugin_main.forecast, "get_today_forecast", return_value=fc):
            out = await run_cmd(self.plugin.adjust_window_cmd(ev))
        self.assertIn("📅", out[0]["text"])
        self.assertIn(
            "⚡ 预计每吨下调约 280 元（92号约 0.22 元/升），以发改委公告为准",
            out[0]["text"],
        )

        # 预测为 None：不追加预测行，倒计时照常
        ev2 = MockEvent()
        out2 = await run_cmd(self.plugin.adjust_window_cmd(ev2))
        self.assertIn("📅", out2[0]["text"])
        self.assertNotIn("⚡", out2[0]["text"])

    async def test_oil1008_advance_remind_skips_window_day(self):
        """窗口日（剩余 0 天）不发推算预告：当天由官方公告推送接管。"""
        self.cfg["basic"]["change_remind_days"] = 1
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(1)
        ):
            rows = await self.plugin._collect_today(["江苏"])
            await self.plugin._advance_remind(rows, self.plugin.prefs.push_rows())
        self.assertEqual(len(self.ctx.sent_messages), 0)

    async def test_oil1008_announce_gate(self):
        """官方公告轮询闸门：16:30~23:50 且整 10 分位才探测。"""
        g = plugin_main.OilPricePlugin._announce_gate
        self.assertTrue(g(datetime(2026, 11, 12, 16, 30)))
        self.assertTrue(g(datetime(2026, 11, 12, 17, 0)))
        self.assertTrue(g(datetime(2026, 11, 12, 22, 50)))
        self.assertTrue(g(datetime(2026, 11, 12, 23, 50)))
        self.assertFalse(g(datetime(2026, 11, 12, 16, 20)))  # 16:30 前
        self.assertFalse(g(datetime(2026, 11, 12, 16, 33)))  # 非 10 分位
        self.assertFalse(g(datetime(2026, 11, 12, 23, 59)))  # 23:50 后
        self.assertFalse(g(datetime(2026, 11, 12, 8, 30)))  # 早晨不轮询
        claim = self.plugin._claim_announce_slot
        self.assertTrue(claim(datetime(2026, 11, 12, 17, 10, 5)))
        self.assertFalse(claim(datetime(2026, 11, 12, 17, 10, 25)))
        self.assertFalse(claim(datetime(2026, 11, 12, 17, 11)))
        self.assertTrue(claim(datetime(2026, 11, 12, 17, 20)))

    async def test_oil1008_official_announce_push(self):
        """窗口日只在公告落地后推官方口径，并按省份集每日去重。"""
        self.cfg["basic"]["change_remind_days"] = 1
        self.cfg["basic"]["provinces"] = ["江苏"]
        off_fc = {
            "dir": "drop",
            "per_ton": -645,
            "per_ton_diesel": -625,
            "delta": {"92": -0.51, "0": -0.53},
            "official": True,
            "base_eff": (datetime.now().date() + timedelta(days=1)).strftime("%Y-%m-%d"),
        }
        est_fc = {"dir": "drop", "per_ton": -530, "delta": {"92": -0.42}}
        # 窗口日 rows（生效日=明天 → 剩余 0 天）
        win1 = fetch_with_window(1)

        def plains():
            return [
                p.text
                for _, mc in self.ctx.sent_messages
                for p in mc.chain
                if type(p).__name__.endswith("Plain")
            ]

        with mock.patch.object(plugin_main.datasource, "fetch_province", side_effect=win1):
            # ① 17:00 公告未落地（仅估算）→ 不发，等下一个轮询点
            with mock.patch.object(
                plugin_main.forecast, "get_today_forecast", return_value=dict(est_fc)
            ):
                await self.plugin._official_announce_push(datetime(2026, 11, 12, 17, 0))
            self.assertEqual(len(self.ctx.sent_messages), 0)

            # ② 17:10 公告落地（官方 fc）→ 官方口径
            with mock.patch.object(
                plugin_main.forecast, "get_today_forecast", return_value=dict(off_fc)
            ):
                await self.plugin._official_announce_push(datetime(2026, 11, 12, 17, 10))
            text = "\n".join(plains())
            self.assertIn(
                "官方公告：汽油每吨下调 645 元、柴油每吨下调 625 元，今晚 24 时起执行", text
            )
            self.assertIn("（↓降约 0.51）", text)
            self.assertNotIn("预计", text)
            n_msgs = len(self.ctx.sent_messages)

            # ③ 同日去重：已发过不再重发
            with mock.patch.object(
                plugin_main.forecast, "get_today_forecast", return_value=dict(off_fc)
            ):
                await self.plugin._official_announce_push(datetime(2026, 11, 12, 17, 20))
            self.assertEqual(len(self.ctx.sent_messages), n_msgs)

            # ④ 最后探测点仍未见公告：不发送估算值冒充当天官方公告
            st = self.plugin._load_push_state()
            st["official_done"] = {}  # 清去重，单独验证无公告时的行为
            self.plugin._save_push_state(st)
            with mock.patch.object(
                plugin_main.forecast, "get_today_forecast", return_value=dict(est_fc)
            ):
                await self.plugin._official_announce_push(datetime(2026, 11, 12, 23, 50))
            self.assertEqual(len(self.ctx.sent_messages), n_msgs)

    async def test_oil1008_official_rollover_and_image_fallback(self):
        """ShowAPI 提前滚动到下轮日期时仍按官方生效日推送；出图失败回退文字。"""
        self.cfg["basic"]["change_remind_days"] = 1
        self.cfg["basic"]["provinces"] = ["江苏"]
        fc = {
            "dir": "drop",
            "per_ton": -645,
            "per_ton_diesel": -625,
            "delta": {"92": -0.51, "0": -0.53},
            "official": True,
            "base_eff": (datetime.now().date() + timedelta(days=1)).isoformat(),
        }
        with (
            mock.patch.object(plugin_main.forecast, "get_today_forecast", return_value=fc),
            mock.patch.object(
                plugin_main.genservice, "generate", side_effect=RuntimeError("出图失败")
            ),
        ):
            await self.plugin._official_announce_push(
                datetime.now().replace(hour=17, minute=10)
            )
        plains = [
            p.text
            for _, mc in self.ctx.sent_messages
            for p in mc.chain
            if type(p).__name__.endswith("Plain")
        ]
        self.assertEqual(len(plains), 1)
        self.assertIn("官方公告：汽油每吨下调 645 元", plains[0])
        self.assertIn("就是今晚 24 时", plains[0])
        self.assertEqual(
            self.plugin._load_push_state()["official_done"][
                "default:GroupMessage:10001::江苏"
            ],
            self.plugin.store.today(),
        )

    async def test_a09_refuel_ok(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.refuel_cmd(ev, "30", "广东", "95"))
        self.assertEqual(out[0]["type"], "chain")

    async def test_a10_refuel_bad_liters(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.refuel_cmd(ev, "abc"))
        self.assertIn("数字", out[0]["text"])

    async def test_a11_settings_cmd_updates_config(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.settings_cmd(ev, "广东", "95"))
        self.assertEqual(self.cfg["basic"]["provinces"], ["广东"])
        self.assertEqual(self.cfg["basic"]["default_fuels"], ["95"])
        self.assertIn("已记住", out[0]["text"])

    async def test_a12_settings_usage(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.settings_cmd(ev, "", ""))
        self.assertIn("用法", out[0]["text"])

    async def test_a13_adjust_window_hit(self):
        ev = MockEvent()
        out = await run_cmd(self.plugin.adjust_window_cmd(ev))
        self.assertTrue(out and ("调价窗口" in out[0]["text"] or "下次" in out[0]["text"]))

    async def test_a14_adjust_window_no_data(self):
        ev = MockEvent()
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            return_value={"fuels": {}, "next_change_time": ""},
        ):
            out = await run_cmd(self.plugin.adjust_window_cmd(ev))
        self.assertIn("暂无", out[0]["text"])

    async def test_a15_push_test_local_only(self):
        """/油价推送测试＝本地自检，不广播。"""
        ev = MockEvent()
        out = await run_cmd(self.plugin.push_test_cmd(ev))
        self.assertIn("通道连通正常", out[0]["text"])
        self.assertEqual(len(self.ctx.sent_messages), 0)

    async def test_quota_exceeded_hint(self):
        self.cfg["basic"]["user_daily_limit"] = 1
        ev = MockEvent()
        await run_cmd(self.plugin.oil_price_cmd(ev, "广东"))
        ev2 = MockEvent()
        out = await run_cmd(self.plugin.oil_price_cmd(ev2, "广东"))
        self.assertIn("上限", out[0]["text"])

    async def test_c20_quota_isolated_by_target_and_user(self):
        self.cfg["basic"]["push_group_targets"] = [
            {"id": "10001", "frequency": "", "time": "", "limit": 1},
            {"id": "20002", "frequency": "", "time": "", "limit": 2},
        ]
        ev_g1 = MockEvent(sender="u1", umo="default:GroupMessage:10001")
        self.assertTrue(self.plugin._quota_guard(ev_g1)[0])
        self.assertFalse(self.plugin._quota_guard(ev_g1)[0])
        ev_g2 = MockEvent(sender="u1", umo="default:GroupMessage:20002")
        self.assertTrue(self.plugin._quota_guard(ev_g2)[0])
        self.assertTrue(self.plugin._quota_guard(ev_g2)[0])
        self.assertFalse(self.plugin._quota_guard(ev_g2)[0])
        ev_other_user = MockEvent(sender="u2", umo="default:GroupMessage:10001")
        self.assertTrue(self.plugin._quota_guard(ev_other_user)[0])

    async def test_fuel_filter_affects_commands(self):
        self.cfg["basic"]["default_fuels"] = ["92"]
        self.assertEqual(self.plugin.prefs.main_fuel(), "92")
        ev = MockEvent()
        out = await run_cmd(self.plugin.refuel_cmd(ev, "30"))  # 缺省 → 92 号
        self.assertEqual(out[0]["type"], "chain")

    # ---------- 门控（TC-H） ----------
    async def test_h01_no_appkey_blocks_commands(self):
        pl, ctx, _ = make_plugin(name=self.id().split(".")[-1] + "nokey", appkey="")
        for cmd, args in (
            (pl.oil_price_cmd, ("",)),
            (pl.today_cmd, ("",)),
            (pl.refuel_cmd, ("30",)),
            (pl.adjust_window_cmd, ()),
            (pl.price_adjust_push_cmd, ()),
        ):
            ev = MockEvent()
            out = await run_cmd(cmd(ev, *args))
            self.assertEqual(len(out), 1, str(cmd))
            self.assertTrue("appKey" in out[0]["text"], str(cmd))

    async def test_h02_no_appkey_push_skipped(self):
        pl, ctx, _ = make_plugin(name=self.id().split(".")[-1] + "nk", appkey="")
        await pl._daily_push()
        self.assertEqual(len(ctx.sent_messages), 0)

    # ---------- 推送（TC-B） ----------
    async def test_b01_daily_push_single_two_parts(self):
        self.cfg["basic"]["provinces"] = ["江苏"]
        await self.plugin._daily_push()
        self.assertEqual(len(self.ctx.sent_messages), 2)
        first = self.ctx.sent_messages[0][1].chain
        second = self.ctx.sent_messages[1][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Plain") for p in first))
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in second))

    async def test_b02_daily_push_multi_image_only(self):
        await self.plugin._daily_push()
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in parts))
        self.assertFalse(any(type(p).__name__.endswith("Plain") for p in parts))

    async def test_b03_push_render_fail_falls_back_to_text(self):
        self.cfg["basic"]["provinces"] = ["江苏"]
        with mock.patch.object(
            plugin_main.genservice, "generate", side_effect=RuntimeError("boom")
        ):
            await self.plugin._daily_push()
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Plain") for p in parts))

    async def test_b04_all_fetch_fail_no_push(self):
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=RuntimeError("down")
        ):
            await self.plugin._daily_push()
        self.assertEqual(len(self.ctx.sent_messages), 0)

    async def test_b05_monthly_push_with_data(self):
        now = datetime.now()
        year, month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        d = datetime(year, month, 1).date()
        while d.month == month:
            self.plugin.store.store_prices(
                "江苏",
                {
                    "fuels": {
                        "92": {
                            "price": 8.0 + d.day * 0.005,
                            "change": 0.0,
                            "pct": None,
                            "before": 8.0,
                        }
                    },
                    "before_change_time": "",
                    "next_change_time": "",
                },
            )
            h = self.plugin.store.history()
            h["江苏"][d.isoformat()] = h["江苏"].pop(self.plugin.store.today())
            self.plugin.store._save(self.plugin.store.history_file, h)
            d += timedelta(days=1)
        await self.plugin._monthly_push()
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in parts))

    async def test_b06_monthly_push_without_data(self):
        await self.plugin._monthly_push()
        self.assertEqual(len(self.ctx.sent_messages), 0)

    async def test_b07_partial_target_failure(self):
        orig = self.ctx.send_message

        async def flaky(umo, mc):
            if "10001" in umo:
                raise RuntimeError("群机器人掉线")
            await orig(umo, mc)

        self.ctx.send_message = flaky
        self.cfg["basic"]["provinces"] = ["江苏"]
        self.cfg["basic"]["push_private_targets"] = [
            {"id": "123456001", "frequency": "", "time": "", "limit": None}
        ]
        await self.plugin._daily_push()
        self.assertGreaterEqual(len(self.ctx.sent_messages), 2)

    async def test_b10_image_disabled_text_only(self):
        self.cfg["basic"]["gen_enable"] = False
        self.cfg["basic"]["provinces"] = ["江苏"]
        await self.plugin._daily_push()
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Plain") for p in parts))
        self.assertFalse(any(type(p).__name__.endswith("Image") for p in parts))

    # ---------- 海报编排（_publish：出图与发送解耦） ----------

    def _plan(
        self,
        plugin,
        *,
        text="播报正文",
        text_first=True,
        img_rows=None,
        text_rows=None,
        base_name="ai_江苏",
    ):
        return plugin_main.PosterPlan(
            text=text,
            base_name=base_name,
            date=plugin.store.today(),
            provs=["江苏"],
            img_rows=img_rows if img_rows is not None else plugin.prefs.push_rows(),
            text_rows=text_rows if text_rows is not None else [],
            text_first=text_first,
            fallback_text="回退正文",
        )

    async def test_publish_single_province_text_then_image(self):
        """单省形态：先文字后图片，两条消息、顺序固定。"""
        plan = self._plan(self.plugin)
        with mock.patch.object(
            plugin_main.genservice, "generate", _fake_genservice_generate
        ):
            await self.plugin._publish(plan)
        self.assertEqual(len(self.ctx.sent_messages), 2)
        first = self.ctx.sent_messages[0][1].chain
        second = self.ctx.sent_messages[1][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Plain") for p in first))
        self.assertFalse(any(type(p).__name__.endswith("Image") for p in first))
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in second))

    async def test_publish_multi_image_then_text_only_rows(self):
        """多省形态：先图片；仅文字行再补一条文字（图片行保持仅图片）。"""
        self.cfg["basic"]["push_group_targets"] = [
            {"id": "10001", "frequency": "", "time": "", "limit": None},
            {
                "id": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                "frequency": "",
                "time": "",
                "limit": None,
            },
        ]
        rows = self.plugin.prefs.push_rows()
        img_rows = [r for r in rows if self.plugin._row_image_capable(r)]
        text_rows = [r for r in rows if not self.plugin._row_image_capable(r)]
        plan = self._plan(
            self.plugin,
            text="多省速览正文",
            text_first=False,
            img_rows=img_rows,
            text_rows=text_rows,
            base_name="ai_multi",
        )
        hook_texts = []
        with (
            mock.patch.object(
                plugin_main.genservice, "generate", _fake_genservice_generate
            ),
            mock.patch.object(
                feishu,
                "send_webhook",
                side_effect=lambda t, text: hook_texts.append(text),
            ),
        ):
            await self.plugin._publish(plan)
        # umo 行：仅图片 1 条
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in parts))
        self.assertFalse(any(type(p).__name__.endswith("Plain") for p in parts))
        # webhook 行：1 条文字
        self.assertEqual(len(hook_texts), 1)
        self.assertIn("多省速览正文", hook_texts[0])

    async def test_publish_gen_failure_sends_single_fallback(self):
        """出图失败：只发一条回退文字（含失败提示），不重复发第二遍。"""
        plan = self._plan(self.plugin)
        with mock.patch.object(
            plugin_main.genservice,
            "generate",
            side_effect=RuntimeError("生图平台不可用"),
        ):
            await self.plugin._publish(plan)
        self.assertEqual(len(self.ctx.sent_messages), 1)
        text = self.ctx.sent_messages[0][1].chain[0].text
        self.assertIn("回退正文", text)
        self.assertIn("海报生成失败", text)

    async def test_publish_send_failure_no_extra_text(self):
        """发送阶段异常：只记日志，不再补发回退文字（避免同一内容发两次）。"""
        plan = self._plan(self.plugin)
        with (
            mock.patch.object(
                plugin_main.genservice, "generate", _fake_genservice_generate
            ),
            mock.patch.object(
                plugin_main.OilPricePlugin,
                "_push_image",
                side_effect=RuntimeError("适配器掉线"),
            ),
        ):
            await self.plugin._publish(plan)
        # 文字已发 1 条；发图失败不再补发回退文字
        self.assertEqual(len(self.ctx.sent_messages), 1)
        text = self.ctx.sent_messages[0][1].chain[0].text
        self.assertIn("播报正文", text)
        self.assertNotIn("海报生成失败", text)

    async def test_publish_without_gen_plugin_text_only(self):
        """生图插件未安装：只发文字，不断播。"""
        pl, ctx, _cfg = make_plugin(name="pub_nogen", gen_installed=False)
        plan = self._plan(pl)
        await pl._publish(plan)
        self.assertEqual(len(ctx.sent_messages), 1)
        parts = ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Plain") for p in parts))
        self.assertFalse(any(type(p).__name__.endswith("Image") for p in parts))

    async def test_today_cmd_without_gen_plugin_hint(self):
        """未安装生图插件：/今日油价 回退文字并提示插件缺失。"""
        pl, _ctx, _cfg = make_plugin(name="today_nogen", gen_installed=False)
        out = await run_cmd(pl.today_cmd(MockEvent(), "广东"))
        self.assertIn("未检测到生图插件", out[-1]["text"])
        self.assertIn("广东油价", out[-1]["text"])

    async def test_b11_off_mode_landing_day_semantics(self):
        """oil_1011：off 行落地日（生效日当日）补发最新油价；非落地日无事发生。"""
        self.cfg["basic"]["push_frequency"] = "off"
        self.cfg["basic"]["change_remind_days"] = 0
        self.cfg["basic"]["provinces"] = ["江苏"]
        # 非落地日（上次调价=昨天）：off 行不推送
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(9),
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        self.assertEqual(len(self.ctx.sent_messages), 0)
        # 落地日（上次调价=今天）：off 行补发（单省=文字+图片 2 条）
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(9, before_days_ago=0),
        ):
            h = self.plugin.store.history()  # 清当日缓存强制重新抓取
            h["江苏"].pop(self.plugin.store.today(), None)
            self.plugin.store._save(self.plugin.store.history_file, h)
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        self.assertEqual(len(self.ctx.sent_messages), 2)

    async def test_b12_advance_remind_gating_and_daily_dedup(self):
        """F1/F6：预告按「剩余 ≤ N 天」门控（修复旧版任意天数都发），且每日一条。"""
        self.cfg["basic"]["change_remind_days"] = 1
        self.cfg["basic"]["provinces"] = ["江苏"]
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(4)
        ):
            rows = await self.plugin._collect_today(["江苏"])
            await self.plugin._advance_remind(
                rows, self.plugin.prefs.push_rows()
            )  # 剩余 4 天 > N=1：不发
            self.assertEqual(len(self.ctx.sent_messages), 0)
        self.cfg["basic"]["change_remind_days"] = 3
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(5)
        ):
            h = self.plugin.store.history()  # 清当日缓存，换新窗口日期
            h["江苏"].pop(self.plugin.store.today(), None)
            self.plugin.store._save(self.plugin.store.history_file, h)
            rows = await self.plugin._collect_today(["江苏"])
            await self.plugin._advance_remind(
                rows, self.plugin.prefs.push_rows()
            )  # 窗口剩余 4 天 > N=3：仍不发
            self.assertEqual(len(self.ctx.sent_messages), 0)
        self.cfg["basic"]["change_remind_days"] = 1
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(2)
        ):
            h = self.plugin.store.history()  # 清当日缓存，拿到新窗口日期
            h["江苏"].pop(self.plugin.store.today(), None)
            self.plugin.store._save(self.plugin.store.history_file, h)
            rows = await self.plugin._collect_today(["江苏"])
            await self.plugin._advance_remind(
                rows, self.plugin.prefs.push_rows()
            )  # 剩余 1 天 ≤ N：单省=文字+图片
            self.assertGreaterEqual(len(self.ctx.sent_messages), 2)
            n = len(self.ctx.sent_messages)
            await self.plugin._advance_remind(
                rows, self.plugin.prefs.push_rows()
            )  # 同日去重
            self.assertEqual(len(self.ctx.sent_messages), n)

    async def test_b09_daily_loop_dedup(self):
        calls = []
        now = datetime.now()
        self.cfg["basic"]["push_hour"] = now.hour
        self.cfg["basic"]["push_minute"] = now.minute
        self.plugin._pushed_slots = {}

        async def fake_round(slot_rows, now_dt):
            calls.append(1)

        async def boom(seconds):
            raise asyncio.CancelledError()

        with (
            mock.patch.object(self.plugin, "_push_round", fake_round),
            mock.patch.object(plugin_main.asyncio, "sleep", boom),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin._daily_loop()
        self.assertEqual(len(calls), 1)
        slot = f"{now.hour:02d}:{now.minute:02d}"
        self.assertEqual(self.plugin._pushed_slots.get(slot), now.strftime("%Y-%m-%d"))
        calls.clear()

        with (
            mock.patch.object(self.plugin, "_push_round", fake_round),
            mock.patch.object(plugin_main.asyncio, "sleep", boom),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin._daily_loop()
        self.assertEqual(len(calls), 0)  # 同槽同日去重

    # ---------- oil_1001：推送轮矩阵（频率 × 调价提醒） ----------

    async def test_oil1001_matrix_freq_x_remind(self):
        """多省场景消息数矩阵：daily/weekly/off × 提醒开关 × 窗口距离。

        多省形态：常规卡片=1 图；调价预告=1 图；off 且窗口远=0（静默）。
        """
        cases = [
            # (freq, remind_days, window_days, expect_msgs)
            ("daily", 0, 5, 1),  # 仅常规卡片
            ("daily", 1, 5, 1),  # 窗口远：无预告
            ("daily", 1, 2, 2),  # 窗口剩 1 天：卡片 + 推算预告（多省卡片无倒计时）
            ("daily", 3, 3, 2),  # 剩余 3 ≤ N=3：卡片 + 预告
            ("daily", 1, 1, 1),  # 窗口日（剩 0 天）：预告不发，官方公告推送接管
            ("weekly", 0, 1, 0),  # 非每周推送日：静默
            ("weekly", 1, 1, 0),  # 非推送日且窗口日：预告不发（官方公告推送接管）
            ("off", 0, 1, 0),  # 全关：完全静默
            ("off", 1, 5, 0),  # off 且窗口远：静默（复刻 on_change 平日行为）
            ("off", 1, 1, 0),  # off + 窗口日：预告不发（官方公告推送接管）
        ]
        for freq, remind, window, expect in cases:
            with self.subTest(freq=freq, remind=remind, window=window):
                pl, ctx, cfg = make_plugin(name=f"mx_{freq}_{remind}_{window}")
                try:
                    cfg["basic"]["push_frequency"] = freq
                    cfg["basic"]["change_remind_days"] = remind
                    if freq == "weekly":
                        cfg["basic"]["push_weekday"] = (datetime.now().weekday() + 1) % 7
                    with (
                        mock.patch.object(
                            plugin_main.datasource,
                            "fetch_province",
                            side_effect=fetch_with_window(window),
                        ),
                        mock.patch.object(
                            plugin_main.genservice, "generate", _fake_genservice_generate
                        ),
                    ):
                        await pl._push_round(pl.prefs.push_rows(), datetime.now())
                    self.assertEqual(len(ctx.sent_messages), expect)
                finally:
                    for t in pl._tasks:
                        t.cancel()

    async def test_oil1011_regular_and_remind_coexist(self):
        """oil_1011 去抑制：单省常规与预告完全独立并存（daily+提醒=4 条）。"""
        self.cfg["basic"]["push_frequency"] = "daily"
        self.cfg["basic"]["change_remind_days"] = 1
        self.cfg["basic"]["provinces"] = ["江苏"]
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(2)
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        # 单省常规（文字+图片 2 条）+ 预告（文字+图片 2 条）= 4 条
        self.assertEqual(len(self.ctx.sent_messages), 4)

    async def test_oil1011_off_row_landing_day_push(self):
        """oil_1011 落地补发：off 行在生效日当日也收到最新油价（无开关总发）。"""
        self.cfg["basic"]["push_frequency"] = "off"
        self.cfg["basic"]["change_remind_days"] = 0
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(5, before_days_ago=0),
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        # off 行 + 生效日 → 落地补发（多省=仅图片 1 条）；无提醒
        self.assertEqual(len(self.ctx.sent_messages), 1)
        parts = self.ctx.sent_messages[0][1].chain
        self.assertTrue(any(type(p).__name__.endswith("Image") for p in parts))

    async def test_oil1011_landing_regular_mutual_exclusive(self):
        """oil_1011 落地补发与常规互斥：daily 行落地日只发常规一次。"""
        self.cfg["basic"]["push_frequency"] = "daily"
        self.cfg["basic"]["change_remind_days"] = 0
        self.cfg["basic"]["provinces"] = ["江苏"]
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(5, before_days_ago=0),
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        # 单省常规 = 文字+图片 2 条；落地补发被互斥跳过，不重复
        self.assertEqual(len(self.ctx.sent_messages), 2)

    # ---------- oil_1001：省份自适应（F7~F9） ----------

    async def test_oil1001_sets_grouping_two_sets(self):
        """两个目标偏好不同 → 两个省份集，各自生成一次（生图 2 次、互不影响）。"""
        self.cfg["basic"]["auto_provinces"] = True
        self.cfg["basic"]["push_group_targets"] = [
            {"id": "10001", "frequency": "", "time": "", "limit": None},
            {"id": "20002", "frequency": "", "time": "", "limit": None},
        ]
        for _ in range(3):
            self.plugin.store.record_query("default:GroupMessage:10001", "u1", ["广东"])
            self.plugin.store.record_query("default:GroupMessage:20002", "u2", ["四川"])
        gen_calls = []

        async def fake_gen(service=None, prompt="", *, out_dir="/tmp", name="g.png", **kw):
            gen_calls.append(name)
            return await _fake_genservice_generate(
                service, prompt, out_dir=out_dir, name=name
            )

        with (
            mock.patch.object(
                plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(9)
            ),
            mock.patch.object(plugin_main.genservice, "generate", fake_gen),
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        self.assertEqual(len(gen_calls), 2)  # 两个省份集各生成一次
        self.assertTrue(any("广东" in n for n in gen_calls))
        self.assertTrue(any("四川" in n for n in gen_calls))
        # 每目标单省=文字+图片两条
        got = {umo for umo, _ in self.ctx.sent_messages}
        self.assertEqual(got, {"default:GroupMessage:10001", "default:GroupMessage:20002"})
        self.assertEqual(len(self.ctx.sent_messages), 4)

    async def test_oil1001_same_set_shared_generation(self):
        """省份集相同的目标共享一次生成（生图 1 次，两目标都收到）。"""
        self.cfg["basic"]["auto_provinces"] = True
        self.cfg["basic"]["push_group_targets"] = [
            {"id": "10001", "frequency": "", "time": "", "limit": None},
            {"id": "20002", "frequency": "", "time": "", "limit": None},
        ]
        for _ in range(3):
            self.plugin.store.record_query("default:GroupMessage:10001", "u1", ["广东"])
            self.plugin.store.record_query("default:GroupMessage:20002", "u2", ["广东"])
        gen_calls = []

        async def fake_gen(service=None, prompt="", *, out_dir="/tmp", name="g.png", **kw):
            gen_calls.append(name)
            return await _fake_genservice_generate(
                service, prompt, out_dir=out_dir, name=name
            )

        with (
            mock.patch.object(
                plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(9)
            ),
            mock.patch.object(plugin_main.genservice, "generate", fake_gen),
        ):
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        self.assertEqual(len(gen_calls), 1)
        self.assertEqual(len(self.ctx.sent_messages), 4)

    async def test_oil1001_fallback_to_configured(self):
        """F8：auto_provinces 开但记录不足 → 回退配置省份。"""
        self.cfg["basic"]["auto_provinces"] = True
        self.plugin.store.record_query(
            "default:GroupMessage:10001", "u1", ["广东"]
        )  # 仅 1 条
        provs = self.plugin._resolve_provinces_for("default:GroupMessage:10001")
        self.assertEqual(provs, self.plugin.prefs.provinces())  # ["江苏", "上海"]

    async def test_oil1001_bare_cmd_uses_preferred_province(self):
        """F9：裸 /油价 缺省省份按会话近期查询偏好。"""
        self.cfg["basic"]["auto_provinces"] = True
        for _ in range(3):
            self.plugin.store.record_query("default:GroupMessage:10001", "u1", ["广东"])
        ev = MockEvent()
        out = await run_cmd(self.plugin.oil_price_cmd(ev, ""))
        self.assertIn("【广东】", out[0]["text"])  # 缺省按偏好单省
        self.assertNotIn("【上海】", out[0]["text"])

    async def test_oil1001_command_records_query_event(self):
        """F7：主动查询成功后记录事件（推送拉取不计）。"""
        ev = MockEvent()
        await run_cmd(self.plugin.oil_price_cmd(ev, "广东"))
        events = self.plugin.store.query_events("default:GroupMessage:10001")
        self.assertTrue(events)
        self.assertEqual(events[-1]["p"], ["广东"])
        self.assertEqual(events[-1]["u"], "tester")

    async def test_oil1001_state_pruned_to_current_sets(self):
        """F9/oil_1011：遗留 price_snaps 整盒清理；提醒/公告去重状态只保留
        当前目标行的键（行标识::省集）。"""
        self.cfg["basic"]["change_remind_days"] = 1
        st = self.plugin._load_push_state()
        st["price_snaps"] = {  # v1.5.4 前遗留快照盒，应被整盒退役
            "旧省集": {"江苏": {"92": 8.0}},
            "default:GroupMessage:10001::江苏、上海": {},
        }
        st["remind_done"] = {"旧省集": "2026-10-01"}
        self.plugin._save_push_state(st)
        with mock.patch.object(
            plugin_main.datasource, "fetch_province", side_effect=fetch_with_window(2)
        ):
            # 预告触发（剩余 1 天），remind_done 写入当前行的键
            await self.plugin._push_round(self.plugin.prefs.push_rows(), datetime.now())
        st2 = self.plugin._load_push_state()
        self.assertNotIn("price_snaps", st2)  # 遗留快照盒已清
        self.assertEqual(
            set(st2.get("remind_done")), {"default:GroupMessage:10001::江苏、上海"}
        )

    # ---------- Web API（TC-D/C16/H03） ----------
    async def test_d01_config_get_payload(self):
        with mock.patch.object(plugin_main, "request", FakeRequest(None)):
            resp = await self.plugin._web_config_get()
        data = json.loads(resp.body)
        for k in (
            "provinces",
            "push_hour",
            "push_minute",
            "push_frequency",
            "push_weekday",
            "change_remind_days",
            "auto_provinces",
            "monthly_push",
            "push_group_targets",
            "push_private_targets",
            "user_daily_limit",
            "default_fuels",
            "app_key",
            "app_key_ready",
            "datasource",
            "register_url",
            "province_options",
            "fuel_options",
        ):
            self.assertIn(k, data)
        self.assertEqual(data["province_options"], PROVINCES)
        self.assertTrue(data["app_key_ready"])

    async def test_d02_stats_render_with_data(self):
        seed_history(self.plugin.store, "江苏", days=5)
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest({"provinces": ["江苏"], "fuels": ["92"], "days": 30}),
        ):
            resp = await self.plugin._web_stats_render()
        data = json.loads(resp.body)
        self.assertTrue(data["image"].startswith("data:image/png;base64,"))
        raw = base64.b64decode(data["image"].split(",", 1)[1])
        self.assertTrue(raw[:8] == b"\x89PNG\r\n\x1a\n")
        self.assertGreaterEqual(len(data["summary"]), 1)

    async def test_d03_stats_render_no_data(self):
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest({"provinces": ["西藏"], "fuels": ["92"], "days": 30}),
        ):
            resp = await self.plugin._web_stats_render()
        data = json.loads(resp.body)
        self.assertEqual(data["image"], "")
        self.assertIn("暂无历史数据", data["message"])

    async def test_d04_stats_render_no_appkey(self):
        pl, ctx, _ = make_plugin(name=self.id().split(".")[-1], appkey="")
        with mock.patch.object(plugin_main, "request", FakeRequest({})):
            resp = await pl._web_stats_render()
        self.assertEqual(resp.status_code, 400)

    # ---------- oil_1004：查询省份记忆管理 API ----------

    async def test_oil1004_prefs_list_and_label(self):
        self.plugin.store.record_query("default:GroupMessage:10001", "u1", ["广东"])
        self.plugin.store.record_query("default:FriendMessage:769411680", "u2", ["四川"])
        self.plugin.store.record_query("raw:umo:9", "u3", ["浙江"])
        with mock.patch.object(plugin_main, "request", FakeRequest(None)):
            resp = await self.plugin._web_prefs_list()
        data = json.loads(resp.body)
        self.assertIn("auto_provinces", data)
        labels = {t["label"]: t for t in data["targets"]}
        self.assertIn("群聊 10001", labels)
        self.assertIn("私聊 769411680", labels)
        self.assertIn("raw:umo:9", labels)  # 无法识别的 UMO 原样展示
        g = labels["群聊 10001"]
        self.assertEqual(len(g["events"]), 1)
        self.assertTrue(g["preferred_from_prefs"])  # 事件不足 → 回退配置省

    async def test_oil1004_prefs_manage_roundtrip(self):
        umo = "default:GroupMessage:10001"
        for _ in range(3):
            self.plugin.store.record_query(umo, "u1", ["江苏"])
        ev = self.plugin.store.query_events(umo)[0]

        # update：非法/空省份被拒；合法更新生效
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest(
                {"action": "update", "umo": umo, "event": ev, "provinces": ["火星"]}
            ),
        ):
            resp = await self.plugin._web_prefs_manage()
        self.assertEqual(resp.status_code, 400)
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest(
                {"action": "update", "umo": umo, "event": ev, "provinces": ["广东", "四川"]}
            ),
        ):
            resp = await self.plugin._web_prefs_manage()
        data = json.loads(resp.body)
        self.assertTrue(data["ok"])
        self.assertEqual(self.plugin.store.query_events(umo)[0]["p"], ["广东", "四川"])

        # delete：事件不匹配 → 404
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest(
                {"action": "delete", "umo": umo, "event": {"u": "x", "p": [], "t": ""}}
            ),
        ):
            resp = await self.plugin._web_prefs_manage()
        self.assertEqual(resp.status_code, 404)

        # clear：清空后列表为空；重复 clear → ok:False
        with mock.patch.object(
            plugin_main, "request", FakeRequest({"action": "clear", "umo": umo})
        ):
            resp = await self.plugin._web_prefs_manage()
        self.assertTrue(json.loads(resp.body)["ok"])
        self.assertEqual(self.plugin.store.query_events(umo), [])

        # 非法 action / 缺 umo
        with mock.patch.object(
            plugin_main, "request", FakeRequest({"action": "nuke", "umo": umo})
        ):
            resp = await self.plugin._web_prefs_manage()
        self.assertEqual(resp.status_code, 400)
        with mock.patch.object(plugin_main, "request", FakeRequest({"action": "clear"})):
            resp = await self.plugin._web_prefs_manage()
        self.assertEqual(resp.status_code, 400)

    async def test_save_handler_valid_and_persist_called(self):
        cfg = FakeConfig(base_config())
        pl, ctx, _ = make_plugin(name=self.id().split(".")[-1] + "save", config=cfg)
        payload = {
            "provinces": ["广东"],
            "push_hour": 7,
            "push_minute": 15,
            "monthly_push": True,
            "push_group_targets": [
                {"id": "10001", "frequency": "", "time": "", "limit": 4}
            ],
            "push_private_targets": [
                {"id": "123456001", "frequency": "", "time": "", "limit": 9}
            ],
            "user_daily_limit": 2,
            "default_fuels": ["95"],
            "app_key": "kkk",
        }
        with mock.patch.object(plugin_main, "request", FakeRequest(payload)):
            resp = await pl._web_config_save()
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(cfg.saved, 1)
        self.assertEqual(cfg["basic"]["provinces"], ["广东"])
        self.assertEqual(
            cfg["basic"]["push_private_targets"],
            [{"id": "123456001", "name": "", "frequency": "", "time": "", "limit": 9}],
        )
        self.assertEqual(
            cfg["basic"]["push_group_targets"],
            [{"id": "10001", "name": "", "frequency": "", "time": "", "limit": 4}],
        )
        self.assertTrue(pl._loop_started)  # TC-C16：appKey 就绪自动补启定时器

    async def test_save_handler_invalid_returns_400(self):
        with mock.patch.object(
            plugin_main, "request", FakeRequest({"provinces": [], "push_hour": 25})
        ):
            resp = await self.plugin._web_config_save()
        self.assertEqual(resp.status_code, 400)

    def test_webapi_routes_registered(self):
        routes = [r[0] for r in self.ctx.apis]
        self.assertIn("/astrbot_plugin_oil_price/config/get", routes)
        self.assertIn("/astrbot_plugin_oil_price/config/save", routes)
        self.assertIn("/astrbot_plugin_oil_price/stats/render", routes)
        self.assertIn("/astrbot_plugin_oil_price/prefs/list", routes)
        self.assertIn("/astrbot_plugin_oil_price/prefs/manage", routes)
        self.assertIn("/astrbot_plugin_oil_price/sessions/list", routes)
        self.assertIn("/astrbot_plugin_oil_price/targets/test", routes)

    async def test_x11_web_target_test(self):
        """/targets/test：向单个目标行发测试消息；未保存的行也能测。"""
        pl, ctx, _cfg = make_plugin(name="x11")
        # 成功：umo 行收到测试消息
        with mock.patch.object(plugin_main, "request", FakeRequest({"id": "10001"})):
            resp = await pl._web_target_test()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(ctx.sent_messages), 1)
        parts = ctx.sent_messages[0][1].chain
        text = "".join(p.text for p in parts if type(p).__name__.endswith("Plain"))
        self.assertIn("测试消息", text)
        # 微信 UMO（含 @）同样放行
        with mock.patch.object(
            plugin_main,
            "request",
            FakeRequest({"id": "微信_猫饼:FriendMessage:o9cq@im.wechat"}),
        ):
            resp = await pl._web_target_test()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(ctx.sent_messages), 2)
        # 缺 id → 400
        with mock.patch.object(plugin_main, "request", FakeRequest({})):
            resp = await pl._web_target_test()
        self.assertEqual(resp.status_code, 400)
        # 非法目标 → 400
        with mock.patch.object(plugin_main, "request", FakeRequest({"id": "hello"})):
            resp = await pl._web_target_test()
        self.assertEqual(resp.status_code, 400)

        # 发送失败 → 502 且带原因
        async def boom(umo, mc):
            raise RuntimeError("适配器掉线")

        with (
            mock.patch.object(plugin_main, "request", FakeRequest({"id": "10001"})),
            mock.patch.object(ctx, "send_message", side_effect=boom),
        ):
            resp = await pl._web_target_test()
        self.assertEqual(resp.status_code, 502)
        self.assertIn("适配器掉线", json.loads(resp.body).get("error", ""))

    # ---------- 通用推送目标行（oil_1010：混平台行、槽分调度、行级去重） ----------

    @staticmethod
    def _row(id, frequency="", time="", limit=None):
        return {"id": id, "frequency": frequency, "time": time, "limit": limit}

    def _rows_config(self, group_rows=None, priv_rows=None):
        cfg = base_config()
        cfg["basic"]["push_group_targets"] = group_rows or []
        cfg["basic"]["push_private_targets"] = priv_rows or []
        return cfg

    async def test_x01_webhook_row_text_only(self):
        """仅 webhook 目标行：常规推送走文字版（webhook 不能收图）。"""
        pl, _ctx, _cfg = make_plugin(
            name="x01",
            config=self._rows_config(
                group_rows=[self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc")]
            ),
        )
        sent = []
        with mock.patch.object(
            feishu,
            "send_webhook",
            side_effect=lambda t, text: sent.append(t["url"]),
        ):
            await pl._daily_push()
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("https://open.feishu.cn/"))

    async def test_x02_mixed_rows_capability_routing(self):
        """混合行：多省仅图片——webhook 行只收速览文字，umo 行只收图片
        （飞书个人/群消息已统一走 UMO 适配器路径，不再有应用行）。"""
        pl, ctx, _cfg = make_plugin(
            name="x02",
            config=self._rows_config(
                group_rows=[
                    self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc"),
                    self._row("10001"),
                ],
            ),
        )
        hook_texts = []
        with (
            mock.patch.object(
                plugin_main.OilPricePlugin,
                "_gen_service",
                new=mock.AsyncMock(return_value=FakeImageService()),
            ),
            mock.patch.object(
                feishu,
                "send_webhook",
                side_effect=lambda t, text: hook_texts.append(text),
            ),
        ):
            await pl._daily_push()
        # 多省=仅图片：umo 行收图（1 条图片消息链）；webhook 行改收速览文字
        self.assertEqual(len(hook_texts), 1)
        self.assertEqual(len(ctx.sent_messages), 1)

    async def test_x03_row_level_state_isolated(self):
        """行级去重（oil_1010）：状态键=行标识::省集，同槽重跑预告不重发；
        遗留 price_snaps 不再写入（oil_1011 快照机制退役）。"""
        hook = "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
        cfg = self._rows_config(
            group_rows=[self._row("10001"), self._row(hook, frequency="off")]
        )
        pl, ctx, _cfg = make_plugin(name="x03", config=cfg)
        webhook_texts = []
        with (
            mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(2),
            ),
            mock.patch.object(
                feishu,
                "send_webhook",
                side_effect=lambda t, text: webhook_texts.append(text),
            ),
        ):
            rows = pl.prefs.push_rows()
            await pl._push_round(rows, datetime.now())
            first_qq = len(ctx.sent_messages)
            # 同一天同槽再跑一轮：预告被 remind_done 行级键去重
            await pl._push_round(rows, datetime.now())
        st = pl._load_push_state()
        self.assertIn("default:GroupMessage:10001::江苏、上海", st.get("remind_done", {}))
        self.assertIn(f"{hook}::江苏、上海", st.get("remind_done", {}))
        self.assertNotIn("price_snaps", st)  # 快照机制已退役，不再写入
        # webhook 行 freq=off：首轮只有一条预告文字，重跑不重发
        self.assertEqual(len(webhook_texts), 1)
        # umo 行 daily：首轮=常规播报（多省仅图）+预告（多省仅图）2 条；
        # 重跑常规会重发（无循环守卫）、预告不重发
        self.assertEqual(first_qq, 2)
        self.assertEqual(len(ctx.sent_messages), 3)

    async def test_x04_webhook_secret_passed_to_sender(self):
        hook = "https://open.feishu.cn/open-apis/bot/v2/hook/abc##mysecret"
        pl, _ctx, _cfg = make_plugin(
            name="x04", config=self._rows_config(group_rows=[self._row(hook)])
        )
        captured = []
        with mock.patch.object(
            feishu,
            "send_webhook",
            side_effect=lambda t, text: captured.append(t),
        ):
            await pl._daily_push()
        self.assertEqual(captured[0]["secret"], "mysecret")

    async def test_x05_monthly_skips_when_no_image_row(self):
        """全部为 webhook 行：月度图无可用图片行，直接跳过（不生成）。"""
        pl, _ctx, _cfg = make_plugin(
            name="x05",
            config=self._rows_config(
                group_rows=[self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc")]
            ),
        )
        with mock.patch.object(plugin_main.charts, "build_lines") as mk_lines:
            await pl._monthly_push()
        mk_lines.assert_not_called()

    async def test_x06_push_test_cmd_local_only(self):
        """/油价推送测试＝本地自检：只回配置摘要，不向任何目标广播。"""
        pl, ctx, _cfg = make_plugin(
            name="x06",
            config=self._rows_config(
                group_rows=[self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc")],
                priv_rows=[self._row("123456001")],
            ),
        )
        ev = MockEvent()
        with mock.patch.object(feishu, "send_webhook") as mk_hook:
            out = await run_cmd(pl.push_test_cmd(ev))
        text = out[-1]["text"]
        self.assertIn("通道连通正常", text)
        self.assertIn("推送目标 2 个", text)
        mk_hook.assert_not_called()  # 不广播
        self.assertEqual(len(ctx.sent_messages), 0)  # 不广播

    async def test_x08_row_schedule_override(self):
        """行内调度覆盖：weekly:N 与 HH:MM 解析；留空继承全局默认。"""
        cfg = self._rows_config(
            group_rows=[self._row("10001", frequency="weekly:5", time="20:30")]
        )
        rows = Prefs(cfg).push_rows()
        self.assertEqual(rows[0]["frequency"], "weekly")
        self.assertEqual(rows[0]["weekday"], 5)
        self.assertEqual((rows[0]["hour"], rows[0]["minute"]), (20, 30))
        rows2 = Prefs(base_config()).push_rows()
        self.assertEqual(rows2[0]["frequency"], "daily")
        self.assertEqual(rows2[0]["weekday"], 0)
        self.assertEqual((rows2[0]["hour"], rows2[0]["minute"]), (9, 0))

    async def test_x09_adjust_push_cmd_broadcast_regular(self):
        """/油价调整：手动广播一轮常规播报——不写任何去重状态，可重复执行。"""
        cfg = self._rows_config(
            group_rows=[self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc")]
        )
        pl, ctx, cfg = make_plugin(name="x09", config=cfg)
        cfg["basic"]["change_remind_days"] = 0  # 只验证广播本身
        hook_texts = []
        patches = [
            mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(2),
            ),
            mock.patch.object(
                feishu,
                "send_webhook",
                side_effect=lambda t, text: hook_texts.append(text),
            ),
        ]
        for p in patches:
            p.start()
        try:
            out = await run_cmd(pl.price_adjust_push_cmd(MockEvent()))
        finally:
            for p in patches:
                p.stop()
        self.assertIn("常规播报已推送", out[-1]["text"])
        self.assertIn("1 个目标", out[-1]["text"])
        self.assertEqual(len(hook_texts), 1)  # webhook 行收到常规播报文字
        # 手动广播不写去重状态：remind_done 保持为空
        st = pl._load_push_state()
        self.assertEqual(st.get("remind_done", {}), {})
        # 再次执行仍会推送（无去重）
        for p in patches:
            p.start()
        try:
            out = await run_cmd(pl.price_adjust_push_cmd(MockEvent()))
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(len(hook_texts), 2)

    async def test_x10_adjust_push_cmd_no_window_still_broadcasts(self):
        """/油价调整：数据源无下次调价日期也照常广播常规播报（口径回退 last/neutral）。"""
        pl, ctx, _cfg = make_plugin(name="x10")

        def fake(prov, key):
            d = fake_price_data()
            d["next_change_time"] = ""
            return d

        with mock.patch.object(plugin_main.datasource, "fetch_province", side_effect=fake):
            out = await run_cmd(pl.price_adjust_push_cmd(MockEvent()))
        self.assertIn("常规播报已推送", out[-1]["text"])
        # 缺省目标（10001 群）实际收到播报
        self.assertEqual(len(ctx.sent_messages), 1)

    async def test_x11_advance_remind_mixed_rows_routing(self):
        """混合目标组按行分流：umo=文字+海报、webhook=仅文字（能力不再取首行）。"""
        cfg = self._rows_config(
            group_rows=[
                self._row("10001"),
                self._row("https://open.feishu.cn/open-apis/bot/v2/hook/abc"),
            ],
        )
        pl, ctx, cfg = make_plugin(name="x11", config=cfg)
        cfg["basic"]["change_remind_days"] = 3
        hook_texts = []
        patches = [
            mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(2),
            ),
            mock.patch.object(
                feishu,
                "send_webhook",
                side_effect=lambda t, text: hook_texts.append(text),
            ),
            mock.patch.object(
                pl,
                "get_or_gen_image",
                new_callable=mock.AsyncMock,
                return_value="p.png",
            ),
        ]
        for p in patches:
            p.start()
        try:
            ok = await pl._advance_remind(
                [("江苏", await pl._get_today("江苏"))], pl.prefs.push_rows()
            )
        finally:
            for p in patches:
                p.stop()
        self.assertTrue(ok)
        self.assertEqual(len(hook_texts), 1)  # webhook 仅文字
        umo_sends = [umo for umo, _ in ctx.sent_messages]
        self.assertEqual(
            umo_sends.count("default:GroupMessage:10001"), 2
        )  # umo = 文字 + 海报

    # ---------- oil_1011 涨跌额口径解析 ----------

    async def test_oil1011_resolve_mode_last_lazy(self):
        """≤2 天：last 口径且不触发预测拉取（懒获取，不触网）。"""
        pl, _ctx, _cfg = make_plugin(name="oil1011a")

        def boom(today):
            raise AssertionError("last 口径不得拉取预测")

        with (
            mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(5),
            ),
            mock.patch.object(plugin_main.forecast, "get_today_forecast", side_effect=boom),
        ):
            rows = await pl._collect_today(["江苏"])
            mode, fc = await pl._resolve_mode(rows, pl.store.today())
        self.assertEqual(mode, "last")
        self.assertIsNone(fc)

    async def test_oil1011_resolve_mode_window_official_switch(self):
        """窗口日口径切换：公告前 forecast、公告落地后 official。"""
        pl, _ctx, _cfg = make_plugin(name="oil1011b")
        est = {"dir": "drop", "official": False, "per_ton": -100, "delta": {"92": -0.1}}
        off = {
            "dir": "drop",
            "official": True,
            "per_ton": -645,
            "per_ton_diesel": -615,
            "delta": {"92": -0.51},
        }
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(1),  # 生效日=明天 → 窗口日=今天
        ):
            rows = await pl._collect_today(["江苏"])
            with mock.patch.object(
                plugin_main.forecast,
                "get_today_forecast",
                return_value=est,
            ):
                mode, fc = await pl._resolve_mode(rows, pl.store.today())
            self.assertEqual(mode, "forecast")
            with mock.patch.object(
                plugin_main.forecast,
                "get_today_forecast",
                return_value=off,
            ):
                mode2, fc2 = await pl._resolve_mode(rows, pl.store.today())
        self.assertEqual(mode2, "official")
        self.assertTrue(fc2["official"])

    async def test_oil1011_resolve_mode_over2_and_neutral(self):
        """>2 天：有预测→forecast；预测不可得→neutral 回退。"""
        pl, _ctx, _cfg = make_plugin(name="oil1011c")
        est = {"dir": "drop", "official": False, "per_ton": -100}
        with mock.patch.object(
            plugin_main.datasource,
            "fetch_province",
            side_effect=fetch_with_window(5, before_days_ago=10),
        ):
            rows = await pl._collect_today(["江苏"])
            with mock.patch.object(
                plugin_main.forecast,
                "get_today_forecast",
                return_value=est,
            ):
                mode, fc = await pl._resolve_mode(rows, pl.store.today())
            self.assertEqual(mode, "forecast")
            with mock.patch.object(
                plugin_main.forecast,
                "get_today_forecast",
                return_value=None,
            ):
                mode2, fc2 = await pl._resolve_mode(rows, pl.store.today())
        self.assertEqual(mode2, "neutral")
        self.assertIsNone(fc2)

    async def test_oil1011_daily_push_forecast_mode_content(self):
        """端到端：>7 天有预测时，推送文案为中性口径（无「提醒」标题）。"""
        pl, ctx, cfg = make_plugin(name="oil1011d")
        cfg["basic"]["change_remind_days"] = 0
        cfg["basic"]["provinces"] = ["江苏"]  # 单省：文字+图片，取文字链断言口径
        est = {"dir": "drop", "official": False, "per_ton": -100}
        with (
            mock.patch.object(
                plugin_main.datasource,
                "fetch_province",
                side_effect=fetch_with_window(5, before_days_ago=10),
            ),
            mock.patch.object(plugin_main.forecast, "get_today_forecast", return_value=est),
        ):
            await pl._daily_push()
        plains = [
            p.text
            for _, mc in ctx.sent_messages
            for p in mc.chain
            if type(p).__name__.endswith("Plain")
        ]
        self.assertTrue(plains)
        self.assertNotIn("提醒", plains[0])
        self.assertIn("预计每吨下调约 100 元", plains[0])


# ======================= 出网守卫（netguard，v1.5 提取共享） =======================


class TestNetGuard(unittest.TestCase):
    """netguard：公网解析校验与 IP 直连的守卫细节（datasource/feishu 共用）。"""

    def test_n01_resolve_rejects_private(self):
        """SSRF 守卫：解析到私网/环回地址时拒绝。"""
        with mock.patch.object(
            netguard.socket,
            "getaddrinfo",
            return_value=[(0, 0, 0, "", ("192.168.1.1", 443))],
        ):
            with self.assertRaises(netguard.NetGuardError):
                netguard.resolve_public_ip("example.com")

    def test_n02_resolve_rejects_mixed_records(self):
        """多解析结果中任一为非公网即整体拒绝（内网 IP 不放行）。"""
        with mock.patch.object(
            netguard.socket,
            "getaddrinfo",
            return_value=[
                (0, 0, 0, "", ("1.2.3.4", 443)),
                (0, 0, 0, "", ("127.0.0.1", 443)),
            ],
        ):
            with self.assertRaises(netguard.NetGuardError):
                netguard.resolve_public_ip("example.com")

    def test_n03_resolve_returns_first_global(self):
        with mock.patch.object(
            netguard.socket,
            "getaddrinfo",
            return_value=[
                (0, 0, 0, "", ("1.2.3.4", 443)),
                (0, 0, 0, "", ("5.6.7.8", 443)),
            ],
        ):
            self.assertEqual(netguard.resolve_public_ip("example.com"), "1.2.3.4")

    def test_n04_resolve_dns_failure(self):
        with mock.patch.object(netguard.socket, "getaddrinfo", side_effect=OSError("超时")):
            with self.assertRaises(netguard.NetGuardError):
                netguard.resolve_public_ip("example.com")

    def test_n05_guarded_request_dials_ip_with_sni(self):
        """TCP 连校验后的 IP，TLS SNI/证书仍校验原主机名（防 rebinding）。"""
        resp = mock.Mock()
        resp.status = 200
        resp.read.return_value = b"{}"
        conn = mock.Mock()
        conn.getresponse.return_value = resp
        with (
            mock.patch.object(
                netguard.socket,
                "getaddrinfo",
                return_value=[(0, 0, 0, "", ("1.2.3.4", 443))],
            ),
            mock.patch.object(netguard, "SNISafeConnection", return_value=conn) as mk_conn,
        ):
            status, raw = netguard.guarded_request("example.com", "GET", "/", timeout=5)
        self.assertEqual((status, raw), (200, b"{}"))
        # TCP 连校验后的 IP（第一个位置参数），SNI 走关键字参数传原主机名
        self.assertEqual(mk_conn.call_args.args, ("1.2.3.4",))
        self.assertEqual(mk_conn.call_args.kwargs.get("sni"), "example.com")
        self.assertEqual(mk_conn.call_args.kwargs.get("port"), 443)


# ======================= 飞书客户端（oil_1009） =======================


class TestFeishu(unittest.TestCase):
    """飞书客户端：目标分类、加签算法、请求构造与守卫接线。"""

    def test_p01_parse_webhook(self):
        t, err = feishu.parse_target("https://open.feishu.cn/open-apis/bot/v2/hook/abc123")
        self.assertEqual(err, "")
        self.assertEqual(t["kind"], "webhook")
        self.assertEqual(t["secret"], "")

    def test_p02_parse_webhook_with_secret(self):
        t, err = feishu.parse_target(
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc123##SEC"
        )
        self.assertEqual(err, "")
        self.assertEqual(t["kind"], "webhook")
        self.assertEqual(t["secret"], "SEC")

    def test_p03_parse_non_official_host_rejected(self):
        t, err = feishu.parse_target("https://evil.example.com/open-apis/bot/v2/hook/x")
        self.assertIsNone(t)
        self.assertIn("官方", err)

    def test_p04_feishu_ids_rejected_with_umo_hint(self):
        """飞书 ID 形态不再是目标：提示改用完整 UMO（经适配器发送）。"""
        for raw in ("ou_x1", "oc_g1", "13800138000", "a@b.co"):
            t, err = feishu.parse_target(raw)
            self.assertIsNone(t, raw)
            self.assertIn("完整 UMO", err, raw)

    def test_p05_parse_invalid(self):
        for raw in ("", "hello", "ou", "oc", "a@", "138"):
            t, _err = feishu.parse_target(raw)
            self.assertIsNone(t, raw)

    def test_p06_mask_target(self):
        m2 = feishu.mask_target(
            {
                "kind": "webhook",
                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc123",
            }
        )
        self.assertNotIn("v2/hook", m2)

    def test_p07_sign_secret(self):
        """官方加签算法：HMAC-SHA256（key=ts\\nsecret，空消息）再 base64。"""
        import base64
        import hashlib
        import hmac

        expected = base64.b64encode(
            hmac.new(b"1690000000\nsecret", digestmod=hashlib.sha256).digest()
        ).decode()
        self.assertEqual(feishu.sign_secret("secret", 1690000000), expected)

    def test_p09_request_rejects_non_official_host_before_dial(self):
        """白名单外的域在守卫请求前就拒绝（不发任何网络请求）。"""
        with mock.patch.object(
            feishu, "guarded_request", side_effect=AssertionError("不应发起请求")
        ):
            with self.assertRaises(feishu.FeishuError):
                feishu._request("evil.com", "POST", "/x", body=b"{}", headers={})

    def test_p10_send_webhook_payload(self):
        t = {
            "kind": "webhook",
            "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "secret": "",
        }
        with mock.patch.object(
            feishu, "guarded_request", return_value=(200, b'{"code": 0}')
        ) as mk:
            feishu.send_webhook(t, "hi")
        args = mk.call_args
        self.assertEqual(args.args[0], "open.feishu.cn")
        self.assertEqual(args.args[2], "/open-apis/bot/v2/hook/abc")
        body = json.loads(args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body, {"msg_type": "text", "content": {"text": "hi"}})

    def test_p11_send_webhook_signed(self):
        t = {
            "kind": "webhook",
            "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "secret": "SEC",
        }
        with mock.patch.object(
            feishu, "guarded_request", return_value=(200, b'{"code": 0}')
        ) as mk:
            feishu.send_webhook(t, "hi")
        body = json.loads(mk.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body["msg_type"], "text")
        self.assertTrue(body.get("timestamp"))
        self.assertTrue(body.get("sign"))

    def test_p12_webhook_error_code_raises(self):
        t = {
            "kind": "webhook",
            "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "secret": "",
        }
        with mock.patch.object(
            feishu,
            "guarded_request",
            return_value=(200, b'{"code": 19024, "msg": "blocked"}'),
        ):
            with self.assertRaises(feishu.FeishuError):
                feishu.send_webhook(t, "hi")


# ======================= 通用推送目标识别与行解析（oil_1010） =======================


class TestPushTarget(unittest.TestCase):
    """通用目标串识别器：平台格式自动分类、群/私语义校验。"""

    def test_t01_digits_to_umo_by_list(self):
        t, err = pushtarget.resolve_target("10001", group=True)
        self.assertEqual(err, "")
        self.assertEqual(t["kind"], "umo")
        self.assertEqual(t["identity"], "default:GroupMessage:10001")
        t, err = pushtarget.resolve_target("10001", group=False)
        self.assertEqual(t["identity"], "default:FriendMessage:10001")

    def test_t02_umo_passthrough_any_platform(self):
        t, _ = pushtarget.resolve_target("telegram:GroupMessage:900", group=True)
        self.assertEqual(t["kind"], "umo")
        self.assertEqual(t["identity"], "telegram:GroupMessage:900")

    def test_t03_webhook_with_secret(self):
        t, err = pushtarget.resolve_target(
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc##SEC", group=True
        )
        self.assertEqual(err, "")
        self.assertEqual(t["kind"], "feishu_webhook")
        self.assertEqual(t["feishu"]["secret"], "SEC")
        self.assertEqual(
            t["identity"], "https://open.feishu.cn/open-apis/bot/v2/hook/abc##SEC"
        )

    def test_t04_non_official_host_rejected(self):
        t, err = pushtarget.resolve_target("https://evil.com/hook/x", group=True)
        self.assertIsNone(t)
        self.assertTrue(err)

    def test_t05_feishu_ids_rejected_with_umo_hint(self):
        """飞书 ID 形态不再是目标：提示改用完整 UMO（经适配器发送）。"""
        for raw in ("oc_g1", "ou_x1", "13800138000", "a@b.co"):
            t, err = pushtarget.resolve_target(raw, group=True)
            self.assertIsNone(t, raw)
            self.assertIn("完整 UMO", err, raw)
            t, err = pushtarget.resolve_target(raw, group=False)
            self.assertIsNone(t, raw)
            self.assertIn("完整 UMO", err, raw)

    def test_t06_invalid(self):
        for raw in ("", "hello", "ou", "oc", "a@"):
            t, _err = pushtarget.resolve_target(raw, group=True)
            self.assertIsNone(t, raw)

    def test_t07_umo_beats_email_and_id_lookalikes(self):
        """完整 UMO 判断优先于邮箱/飞书 ID：微信 UMO 含 @、会话 ID 可能以 oc_/ou_ 开头。"""
        cases = (
            "微信_猫饼:FriendMessage:o9cq807CbLtxdxXIuqcMQvmxM0OA@im.wechat",
            "猫饼:GroupMessage:oc_7d4a4e8282b8bd317590e641b9f153fc",
            "猫饼:FriendMessage:ou_fd57d504b35dce747cf6d51f50976b49",
        )
        for raw in cases:
            t, err = pushtarget.resolve_target(raw, group=True)
            self.assertEqual(err, "", raw)
            self.assertEqual(t["kind"], "umo", raw)
            self.assertEqual(t["identity"], raw)
        # 纯邮箱仍拒绝
        t, err = pushtarget.resolve_target("someone@example.com", group=True)
        self.assertIsNone(t)
        self.assertIn("完整 UMO", err)


class TestPushRows(unittest.TestCase):
    """通用目标行解析：调度覆盖、限额、Web 载荷往返与校验。"""

    def setUp(self):
        self.prefs = Prefs(base_config())

    def test_q01_rows_parse_and_kinds(self):
        self.prefs.config["basic"]["push_group_targets"] = [
            {
                "id": "https://open.feishu.cn/open-apis/bot/v2/hook/abc##SEC",
                "frequency": "",
                "time": "",
                "limit": None,
            },
            {"id": "猫饼:GroupMessage:oc_g1", "frequency": "", "time": "", "limit": None},
        ]
        self.prefs.config["basic"]["push_private_targets"] = [
            {
                "id": "default:FriendMessage:123",
                "frequency": "daily",
                "time": "20:30",
                "limit": None,
            },
            {"id": "ou_x1", "frequency": "", "time": "", "limit": None},
        ]
        rows = self.prefs.push_rows()
        kinds = [r["kind"] for r in rows]
        # ou_x1（飞书 ID 形态）不再识别为目标，被跳过
        self.assertEqual(kinds, ["feishu_webhook", "umo", "umo"])
        self.assertEqual(rows[0]["feishu"]["secret"], "SEC")
        self.assertEqual(rows[2]["hour"], 20)
        self.assertEqual(rows[2]["minute"], 30)
        self.assertTrue(rows[2]["sched_override"])
        self.assertFalse(rows[0]["sched_override"])

    def test_q02_invalid_rows_skipped(self):
        self.prefs.config["basic"]["push_group_targets"] = [
            {"id": "https://evil.com/hook/x", "frequency": "", "time": "", "limit": None},
            {"id": "hello", "frequency": "", "time": "", "limit": None},
        ]
        self.assertEqual(self.prefs.push_rows(), [])

    def test_q03_web_roundtrip(self):
        payload = {
            "provinces": ["江苏"],
            "push_hour": 8,
            "push_minute": 0,
            "push_group_targets": [
                {
                    "id": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                    "frequency": "",
                    "time": "",
                    "limit": None,
                }
            ],
            "push_private_targets": [
                {
                    "id": "猫饼:FriendMessage:ou_x1",
                    "name": "Albert",
                    "frequency": "weekly:4",
                    "time": "12:30",
                    "limit": None,
                }
            ],
        }
        # 其余必填字段从 web_payload 缺省补齐（模拟页面提交）
        payload = {**self.prefs.web_payload(), **payload}
        self.assertEqual(self.prefs.apply_web_update(payload), [])
        b = self.prefs.config["basic"]
        self.assertEqual(
            b["push_group_targets"],
            [
                {
                    "id": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                    "name": "",
                    "frequency": "",
                    "time": "",
                    "limit": None,
                }
            ],
        )
        self.assertEqual(
            b["push_private_targets"],
            [
                {
                    "id": "猫饼:FriendMessage:ou_x1",
                    "name": "Albert",
                    "frequency": "weekly:4",
                    "time": "12:30",
                    "limit": None,
                }
            ],
        )
        # 往返再读：行（含名称）保持一致
        p = self.prefs.web_payload()
        self.assertEqual(p["push_group_targets"], b["push_group_targets"])
        self.assertEqual(p["push_private_targets"], b["push_private_targets"])

    def test_q04_validation_errors(self):
        payload = {**self.prefs.web_payload()}
        payload.update(
            {
                "push_group_targets": [
                    {
                        "id": "https://evil.com/hook",
                        "frequency": "",
                        "time": "",
                        "limit": None,
                    },
                    {"id": "10001", "frequency": "hourly", "time": "", "limit": None},
                    {"id": "10002", "frequency": "", "time": "25:00", "limit": None},
                    {"id": "10003", "frequency": "", "time": "", "limit": -5},
                    {"id": "10003", "frequency": "", "time": "", "limit": "很多"},
                ],
            }
        )
        errs = self.prefs.apply_web_update(payload)
        self.assertTrue(any("webhook" in e for e in errs))
        self.assertTrue(any("频率" in e for e in errs))
        self.assertTrue(any("时刻" in e for e in errs))
        self.assertTrue(any("限额" in e for e in errs))
        self.assertTrue(any("整数" in e for e in errs))
        # 校验失败不落盘：默认行保持不变（base_config 原始形状，无 name 键）
        self.assertEqual(
            self.prefs.config["basic"]["push_group_targets"],
            [{"id": "10001", "frequency": "", "time": "", "limit": None}],
        )

    def test_q05_defaults_and_payload_shape(self):
        p = self.prefs.web_payload()
        self.assertEqual(p["push_frequency"], "daily")
        self.assertEqual((p["push_hour"], p["push_minute"]), (9, 0))
        self.assertEqual(
            p["push_group_targets"],
            [{"id": "10001", "name": "", "frequency": "", "time": "", "limit": None}],
        )
        self.assertEqual(p["push_private_targets"], [])
        # 默认行继承全局调度
        rows = self.prefs.push_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["identity"], "default:GroupMessage:10001")
        self.assertEqual(rows[0]["frequency"], "daily")
        self.assertEqual((rows[0]["hour"], rows[0]["minute"]), (9, 0))


# ======================= 会话记录与订阅（oil_1010） =======================


class TestSeenSessions(unittest.TestCase):
    """见过的会话记录（Store 层）。"""

    def setUp(self):
        d = os.path.join(TEST_ROOT, "sessions", self.id().split(".")[-1])
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
        self.store = Store(
            os.path.join(d, "history.json"),
            os.path.join(d, "quota.json"),
            os.path.join(d, "events.json"),
            os.path.join(d, "seen_sessions.json"),
        )

    def test_s01_record_and_list(self):
        """记录去重、label 更新、bot/kind 解析、按最近活跃排序。"""
        self.store.record_seen_session("default:GroupMessage:10001", "小明")
        self.store.record_seen_session("lark:FriendMessage:ou_x", "")
        self.store.record_seen_session("default:GroupMessage:10001", "小红")
        sessions = self.store.all_seen_sessions()
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["umo"], "default:GroupMessage:10001")  # 最近活跃在前
        self.assertEqual(sessions[0]["label"], "小红")
        self.assertEqual(sessions[0]["bot"], "default")
        self.assertEqual(sessions[0]["kind"], "group")
        lark = next(s for s in sessions if s["bot"] == "lark")
        self.assertEqual(lark["kind"], "private")

    def test_s02_cap_keep_latest(self):
        """滚动保留：超上限移除最旧会话。"""
        for i in range(205):
            self.store.record_seen_session(f"p:GroupMessage:g{i}", "")
        self.store.record_seen_session("p:GroupMessage:g204", "活跃")
        sessions = self.store.all_seen_sessions()
        self.assertLessEqual(len(sessions), 200)
        self.assertIn("p:GroupMessage:g204", {s["umo"] for s in sessions})
        self.assertNotIn("p:GroupMessage:g0", {s["umo"] for s in sessions})


class TestSeenSessionHandlers(unittest.IsolatedAsyncioTestCase):
    """消息记录器、订阅/退订指令与 sessions API。"""

    async def test_s03_recorder_writes_and_throttles(self):
        pl, _ctx, _cfg = make_plugin(name="s03")
        ev = MockEvent()
        await pl.record_seen_session(ev)
        sessions = pl.store.all_seen_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["umo"], "default:GroupMessage:10001")
        self.assertIn("default:GroupMessage:10001", pl._seen_flushed)
        # 同会话限频窗口内再触发：不重复落盘（时间戳不变即未重写）
        first = sessions[0]["last"]
        await pl.record_seen_session(ev)
        again = pl.store.all_seen_sessions()[0]["last"]
        self.assertEqual(first, again)

    async def test_s04_subscribe_unsubscribe_roundtrip(self):
        pl, _ctx, cfg = make_plugin(name="s04")
        ev = MockEvent(umo="lark:GroupMessage:oc_new")
        out = await run_cmd(pl.push_subscribe_cmd(ev))
        self.assertIn("已订阅", out[-1]["text"])
        rows = cfg["basic"]["push_group_targets"]
        self.assertIn(
            {
                "id": "lark:GroupMessage:oc_new",
                "name": "",
                "frequency": "",
                "time": "",
                "limit": None,
            },
            rows,
        )
        # 重复订阅提示已在
        out = await run_cmd(pl.push_subscribe_cmd(ev))
        self.assertIn("无需重复订阅", out[-1]["text"])
        # 退订移除该行
        out = await run_cmd(pl.push_unsubscribe_cmd(ev))
        self.assertIn("已退订", out[-1]["text"])
        self.assertNotIn(
            "lark:GroupMessage:oc_new",
            [r["id"] for r in cfg["basic"]["push_group_targets"]],
        )
        out = await run_cmd(pl.push_unsubscribe_cmd(ev))
        self.assertIn("无需退订", out[-1]["text"])

    async def test_s05_private_subscribe_goes_to_priv_list(self):
        pl, _ctx, cfg = make_plugin(name="s05")
        ev = MockEvent(umo="lark:FriendMessage:ou_p1")
        out = await run_cmd(pl.push_subscribe_cmd(ev))
        self.assertIn("已订阅", out[-1]["text"])
        self.assertIn(
            "lark:FriendMessage:ou_p1",
            [r["id"] for r in cfg["basic"]["push_private_targets"]],
        )

    async def test_s06_sessions_api_registered_and_payload(self):
        pl, ctx, _cfg = make_plugin(name="s06")
        routes = [r[0] for r in ctx.apis]
        self.assertIn("/astrbot_plugin_oil_price/sessions/list", routes)
        pl.store.record_seen_session("default:GroupMessage:10001", "小明")
        resp = await pl._web_sessions_list()
        data = json.loads(resp.body)
        self.assertEqual(data["sessions"][0]["umo"], "default:GroupMessage:10001")
        self.assertEqual(data["sessions"][0]["bot"], "default")

    async def test_s07_core_sessions_merged(self):
        """sessions 数据源以核心库 umo_aliases 为主、被动记录为补充合并。"""
        import sqlite3

        data_root = os.path.join(TEST_ROOT, "core_data", self.id().split(".")[-1])
        shutil.rmtree(data_root, ignore_errors=True)
        os.makedirs(data_root, exist_ok=True)
        con = sqlite3.connect(os.path.join(data_root, "data_v4.db"))
        con.execute(
            "create table umo_aliases (created_at text, updated_at text, id integer,"
            " umo text, creator_sender_id text, auto_name text, user_alias text)"
        )
        con.execute(
            "insert into umo_aliases (umo, auto_name, user_alias) values"
            " ('猫饼:GroupMessage:oc_1', '油价群', '')"
        )
        con.commit()
        con.close()
        pl, _ctx, _cfg = make_plugin(name="s07")
        pl.store.record_seen_session("default:GroupMessage:10001", "小明")
        with mock.patch.object(
            plugin_main, "get_astrbot_data_path", return_value=data_root
        ):
            sessions = pl._all_sessions()
        umos = {s["umo"] for s in sessions}
        self.assertEqual(umos, {"猫饼:GroupMessage:oc_1", "default:GroupMessage:10001"})
        core = next(s for s in sessions if s["umo"] == "猫饼:GroupMessage:oc_1")
        self.assertEqual(core["label"], "油价群")
        self.assertEqual(core["bot"], "猫饼")
        self.assertEqual(core["kind"], "group")

    async def test_s08_sessions_filtered_by_active_platform(self):
        """已删除平台（旧 QQ 的 default 前缀）不再出现在会话列表（oil_1012）。"""
        pl, ctx, _cfg = make_plugin(name="s08")
        pl.store.record_seen_session("default:GroupMessage:10001", "老QQ群")
        pl.store.record_seen_session("猫饼:GroupMessage:oc_1", "飞书群")
        ctx.platform_manager = MockPlatformManager(["猫饼"])
        data = json.loads((await pl._web_sessions_list()).body)
        umos = [s["umo"] for s in data["sessions"]]
        self.assertIn("猫饼:GroupMessage:oc_1", umos)
        self.assertNotIn("default:GroupMessage:10001", umos)

    async def test_s09_sessions_unfiltered_without_platform_manager(self):
        """取不到平台实例集合时不过滤（保持原行为，避免误伤）。"""
        pl, _ctx, _cfg = make_plugin(name="s09")
        pl.store.record_seen_session("default:GroupMessage:10001", "老QQ群")
        data = json.loads((await pl._web_sessions_list()).body)
        self.assertEqual(data["sessions"][0]["umo"], "default:GroupMessage:10001")

    async def test_s10_hidden_session_filtered_and_restorable(self):
        """手动隐藏：列表不再返回该会话，且可一键恢复（只改插件配置）。"""
        pl, _ctx, cfg = make_plugin(name="s10")
        dead = "猫饼:GroupMessage:oc_dead"
        keep = "猫饼:GroupMessage:oc_keep"
        pl.store.record_seen_session(keep, "保留群")
        pl.store.record_seen_session(dead, "死群")
        with mock.patch.object(
            plugin_main, "request", FakeRequest({"action": "hide", "umo": dead})
        ):
            resp = await pl._web_sessions_hide()
        data = json.loads(resp.body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["hidden"], [dead])
        self.assertEqual(cfg["basic"]["hidden_sessions"], [dead])

        listing = json.loads((await pl._web_sessions_list()).body)
        self.assertEqual([s["umo"] for s in listing["sessions"]], [keep])
        self.assertEqual(listing["hidden"], [dead])
        self.assertEqual(listing["hidden_count"], 1)

        with mock.patch.object(plugin_main, "request", FakeRequest({"action": "clear"})):
            resp = await pl._web_sessions_hide()
        self.assertTrue(json.loads(resp.body)["ok"])
        listing2 = json.loads((await pl._web_sessions_list()).body)
        self.assertEqual(len(listing2["sessions"]), 2)
        self.assertEqual(listing2["hidden_count"], 0)

    async def test_s11_hidden_session_api_validation(self):
        """hide 缺 umo、action 非法 → 400；恢复单条走 show。"""
        pl, _ctx, _cfg = make_plugin(name="s11")
        with mock.patch.object(plugin_main, "request", FakeRequest({"action": "hide"})):
            self.assertEqual((await pl._web_sessions_hide()).status_code, 400)
        with mock.patch.object(plugin_main, "request", FakeRequest({"action": "nope"})):
            self.assertEqual((await pl._web_sessions_hide()).status_code, 400)
        umo = "猫饼:GroupMessage:oc_dead"
        for action in ("hide", "show"):
            with mock.patch.object(
                plugin_main, "request", FakeRequest({"action": action, "umo": umo})
            ):
                await pl._web_sessions_hide()
        self.assertEqual(pl.prefs.hidden_sessions(), [])

    async def test_s12_hidden_sessions_cleaning(self):
        """隐藏列表清洗：非 UMO 丢弃、去重、去空白。"""
        pl, _ctx, _cfg = make_plugin(name="s12")
        saved = pl.prefs.set_hidden_sessions(
            ["", None, "abc", " 猫饼:GroupMessage:oc1 ", "猫饼:GroupMessage:oc1"]
        )
        self.assertEqual(saved, ["猫饼:GroupMessage:oc1"])

    async def test_s13_cache_clear_today_and_all(self):
        """生图缓存清理（oil_1013）：today 只清当天 ai_*，all 清全部，monthly_ 不动。"""
        pl, _ctx, _cfg = make_plugin(name="s13")
        cache_dir = Path(plugin_main.TMP_DIR)
        cache_dir.mkdir(parents=True, exist_ok=True)
        today = pl.store.today()

        def _touch(name: str) -> None:
            target = cache_dir / name
            # 测试自检：文件名不得含路径分隔符或上级目录，限定在缓存目录内
            assert target.parent == cache_dir and ".." not in name
            target.write_text("x", encoding="utf-8")

        for name in (
            f"ai_江苏_{today}_abcd1234.png",
            f"ai_江苏_{today}_abcd1234.png.meta.json",
            "ai_江苏_2020-01-01_old.png",
            "monthly_2026-11.png",
        ):
            _touch(name)

        with mock.patch.object(plugin_main, "request", FakeRequest({"scope": "today"})):
            data = json.loads((await pl._web_cache_clear()).body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["removed"], 2)
        left = {p.name for p in cache_dir.iterdir()}
        self.assertIn("ai_江苏_2020-01-01_old.png", left)
        self.assertIn("monthly_2026-11.png", left)

        with mock.patch.object(plugin_main, "request", FakeRequest({"scope": "all"})):
            data = json.loads((await pl._web_cache_clear()).body)
        self.assertEqual(data["removed"], 1)
        left = {p.name for p in cache_dir.iterdir()}
        self.assertNotIn("ai_江苏_2020-01-01_old.png", left)
        self.assertIn("monthly_2026-11.png", left)

        with mock.patch.object(plugin_main, "request", FakeRequest({"scope": "x"})):
            self.assertEqual((await pl._web_cache_clear()).status_code, 400)


# ======================= 真实 API 冒烟（可选） =======================


@unittest.skipUnless(
    os.environ.get("OIL_LIVE") == "1",
    "真实冒烟默认跳过（消耗付费配额）；设 OIL_LIVE=1 开启",
)
class TestLiveSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_live_fetch(self):
        data = datasource.fetch_province("江苏", os.environ.get("OIL_APPKEY", ""))
        self.assertIn("92", data["fuels"])


class ReportResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.rows.append((test.id(), "✅ 通过", ""))

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.rows.append((test.id(), "❌ 失败", self._exc_info_to_string(err, test)))

    def addError(self, test, err):
        super().addError(test, err)
        self.rows.append((test.id(), "❌ 错误", self._exc_info_to_string(err, test)))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.rows.append((test.id(), "⏭ 跳过", reason))


class ReportRunner(unittest.TextTestRunner):
    resultclass = ReportResult


def write_report(result):
    plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docs = os.path.join(plugin_root, "docs")
    os.makedirs(docs, exist_ok=True)
    path = os.path.join(docs, f"测试报告_v{plugin_main.PLUGIN_VERSION}.md")
    passed = sum(1 for _, status, _ in result.rows if status == "✅ 通过")
    status = "✅ 全部通过" if result.wasSuccessful() else "❌ 存在失败"
    lines = [
        f"# 油价插件 v{plugin_main.PLUGIN_VERSION} 全量测试报告",
        "",
        f"- 执行时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- 总用例：{result.testsRun}",
        f"- 通过：{passed}",
        f"- 失败：{len(result.failures)}",
        f"- 错误：{len(result.errors)}",
        f"- 跳过：{len(result.skipped)}",
        f"- 定版结论：{status}",
        "",
        "| 用例 | 结果 | 说明 |",
        "|---|---|---|",
    ]
    for case, case_status, detail in result.rows:
        note = detail.splitlines()[-1] if detail else ""
        lines.append(f"| {case} | {case_status} | {note.replace('|', '/')} |")
    failures = [(c, d) for c, st, d in result.rows if st in ("❌ 失败", "❌ 错误")]
    if failures:
        lines += ["", "## 失败详情"]
        for case, detail in failures:
            lines += ["", f"### {case}", "~~~text", detail, "~~~"]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n测试报告：{path}")
    return path


if __name__ == "__main__":
    shutil.rmtree(TEST_ROOT, ignore_errors=True)
    os.makedirs(TEST_ROOT, exist_ok=True)
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules["__main__"])
    result = ReportRunner(verbosity=2).run(suite)
    write_report(result)
    shutil.rmtree(TEST_ROOT, ignore_errors=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
