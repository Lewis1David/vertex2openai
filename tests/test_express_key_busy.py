"""空闲 Key 轮询回归测试。

运行（在项目根目录，依赖已安装的 Python 环境）：
    python -m unittest discover -s tests -p "test_express_key_busy.py" -v
"""

import asyncio
import os
import sys
import types
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import api_helpers
import express_key_manager as key_manager_module
from express_key_manager import ExpressKeyManager
from models import OpenAIRequest


class DummyTracker:
    def __init__(self, *args, **kwargs):
        self.finalized = False
        self.req_id = "busy-key-test"

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return 0 if name in ("get_live_retry_seq", "get_live_retry_count") else None
        return _noop

    def is_live_aborted(self):
        return False

    def get_live_retry_seq(self):
        return 0


class DummyStats:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class StubManager(ExpressKeyManager):
    def __init__(self, keys):
        super().__init__()
        self._test_records = [
            {"key": key, "project_id": "", "enabled": True} for key in keys
        ]

    def get_records(self):
        return [dict(record, index=i) for i, record in enumerate(self._test_records)]


class FakeCookie:
    def check_cookie_ready(self):
        return (False, None, "", None, 401, "no cookie")


class FakeRequest:
    def __init__(self, manager):
        self.app = types.SimpleNamespace(
            state=types.SimpleNamespace(express_key_manager=manager)
        )

    async def is_disconnected(self):
        return False


def make_request():
    return OpenAIRequest(
        model="gemini-4-carbon",
        messages=[{"role": "user", "content": "hi"}],
        stream=False,
    )


class ExpressKeyManagerLeaseTests(unittest.TestCase):
    def test_idle_key_is_exclusive_and_released(self):
        manager = ExpressKeyManager()
        self.assertTrue(manager.try_acquire("key-a"))
        self.assertTrue(manager.is_busy("key-a"))
        self.assertFalse(manager.try_acquire("key-a"))
        self.assertTrue(manager.try_acquire("key-b"))
        self.assertEqual(manager.busy_snapshot(), {"key-a": 1, "key-b": 1})

        manager.release("key-a")
        self.assertFalse(manager.is_busy("key-a"))
        self.assertTrue(manager.is_busy("key-b"))
        self.assertTrue(manager.try_acquire("key-a"))
        manager.release("key-a")
        manager.release("key-b")
        self.assertEqual(manager.busy_snapshot(), {})

    def test_duplicate_release_does_not_make_counter_negative(self):
        manager = ExpressKeyManager()
        manager.release("never-acquired")
        manager.release("never-acquired")
        self.assertEqual(manager.busy_snapshot(), {})

    def test_forced_target_keeps_key_busy_until_all_owners_release(self):
        manager = ExpressKeyManager()
        self.assertTrue(manager.try_acquire("key-a"))
        # 只有控制台定向实测才 force；普通轮询仍会跳过这把 Key。
        self.assertTrue(manager.try_acquire("key-a", force=True))
        self.assertEqual(manager.busy_snapshot(), {"key-a": 2})
        manager.release("key-a")
        self.assertTrue(manager.is_busy("key-a"))
        manager.release("key-a")
        self.assertFalse(manager.is_busy("key-a"))

    def test_ordered_records_starts_at_round_robin_cursor(self):
        manager = StubManager(["k1", "k2", "k3"])
        with mock.patch.object(key_manager_module.app_state, "get_setting", return_value=True):
            first = manager.get_ordered_express_records()
            second = manager.get_ordered_express_records()
        self.assertEqual([r["key"] for r in first], ["k1", "k2", "k3"])
        self.assertEqual([r["key"] for r in second], ["k2", "k3", "k1"])
        self.assertEqual([r["index"] for r in second], [1, 2, 0])


class BusyAwareCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entered = {}
        self.gates = {}
        self.call_log = []
        self.clients = {}

        test = self

        class FakeClient:
            def __init__(self, record):
                self.key = record["key"]
                self.aio = types.SimpleNamespace(
                    models=types.SimpleNamespace(generate_content=self.generate_content)
                )

            async def generate_content(self, **kwargs):
                test.call_log.append(self.key)
                test.entered[self.key] = test.entered.get(self.key, 0) + 1
                if self.key in test.fail_once:
                    test.fail_once.remove(self.key)
                    await asyncio.sleep(0)
                    raise RuntimeError("retryable test failure")
                if test.fail_keys and self.key in test.fail_keys:
                    await asyncio.sleep(0)
                    raise RuntimeError("retryable test failure")
                gate = asyncio.Event()
                test.gates[self.key] = gate
                await gate.wait()
                return types.SimpleNamespace()

        class FakeUpstream:
            def prepare_express_context(self, request_obj, disable_sandbox=False):
                ctx = {
                    "request_obj": request_obj,
                    "gen_config_dict": {},
                    "prefill_text": "",
                    "prefill_active": False,
                    "has_search": False,
                    "thinking_resolved": None,
                    "base_model_name": request_obj.model,
                    "inj_settings": {},
                    "prompt_func": lambda messages: [],
                    "is_image_model": False,
                    "sandbox_spec": types.SimpleNamespace(enabled=False),
                    "synthetic_tool_name": "",
                }
                return ctx, None

            def build_key_call_spec(self, ctx, record, location_override=None):
                client = FakeClient(record)
                test.clients[record["key"]] = client
                return {
                    "client": client,
                    "model_to_call": ctx["base_model_name"],
                    "effective_location": "",
                    "fallback_model": None,
                    "fallback_client_factory": lambda: client,
                }

        self.fail_keys = set()
        self.fail_once = set()
        self.upstream = FakeUpstream()
        self.cookie = FakeCookie()
        original_get_setting = api_helpers.app_state.get_setting

        def _test_get_setting(key, default=None):
            # 走成本较低的假流式分支完成流式生命周期测试，不访问真实上游。
            if key == "fake_streaming":
                return True
            return original_get_setting(key, default)

        async def fake_sse_chunks(**kwargs):
            yield (
                'data: {"id":"busy-key-stream","object":"chat.completion.chunk",'
                '"choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},'
                '"finish_reason":null}]}\n\n'
            )

        self.patches = [
            mock.patch.object(api_helpers, "CallTraceTracker", DummyTracker),
            mock.patch.object(api_helpers.app_state, "get_setting", new=_test_get_setting),
            mock.patch.object(api_helpers, "validate_request_schemas", lambda *a, **k: None),
            mock.patch.object(api_helpers, "is_gemini_response_valid", lambda *a, **k: True),
            mock.patch.object(api_helpers, "extract_gemini_chunk_debug_dict", lambda *a, **k: {}),
            mock.patch.object(
                api_helpers,
                "convert_to_openai_format",
                lambda *a, **k: {
                    "choices": [
                        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                    ]
                },
            ),
            mock.patch.object(
                api_helpers,
                "_record_usage",
                lambda *a, **k: {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                    "cached_tokens": 0,
                    "thoughts_tokens": 0,
                    "initial_prompt_tokens": 0,
                    "output_tokens": 1,
                },
            ),
            mock.patch.object(api_helpers, "_prepend_prefill", lambda *a, **k: None),
            mock.patch.object(api_helpers, "strip_stream_fc_args_from_config", lambda cfg: cfg),
            mock.patch.object(
                api_helpers, "_chunk_openai_response_dict_for_sse", new=fake_sse_chunks
            ),
            mock.patch.object(api_helpers, "wants_usage", lambda *a, **k: False),
            mock.patch.object(api_helpers, "stats", DummyStats()),
            mock.patch.object(api_helpers, "get_retry_settings", lambda: (2, 0.01)),
            mock.patch.object(api_helpers, "is_retryable_exception", lambda *a, **k: True),
            mock.patch.object(api_helpers, "is_express_auth_or_billing_error", lambda *a, **k: False),
            mock.patch.object(api_helpers, "extract_upstream_error", lambda *a, **k: (502, "test upstream failed")),
            mock.patch.object(api_helpers, "extract_retry_after_seconds", lambda *a, **k: None),
        ]
        for patcher in self.patches:
            patcher.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self):
        for patcher in reversed(self.patches):
            patcher.stop()

    def _start(self, manager):
        return asyncio.create_task(
            api_helpers.execute_unified_completion(
                make_request(),
                FakeRequest(manager),
                primary_channel="express",
                express_upstream=self.upstream,
                cookie_upstream=self.cookie,
            )
        )

    async def _wait_until(self, predicate, timeout=2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                raise AssertionError("condition not reached before timeout")
            await asyncio.sleep(0.02)

    def _entered(self, key, count=1):
        return self.entered.get(key, 0) >= count

    def _release(self, key):
        gate = self.gates.get(key)
        self.assertIsNotNone(gate, f"no in-flight call holding {key}")
        gate.set()

    async def test_round_robin_skips_busy_key_and_waits_if_all_busy(self):
        manager = StubManager(["k1", "k2"])
        first = self._start(manager)
        await self._wait_until(lambda: self._entered("k1"))
        self.assertEqual(manager.busy_snapshot(), {"k1": 1})

        # 让第二次轮询的起点正好落在忙碌的 k1，验证它会跳过 k1 选用 k2。
        manager.round_robin_index = 0
        second = self._start(manager)
        await self._wait_until(lambda: self._entered("k2"))
        self.assertEqual(manager.busy_snapshot(), {"k1": 1, "k2": 1})

        # 两把都忙时，第三个请求只能等待，不能并发复用 k1/k2。
        manager.round_robin_index = 0
        busy_before = manager.busy_snapshot()
        third = self._start(manager)
        await asyncio.sleep(0.25)
        self.assertFalse(third.done())
        self.assertEqual(manager.busy_snapshot(), busy_before)
        self.assertEqual(self.call_log, ["k1", "k2"])

        # 释放 k2 后，第一个等待者应拿到它；k1 仍只属于第一个请求。
        self._release("k2")
        second_response = await asyncio.wait_for(second, 2)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(manager.busy_snapshot(), {"k1": 1})
        # third 睡眠轮询后占用 k2（第二次进入 k2 是另一个新 gate），k1 仍保持占用。
        await self._wait_until(lambda: self._entered("k2", 2))
        await self._wait_until(lambda: manager.busy_snapshot() == {"k1": 1, "k2": 1})
        self.assertFalse(first.done())

        self._release("k1")
        first_response = await asyncio.wait_for(first, 2)
        self._release("k2")
        third_response = await asyncio.wait_for(third, 2)
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(third_response.status_code, 200)
        self.assertEqual(manager.busy_snapshot(), {})

    async def test_failed_attempt_releases_key_for_retry(self):
        manager = StubManager(["k1", "k2"])
        self.fail_once = {"k1"}
        task = self._start(manager)
        # k1 失败后应被释放；重试会拿到空闲的 k2 并阻塞在那里。
        await self._wait_until(lambda: self._entered("k2"))
        self.assertEqual(manager.busy_snapshot(), {"k2": 1})
        manager.round_robin_index = 0
        other = self._start(manager)
        # 新的请求不应被 k1 的旧占用挡住，也不应抢占正在使用的 k2。
        await self._wait_until(lambda: manager.busy_snapshot() == {"k1": 1, "k2": 1})
        await self._wait_until(lambda: self._entered("k1", 2))
        self.assertEqual(self.call_log, ["k1", "k2", "k1"])

        self._release("k2")
        response = await asyncio.wait_for(task, 3)
        self.assertEqual(response.status_code, 200)
        self._release("k1")
        other_response = await asyncio.wait_for(other, 3)
        self.assertEqual(other_response.status_code, 200)
        self.assertEqual(manager.busy_snapshot(), {})

    async def test_exhausted_request_leaves_no_stale_busy_state(self):
        manager = StubManager(["k1", "k2"])
        self.fail_keys = {"k1", "k2"}
        response = await asyncio.wait_for(self._start(manager), 3)
        self.assertGreaterEqual(response.status_code, 500)
        self.assertEqual(manager.busy_snapshot(), {})

    async def test_stream_holds_key_until_response_generator_finishes(self):
        manager = StubManager(["k1"])
        stream_req = make_request().model_copy(update={"stream": True})
        response = await asyncio.wait_for(
            api_helpers.execute_unified_completion(
                stream_req,
                FakeRequest(manager),
                primary_channel="express",
                express_upstream=self.upstream,
                cookie_upstream=self.cookie,
            ),
            2,
        )
        self.assertEqual(manager.busy_snapshot(), {})

        async def consume():
            chunks = []
            async for chunk in response.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                chunks.append(text)
            return chunks

        consumer = asyncio.create_task(consume())
        await self._wait_until(lambda: self._entered("k1"))
        self.assertEqual(manager.busy_snapshot(), {"k1": 1})
        self.assertFalse(consumer.done())

        # 流还开着时到达的第二个请求必须跳过 k1；只有一把 Key，所以它只能排队。
        manager.round_robin_index = 0
        second = self._start(manager)
        await asyncio.sleep(0.25)
        self.assertFalse(second.done())
        self.assertEqual(manager.busy_snapshot(), {"k1": 1})

        self._release("k1")
        chunks = await asyncio.wait_for(consumer, 2)
        self.assertTrue(any("hello" in chunk for chunk in chunks))
        await self._wait_until(lambda: self._entered("k1", 2))
        self._release("k1")
        second_response = await asyncio.wait_for(second, 2)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(manager.busy_snapshot(), {})

    async def test_cancelled_stream_generator_releases_key(self):
        manager = StubManager(["k1"])
        stream_req = make_request().model_copy(update={"stream": True})
        response = await api_helpers.execute_unified_completion(
            stream_req,
            FakeRequest(manager),
            primary_channel="express",
            express_upstream=self.upstream,
            cookie_upstream=self.cookie,
        )

        async def consume():
            async for _chunk in response.body_iterator:
                pass

        consumer = asyncio.create_task(consume())
        await self._wait_until(lambda: self._entered("k1"))
        self.assertEqual(manager.busy_snapshot(), {"k1": 1})

        consumer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await consumer
        await self._wait_until(lambda: manager.busy_snapshot() == {})
        self.assertFalse(manager.is_busy("k1"))


if __name__ == "__main__":
    unittest.main()
