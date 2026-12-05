import asyncio
import pathlib
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from core.app_state import AppState
from services.application_service import ChatApplicationService, HISTORY_SEPARATOR


class ApplicationTests(unittest.TestCase):
    def test_vision_provider_has_input_output_and_sdk_retry_limits(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from services.chat.input_budget import MODEL_INPUT_BYTES, ModelBudgetExceeded
        from services.chat.vision_generation import describe_images

        async def replay():
            generate = AsyncMock(return_value=SimpleNamespace(text="合规图片回复", candidates=[]))

            class _FakeAio:
                async def __aenter__(self):
                    return SimpleNamespace(models=SimpleNamespace(generate_content=generate))

                async def __aexit__(self, *_exc):
                    return False

            client_cls = Mock(return_value=SimpleNamespace(aio=_FakeAio()))
            sample_images = [{"raw": b"\x89PNG\r\n\x1a\n" + b"0" * 32, "mimeType": "image/png"}]
            with patch.dict("os.environ", {"GEMINI_API_KEY": "synthetic-vision-key"}), patch(
                "services.chat.vision_generation.genai.Client", client_cls
            ):
                reply = await describe_images(sample_images, "合成附言")
                self.assertEqual(reply, "合规图片回复")
                self.assertEqual(generate.await_args.kwargs["config"].max_output_tokens, 1024)
                self.assertEqual(client_cls.call_args.kwargs["http_options"].retry_options.attempts, 1)

                generate.reset_mock()
                oversize_caption = "中" * (MODEL_INPUT_BYTES // 3 + 100)
                with self.assertRaises(ModelBudgetExceeded):
                    await describe_images(sample_images, oversize_caption)
                generate.assert_not_awaited()

        asyncio.run(replay())

    def test_context_preserves_protocol_windows_and_separator_policy(self):
        history = [{"role": "user", "content": str(i)} for i in range(25)]
        history.insert(22, {"role": "system", "content": HISTORY_SEPARATOR})
        http, _ = ChatApplicationService.history_context(history, limit=20, after_separator=False)
        ws, _ = ChatApplicationService.history_context(history, limit=10, after_separator=True)
        self.assertEqual(len(http), 20)
        self.assertEqual([m["content"] for m in ws], ["22", "23", "24"])

    def test_failed_history_commit_never_publishes_in_memory_success(self):
        state = AppState()
        state.user_chat_history["owner"] = [{"role": "user", "content": "original"}]
        store = Mock()
        store.save.side_effect = OSError("disk full")
        service = ChatApplicationService(state, store, None, None)
        with self.assertRaises(OSError):
            service.commit_history("owner", [{"role": "assistant", "content": "new"}])
        self.assertEqual(state.user_chat_history["owner"], [{"role": "user", "content": "original"}])

    def test_model_boundary_strips_locations_from_every_context_partition(self):
        messages = ChatApplicationService.messages("lat=31.234567", [{"role": "user", "content": "31.234567,121.765432"}], "longitude:121.765432", {"role": "user", "content": "hello 31.234567,121.765432"})
        self.assertNotIn("31.234567", str(messages))
        self.assertNotIn("121.765432", str(messages))

    def test_shared_session_serializes_http_ws_and_interaction_for_same_owner(self):
        async def scenario():
            state = AppState()
            entered = []
            active = 0
            async def run(protocol):
                nonlocal active
                async with state.sessions.session("owner"):
                    active += 1
                    self.assertEqual(active, 1)
                    entered.append(protocol)
                    await asyncio.sleep(0)
                    active -= 1
            await asyncio.gather(*(run(p) for p in ("http", "ws", "interaction")))
            self.assertEqual(len(entered), 3)
        asyncio.run(scenario())


class TestTextUtils(unittest.TestCase):
    def test_reply_removes_timestamps_and_action_narrative(self):
        from core.text_utils import sanitize_taki_reply

        self.assertEqual(sanitize_taki_reply("【08-22 17:22】*看向窗外*\n今天怎么样？"), "今天怎么样？")

    def test_chat_keeps_newlines_and_does_not_split_sentences(self):
        from core.text_utils import sanitize_taki_reply

        text = "第一句。第二句。\n等会一起吃。"
        self.assertEqual(sanitize_taki_reply(text), text)

    def test_repeated_tail_is_removed_without_changing_user_input(self):
        from core.text_utils import clean_short_term_history

        tail = "你这家伙，真拿你没办法。"
        user = {"role": "user", "content": tail}
        history = [user] + [{"role": "assistant", "content": f"答复{i}\n{tail}"} for i in range(3)]
        cleaned, tails = clean_short_term_history(history)
        self.assertIn(tail, tails)
        self.assertEqual(cleaned[0], user)
        self.assertEqual([m["content"] for m in cleaned[1:]], ["答复0", "答复1", "答复2"])
        self.assertTrue(history[1]["content"].endswith(tail))

    def test_history_timestamp_does_not_mutate_saved_message(self):
        from core.text_utils import with_history_timestamp

        original = {"role": "user", "content": "早上好", "ts": 1000}
        self.assertIn("08:00", with_history_timestamp(original)["content"])
        self.assertEqual(original["content"], "早上好")

    def test_emoji_and_similarity_helpers(self):
        from unittest.mock import patch
        from core.text_utils import inject_emojis, is_repetitive_reply

        with patch("core.text_utils.random.random", return_value=1):
            self.assertEqual(inject_emojis("你好😀"), "你好")
        self.assertTrue(is_repetitive_reply("一起 吃饭", ["一起吃饭"]))
        self.assertFalse(is_repetitive_reply("一起吃饭", ["一起吃饭"] + ["天气很好"] * 10))
        self.assertFalse(is_repetitive_reply(" ", [" "]))

    def test_polluted_tail_helpers(self):
        from core.text_utils import detect_polluted_tails, strip_polluted_tail

        tail = "我会一直在这里等着你。"
        self.assertEqual(detect_polluted_tails([tail, tail]), [])
        self.assertEqual(strip_polluted_tail(f"正文\n{tail}\n{tail}", [tail]), "正文")

    def test_history_separator_is_unchanged(self):
        from core.text_utils import with_history_timestamp

        separator = {"role": "system", "content": "──── 新的一天 ────", "ts": 1000}
        self.assertIs(with_history_timestamp(separator), separator)
        self.assertEqual(with_history_timestamp({}), {})


if __name__ == "__main__":
    unittest.main()
