from __future__ import annotations

import json
import unittest
from pathlib import Path

from cloud_new.pipeline import route_pre_agent_text, should_probe_control_intent


WAV_CASES_PATH = Path(__file__).resolve().parents[1] / "wav" / "pre_agent_router_cases.json"


class PreAgentRouterTests(unittest.TestCase):
    def test_empty_text_is_ignored(self) -> None:
        for text in ["", "   ", "\n\t"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, False)
                self.assertEqual(result.intent_type, "empty")
                self.assertEqual(result.user_text, "")
                self.assertEqual(result.reason, "empty_text")

    def test_cancel_texts_are_control_only(self) -> None:
        for text in ["取消", "停止", "停下", "别说了", "不要说了", "够了", "不用了", "算了", "太吵了", "别吵了", "安静点", "stop", "STOP"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, False)
                self.assertEqual(result.intent_type, "stop")
                self.assertEqual(result.reason, "cancel_text")

    def test_ambiguous_cancel_sentences_probe_without_direct_control(self) -> None:
        for text in ["你太吵了", "能不能停下", "请你别说了", "声音太大了。", "别吵了好吗"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, True)
                self.assertEqual(result.intent_type, "normal")
                self.assertTrue(should_probe_control_intent(text))

    def test_goodbye_texts_end_session(self) -> None:
        for text in ["拜拜", "拜拜了", "拜拜啦", "拜拜咯", "拜拜喽", "再见", "结束对话", "退出", "bye", "Goodbye"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, False)
                self.assertEqual(result.intent_type, "end_session")
                self.assertEqual(result.reason, "goodbye_text")

    def test_device_action_texts_are_control_only(self) -> None:
        expected = {
            "下一首": "next",
            "上一首": "previous",
            "小声点": "volume_down",
            "大声点": "volume_up",
            "暂停": "pause",
        }

        for text, action in expected.items():
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, False)
                self.assertEqual(result.intent_type, "device_action")
                self.assertEqual(result.device_action_hint, action)

    def test_normal_text_goes_to_agent(self) -> None:
        result = route_pre_agent_text("  你好，小智  ")

        self.assertIs(result.should_call_agent, True)
        self.assertEqual(result.intent_type, "normal")
        self.assertEqual(result.user_text, "你好，小智")
        self.assertIsNone(result.reason)

    def test_contains_cancel_word_does_not_short_circuit(self) -> None:
        for text in ["不是让你停下", "先别停下", "不要停下", "别停下，继续", "等会儿再停下", "我不是要暂停", "请你先不要停下"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, True)

    def test_long_text_containing_stop_word_goes_to_agent(self) -> None:
        for text in ["你能不能先停下讲另一个故事", "这个声音太大了但是先继续说完", "等一下不要停下"]:
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, True)

    def test_control_probe_trigger_only_marks_suspected_control(self) -> None:
        cases = {
            "今天天气怎么样": False,
            "给我讲个故事": False,
            "能不能停下": True,
            "先不要结束，继续说": True,
            "你声音有点大但是继续说完": True,
            "我想退出这个话题，不是结束会话": True,
            "请把音量调大一点": True,
        }

        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertIs(should_probe_control_intent(text), expected)

    def test_control_text_allows_terminal_punctuation(self) -> None:
        expected = {
            "停下。": ("stop", None),
            "够了！": ("stop", None),
            "再见。": ("end_session", None),
            "拜拜喽~": ("end_session", None),
            "拜拜喽～": ("end_session", None),
            "再见~": ("end_session", None),
            "下一首。": ("device_action", "next"),
            "暂停。": ("device_action", "pause"),
        }

        for text, (intent_type, action) in expected.items():
            with self.subTest(text=text):
                result = route_pre_agent_text(text)

                self.assertIs(result.should_call_agent, False)
                self.assertEqual(result.intent_type, intent_type)
                self.assertEqual(result.device_action_hint, action)

    def test_feedback_text_enters_agent_with_hint(self) -> None:
        result = route_pre_agent_text("以后回答短一点")

        self.assertIs(result.should_call_agent, True)
        self.assertIsNotNone(result.agent_hint)

    def test_feedback_text_allows_terminal_punctuation(self) -> None:
        result = route_pre_agent_text("我不喜欢你一直追问。")

        self.assertIs(result.should_call_agent, True)
        self.assertEqual(result.intent_type, "normal")
        self.assertIsNotNone(result.agent_hint)

    def test_wav_resource_manifest_matches_router_rules(self) -> None:
        cases = json.loads(WAV_CASES_PATH.read_text(encoding="utf-8"))

        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                result = route_pre_agent_text(expected["text"])

                self.assertEqual(result.intent_type, expected["intent_type"])
                self.assertEqual(result.should_call_agent, expected["should_call_agent"])
                self.assertEqual(result.reason, expected.get("reason"))
                self.assertEqual(result.device_action_hint, expected.get("device_action_hint"))
                self.assertEqual(result.agent_hint, expected.get("agent_hint"))


if __name__ == "__main__":
    unittest.main()
