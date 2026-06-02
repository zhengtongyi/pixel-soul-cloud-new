from __future__ import annotations

import io
import unittest
import wave
from collections.abc import AsyncIterator

from cloud_new.clients.agent_client import (
    AgentProviderError,
    AgentProviderInfo,
    AgentRequest,
    AgentResult,
    AgentStreamEvent,
    AgentTiming,
)
from cloud_new.clients.asr_client import (
    ASR_INPUT_EMPTY,
    ASR_PROVIDER_BUSY,
    AsrInputError,
    AsrProviderError,
    AsrProviderInfo,
    AsrRequest,
    AsrResult,
    AsrTiming,
)
from cloud_new.clients.tts_client import TTS_PROVIDER_BUSY, TtsAudioRef, TtsProviderError, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from cloud_new.pipeline import AudioTurnInput, AudioUploadInfo
from cloud_new.pipeline.voice_pipeline import PipelineAudioChunk, PipelineError, VoicePipeline, VoicePipelineConfig


class VoicePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_transcribe_audio_builds_asr_request_and_returns_text(self) -> None:
        asr = FakeAsrClient(transcript="hello")
        pipeline = VoicePipeline(asr_client=asr, agent_client=FakeAgentClient(), tts_client=FakeTtsClient())

        transcript = await pipeline.transcribe_audio(audio_input())

        self.assertEqual(transcript, "hello")
        self.assertEqual(asr.requests[0].metadata.sample_rate, 16000)
        self.assertEqual(asr.requests[0].audio_bytes, b"\x00\x00")

    async def test_run_text_turn_sends_pcm_chunks(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        tts = FakeTtsClient()
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=tts)

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual(agent.stream_requests[0].metadata.agent_session_key, "secret-key")
        self.assertEqual(tts.requests[0].metadata.device_id, "dev")
        self.assertEqual(tts.stream_requests, [])
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].kind, "reply")
        self.assertEqual(chunks[0].text, "这是回复内容完成。")
        self.assertEqual(chunks[0].audio_format, "pcm_s16le")
        self.assertEqual(chunks[0].sample_rate, 16000)
        self.assertEqual(chunks[0].channels, 1)
        self.assertEqual(chunks[0].bits_per_sample, 16)
        self.assertGreater(len(chunks[0].pcm_bytes), 0)

    async def test_run_text_turn_emits_reply_text_after_tts_starts_before_pcm(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        order: list[str] = []
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=FakeTtsClient(order=order))

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            order.append(f"text:{kind}:{chunk_index}:{text}")

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            order.append(f"audio:{chunk.kind}:{chunk.chunk_index}:{chunk.text}")

        await pipeline.run_text_turn(
            **stream_kwargs(user_text="hello", kind="reply"),
            send_reply_text=send_reply_text,
            send_chunk=send_chunk,
        )

        self.assertEqual(
            order,
            [
                "tts:这是回复内容完成。",
                "text:reply:1:这是回复内容完成。",
                "audio:reply:1:这是回复内容完成。",
            ],
        )

    async def test_run_text_turn_emits_reply_text_once_before_pcm_chunk(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        order: list[str] = []
        tts = FakeTtsClient(
            audio_ref=TtsAudioRef(bytes_data=b"\x01\x00\x02\x00", format="pcm_s16le", sample_rate=16000, channels=1, bit_depth=16),
            order=order,
        )
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=tts)

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            order.append(f"text:{kind}:{chunk_index}:{text}")

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            order.append(f"audio:{chunk.kind}:{chunk.chunk_index}:{chunk.text}:{len(chunk.pcm_bytes)}")

        await pipeline.run_text_turn(
            **stream_kwargs(user_text="hello", kind="reply"),
            send_reply_text=send_reply_text,
            send_chunk=send_chunk,
        )

        self.assertEqual(
            order,
            [
                "tts:这是回复内容完成。",
                "text:reply:1:这是回复内容完成。",
                "audio:reply:1:这是回复内容完成。:4",
            ],
        )
        self.assertEqual(tts.stream_requests, [])

    async def test_run_text_turn_sends_non_streaming_normalized_pcm_directly(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        order: list[str] = []
        tts = FakeTtsClient(
            audio_ref=TtsAudioRef(bytes_data=b"\x01\x00" * 2500, format="pcm_s16le", sample_rate=16000, channels=1, bit_depth=16),
            order=order,
        )
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=tts)

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            order.append(f"text:{kind}:{chunk_index}:{text}")

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            order.append(f"audio:{chunk.kind}:{chunk.chunk_index}:{len(chunk.pcm_bytes)}")

        await pipeline.run_text_turn(
            **stream_kwargs(user_text="hello", kind="reply"),
            send_reply_text=send_reply_text,
            send_chunk=send_chunk,
        )

        self.assertEqual(
            order,
            [
                "tts:这是回复内容完成。",
                "text:reply:1:这是回复内容完成。",
                "audio:reply:1:5000",
            ],
        )
        self.assertEqual(tts.stream_requests, [])

    async def test_run_text_turn_does_not_emit_reply_text_when_tts_fails(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        order: list[str] = []
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=agent,
            tts_client=FakeTtsClient(error=TtsProviderError("tts_provider_error", "tts boom"), order=order),
        )

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            order.append(f"text:{kind}:{chunk_index}:{text}")

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            order.append(f"audio:{chunk.kind}:{chunk.chunk_index}:{chunk.text}")

        with self.assertRaises(PipelineError) as ctx:
            await pipeline.run_text_turn(
                **stream_kwargs(user_text="hello", kind="reply"),
                send_reply_text=send_reply_text,
                send_chunk=send_chunk,
            )

        self.assertEqual(ctx.exception.code, "tts_failed")
        self.assertEqual(order, ["tts:这是回复内容完成。"])

    async def test_run_text_turn_does_not_emit_reply_text_when_tts_outputs_empty_pcm(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()])
        order: list[str] = []
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=agent,
            tts_client=FakeTtsClient(
                audio_ref=TtsAudioRef(bytes_data=b"", format="pcm_s16le", sample_rate=16000, channels=1, bit_depth=16),
                order=order,
            ),
        )

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            order.append(f"text:{kind}:{chunk_index}:{text}")

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            order.append(f"audio:{chunk.kind}:{chunk.chunk_index}:{chunk.text}")

        with self.assertRaises(PipelineError) as ctx:
            await pipeline.run_text_turn(
                **stream_kwargs(user_text="hello", kind="reply"),
                send_reply_text=send_reply_text,
                send_chunk=send_chunk,
            )

        self.assertEqual(ctx.exception.code, "audio_normalize_failed")
        self.assertEqual(order, ["tts:这是回复内容完成。"])

    async def test_agent_request_adds_display_safe_complete_reply_hint(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="好的。"), done_event()])
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=FakeTtsClient())

        await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        hint = agent.stream_requests[0].agent_hint or ""
        self.assertIn("自然、连贯、完整的中文口语", hint)
        self.assertIn("使用 。！？!?；，, 断句", hint)
        self.assertIn("每句话尽可能保持十到二十五个字", hint)
        self.assertIn("如果文本较长，请拆成多句", hint)
        self.assertNotIn("一到两句", hint)
        self.assertNotIn("不超过20个字符", hint)
        self.assertIn("不要输出表情符号", hint)
        self.assertIn("数字请改用中文数字表达", hint)
        self.assertIn("仅使用3500常用汉字", hint)

    async def test_agent_request_preserves_route_hint(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="好的。"), done_event()])
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=FakeTtsClient())
        kwargs = stream_kwargs(user_text="hello", kind="reply")
        kwargs["agent_hint"] = "用户反馈声音或表达太打扰，请降低打扰感。"

        await run_text_turn(pipeline, **kwargs)

        hint = agent.stream_requests[0].agent_hint or ""
        self.assertIn("用户反馈声音或表达太打扰", hint)
        self.assertIn("自然、连贯、完整的中文口语", hint)
        self.assertIn("每句话尽可能保持十到二十五个字", hint)
        self.assertNotIn("不超过20个字符", hint)

    async def test_agent_delta_sentence_is_synthesized_before_done(self) -> None:
        order: list[str] = []
        tts = FakeTtsClient(order=order)
        agent = FakeAgentClient(stream_events=stream_with_done_probe(order))
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=agent,
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertLess(order.index("tts:这是一句完整语音回复。"), order.index("agent:done"))

    async def test_tts_prefetch_continues_agent_stream_while_first_tts_runs(self) -> None:
        order: list[str] = []

        async def events() -> AsyncIterator[AgentStreamEvent]:
            yield AgentStreamEvent(event_type="delta", delta="第一句完整语音回复呀。")
            order.append("agent:after_first")
            yield AgentStreamEvent(event_type="delta", delta="第二句完整语音回复呀。")
            order.append("agent:done")
            yield done_event()

        tts = FakeTtsClient(order=order, delay_s=0.05, append_done=True)
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=events()),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80, tts_prefetch_queue_size=3, tts_concurrency=1),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertLess(order.index("agent:done"), order.index("tts_done:第一句完整语音回复呀。"))
        self.assertEqual([request.text for request in tts.requests], ["第一句完整语音回复呀。", "第二句完整语音回复呀。"])
        self.assertEqual([chunk.text for chunk in chunks], ["第一句完整语音回复呀。", "第二句完整语音回复呀。"])

    async def test_empty_transcript_raises_pipeline_error_without_agent_or_tts(self) -> None:
        agent = FakeAgentClient()
        tts = FakeTtsClient()
        pipeline = VoicePipeline(asr_client=FakeAsrClient(transcript=""), agent_client=agent, tts_client=tts)

        with self.assertRaises(PipelineError) as ctx:
            await pipeline.transcribe_audio(audio_input())

        self.assertEqual(ctx.exception.code, "audio_empty_transcript")
        self.assertEqual(agent.stream_requests, [])
        self.assertEqual(tts.requests, [])

    async def test_empty_asr_payload_is_ignored_like_empty_transcript(self) -> None:
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(error=AsrInputError(ASR_INPUT_EMPTY, "ASR audio_bytes is empty")),
            agent_client=FakeAgentClient(),
            tts_client=FakeTtsClient(),
        )

        with self.assertRaises(PipelineError) as ctx:
            await pipeline.transcribe_audio(audio_input())

        self.assertEqual(ctx.exception.code, "audio_empty_transcript")

    async def test_noise_transcript_raises_pipeline_error_without_agent_or_tts(self) -> None:
        cases = ("Ah.", "c", "嗯。", "咳咳")
        for transcript in cases:
            with self.subTest(transcript=transcript):
                agent = FakeAgentClient()
                tts = FakeTtsClient()
                pipeline = VoicePipeline(asr_client=FakeAsrClient(transcript=transcript), agent_client=agent, tts_client=tts)

                with self.assertRaises(PipelineError) as ctx:
                    await pipeline.transcribe_audio(audio_input())

                self.assertEqual(ctx.exception.code, "audio_noise_transcript")
                self.assertEqual(agent.stream_requests, [])
                self.assertEqual(tts.requests, [])

    async def test_control_words_are_not_filtered_as_noise_transcript(self) -> None:
        cases = ("stop", "cancel", "bye", "goodbye", "再见", "拜拜", "停下")
        for transcript in cases:
            with self.subTest(transcript=transcript):
                pipeline = VoicePipeline(asr_client=FakeAsrClient(transcript=transcript), agent_client=FakeAgentClient(), tts_client=FakeTtsClient())

                self.assertEqual(await pipeline.transcribe_audio(audio_input()), transcript)

    async def test_agent_empty_reply_raises_pipeline_error(self) -> None:
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[done_event(full_text="")]),
            tts_client=FakeTtsClient(),
        )

        with self.assertRaises(PipelineError) as ctx:
            await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual(ctx.exception.code, "agent_empty_reply")

    async def test_provider_errors_are_mapped(self) -> None:
        cases = [
            (
                VoicePipeline(
                    asr_client=FakeAsrClient(error=AsrProviderError("asr_provider_error", "asr boom")),
                    agent_client=FakeAgentClient(),
                    tts_client=FakeTtsClient(),
                ),
                "transcribe",
                "asr_failed",
            ),
            (
                VoicePipeline(
                    asr_client=FakeAsrClient(),
                    agent_client=FakeAgentClient(error=AgentProviderError("agent_provider_bad_response", "agent boom")),
                    tts_client=FakeTtsClient(),
                ),
                "stream",
                "agent_failed",
            ),
            (
                VoicePipeline(
                    asr_client=FakeAsrClient(),
                    agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()]),
                    tts_client=FakeTtsClient(error=TtsProviderError("tts_provider_error", "tts boom")),
                ),
                "stream",
                "tts_failed",
            ),
            (
                VoicePipeline(
                    asr_client=FakeAsrClient(),
                    agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()]),
                    tts_client=FakeTtsClient(audio_ref=TtsAudioRef(bytes_data=b"bad", format="mp3")),
                ),
                "stream",
                "audio_normalize_failed",
            ),
        ]

        for pipeline, action, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(PipelineError) as ctx:
                    if action == "transcribe":
                        await pipeline.transcribe_audio(audio_input())
                    else:
                        await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

                self.assertEqual(ctx.exception.code, expected_code)

    async def test_provider_busy_codes_are_preserved(self) -> None:
        asr_pipeline = VoicePipeline(
            asr_client=FakeAsrClient(error=AsrProviderError(ASR_PROVIDER_BUSY, "asr queue full")),
            agent_client=FakeAgentClient(),
            tts_client=FakeTtsClient(),
        )
        with self.assertRaises(PipelineError) as asr_ctx:
            await asr_pipeline.transcribe_audio(audio_input())
        self.assertEqual(asr_ctx.exception.code, ASR_PROVIDER_BUSY)

        tts_pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()]),
            tts_client=FakeTtsClient(error=TtsProviderError(TTS_PROVIDER_BUSY, "tts queue full")),
        )
        with self.assertRaises(PipelineError) as tts_ctx:
            await run_text_turn(tts_pipeline, **stream_kwargs(user_text="hello", kind="reply"))
        self.assertEqual(tts_ctx.exception.code, TTS_PROVIDER_BUSY)

    async def test_short_punctuated_sentences_are_coalesced_until_min_chars(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(
                stream_events=[
                    AgentStreamEvent(event_type="delta", delta="好。"),
                    AgentStreamEvent(event_type="delta", delta="现在马上处理。"),
                    done_event(),
                ]
            ),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["好。现在马上处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["好。现在马上处理。"])

    async def test_chinese_semicolon_flushes_on_punctuation(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="先这样；再继续处理。"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["先这样；再继续处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["先这样；再继续处理。"])

    async def test_punctuation_flushes_once_min_chars_is_reached(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(
                stream_events=[
                    AgentStreamEvent(event_type="delta", delta="第一句。"),
                    AgentStreamEvent(event_type="delta", delta="第二句到了。"),
                    AgentStreamEvent(event_type="delta", delta="第三句尾巴。"),
                    done_event(),
                ]
            ),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["第一句。第二句到了。", "第三句尾巴。"])
        self.assertEqual([chunk.text for chunk in chunks], ["第一句。第二句到了。", "第三句尾巴。"])

    async def test_comma_triggers_sentence_split_once_min_chars_is_reached(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(
                stream_events=[AgentStreamEvent(event_type="delta", delta="这是第一段内容已经够长，后面继续处理。"), done_event()]
            ),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["这是第一段内容已经够长，", "后面继续处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["这是第一段内容已经够长，", "后面继续处理。"])

    async def test_ascii_comma_triggers_sentence_split_once_min_chars_is_reached(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(
                stream_events=[AgentStreamEvent(event_type="delta", delta="这是第一段内容已经够长,后面继续处理。"), done_event()]
            ),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["这是第一段内容已经够长,", "后面继续处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["这是第一段内容已经够长,", "后面继续处理。"])

    async def test_colon_does_not_trigger_sentence_split(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是第一段内容已经够长：后面继续处理。"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["这是第一段内容已经够长：后面继续处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["这是第一段内容已经够长：后面继续处理。"])

    async def test_ascii_semicolon_does_not_trigger_sentence_split(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="好的;马上处理。"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["好的;马上处理。"])
        self.assertEqual([chunk.text for chunk in chunks], ["好的;马上处理。"])

    async def test_unsupported_display_chars_are_dropped_before_tts(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="好的🙂，查☂雨。"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["好的，查雨。"])
        self.assertEqual([chunk.text for chunk in chunks], ["好的，查雨。"])

    async def test_extra_daily_chat_chars_are_preserved_before_tts(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="深圳有点霾，音量小点嘛。"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["深圳有点霾，音量小点嘛。"])
        self.assertEqual([chunk.text for chunk in chunks], ["深圳有点霾，音量小点嘛。"])

    async def test_ascii_display_chars_are_preserved_before_tts(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="CPU 80%，OK。☂"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["CPU 80%，OK。"])
        self.assertEqual([chunk.text for chunk in chunks], ["CPU 80%，OK。"])

    async def test_punctuation_only_tail_is_not_sent_to_tts(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="好的。)"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["好的。"])
        self.assertEqual([chunk.text for chunk in chunks], ["好的。"])

    async def test_default_max_sentence_chars_forces_split_without_punctuation(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是没有标点的长文本需要强制切分看看效果如何继续验证"), done_event()]),
            tts_client=tts,
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        request_texts = [request.text for request in tts.requests]
        self.assertGreater(len(request_texts), 1)
        self.assertTrue(all(len(request.text) <= 25 for request in tts.requests))
        self.assertEqual([chunk.text for chunk in chunks], request_texts)

    async def test_max_sentence_chars_forces_tts_without_punctuation(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是没有标点的文本"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=4),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["这是没有", "标点的文", "本"])
        self.assertEqual([chunk.text for chunk in chunks], ["这是没有", "标点的文", "本"])

    async def test_long_joke_reply_is_capped_before_tts(self) -> None:
        text = (
            "有个程序员去面试，面试官说“你期望的薪资是多少”，"
            "程序员说“我想要一个月入百万”，面试官说“你这是要让我破产啊”，"
            "程序员说“那我改成一个月入一个亿”，面试官说“更离谱了”，"
            "程序员说“那就按天算吧，一天一百块”。"
        )
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta=text), done_event()]),
            tts_client=tts,
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="讲个笑话", kind="reply"))

        request_texts = [request.text for request in tts.requests]
        self.assertGreater(len(request_texts), 1)
        self.assertTrue(all(len(request_text) <= 25 for request_text in request_texts))
        self.assertEqual([chunk.text for chunk in chunks], request_texts)
        self.assertNotEqual(request_texts, [text])

    async def test_done_flushes_remaining_text(self) -> None:
        tts = FakeTtsClient()
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="没有标点也会兜底"), done_event()]),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual([request.text for request in tts.requests], ["没有标点也会兜底"])
        self.assertEqual([chunk.text for chunk in chunks], ["没有标点也会兜底"])

    async def test_tts_busy_stops_turn_without_yielding_chunk(self) -> None:
        tts = FakeTtsClient(errors=[TtsProviderError(TTS_PROVIDER_BUSY, "tts queue full")])
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(
                stream_events=[
                    AgentStreamEvent(event_type="delta", delta="第一句完整语音回复呀。"),
                    AgentStreamEvent(event_type="delta", delta="第二句完整语音回复呀。"),
                    done_event(),
                ]
            ),
            tts_client=tts,
            config=VoicePipelineConfig(max_sentence_chars=80),
        )

        with self.assertRaises(PipelineError) as ctx:
            await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply"))

        self.assertEqual(ctx.exception.code, TTS_PROVIDER_BUSY)
        self.assertEqual([request.text for request in tts.requests], ["第一句完整语音回复呀。"])

    async def test_wake_turn_outputs_wake_greeting_audio(self) -> None:
        agent = FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="你好设备。"), done_event()])
        tts = FakeTtsClient()
        pipeline = VoicePipeline(asr_client=FakeAsrClient(), agent_client=agent, tts_client=tts)

        chunks = await run_wake_turn(
            pipeline,
            device_id="dev",
            session_id="sess",
            agent_session_key="secret-key",
            trace_id="trace",
        )

        self.assertEqual(agent.run_requests, [])
        self.assertEqual(agent.stream_requests[0].metadata.agent_session_key, "secret-key")
        self.assertEqual(tts.requests[0].text, "你好设备。")
        self.assertEqual([chunk.kind for chunk in chunks], ["wake_greeting"])

    async def test_cancel_requested_stops_stream(self) -> None:
        agent = FakeAgentClient(
            stream_events=[
                AgentStreamEvent(event_type="delta", delta="第一句完整语音回复呀。"),
                AgentStreamEvent(event_type="delta", delta="第二句完整语音回复呀。"),
                done_event(),
            ]
        )
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=agent,
            tts_client=FakeTtsClient(),
            config=VoicePipelineConfig(max_sentence_chars=80),
        )
        chunks: list[PipelineAudioChunk] = []

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            chunks.append(chunk)
            pipeline.set_cancel_requested(True)

        with self.assertRaises(PipelineError) as ctx:
            await pipeline.run_text_turn(**stream_kwargs(user_text="hello", kind="reply"), send_chunk=send_chunk)

        self.assertEqual(chunks[0].text, "第一句完整语音回复呀。")
        self.assertEqual(ctx.exception.code, "turn_cancelled")

    async def test_chunks_do_not_expose_agent_session_key(self) -> None:
        pipeline = VoicePipeline(
            asr_client=FakeAsrClient(),
            agent_client=FakeAgentClient(stream_events=[AgentStreamEvent(event_type="delta", delta="这是回复内容完成。"), done_event()]),
            tts_client=FakeTtsClient(),
        )

        chunks = await run_text_turn(pipeline, **stream_kwargs(user_text="hello", kind="reply", agent_session_key="secret-key"))

        self.assertNotIn("secret-key", repr(chunks))


class FakeAsrClient:
    def __init__(self, *, transcript: str = "hello", error: Exception | None = None) -> None:
        self.transcript = transcript
        self.error = error
        self.requests: list[AsrRequest] = []

    async def transcribe(self, request: AsrRequest) -> AsrResult:
        self.requests.append(request)
        if self.error:
            raise self.error
        return AsrResult(
            transcript=self.transcript,
            segments=[],
            confidence=0.9,
            timing=AsrTiming(started_at_ms=1, ended_at_ms=2, latency_ms=1),
            provider_info=AsrProviderInfo(provider="fake"),
        )


class FakeAgentClient:
    def __init__(
        self,
        *,
        stream_events: list[AgentStreamEvent] | AsyncIterator[AgentStreamEvent] | None = None,
        run_reply: str = "hello",
        error: Exception | None = None,
    ) -> None:
        self.stream_events = stream_events or [AgentStreamEvent(event_type="delta", delta="这是默认回复内容。"), done_event()]
        self.run_reply = run_reply
        self.error = error
        self.stream_requests: list[AgentRequest] = []
        self.run_requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.run_requests.append(request)
        if self.error:
            raise self.error
        return AgentResult(
            reply_text=self.run_reply,
            status="completed",
            artifacts=[],
            timing=AgentTiming(started_at_ms=1, ended_at_ms=2, latency_ms=1),
            provider_info=AgentProviderInfo(provider="fake"),
        )

    async def stream(self, request: AgentRequest) -> AsyncIterator[AgentStreamEvent]:
        self.stream_requests.append(request)
        if self.error:
            raise self.error
        if hasattr(self.stream_events, "__aiter__"):
            async for event in self.stream_events:  # type: ignore[union-attr]
                yield event
            return
        for event in self.stream_events:  # type: ignore[union-attr]
            yield event


class FakeTtsClient:
    def __init__(
        self,
        *,
        audio_ref: TtsAudioRef | None = None,
        audio_refs: list[TtsAudioRef] | None = None,
        error: Exception | None = None,
        errors: list[Exception] | None = None,
        order: list[str] | None = None,
        delay_s: float = 0,
        append_done: bool = False,
    ) -> None:
        self.audio_ref = audio_ref or TtsAudioRef(bytes_data=make_wav_bytes(), format="wav")
        self.audio_refs = audio_refs
        self.error = error
        self.errors = errors or []
        self.order = order
        self.delay_s = delay_s
        self.append_done = append_done
        self.requests: list[TtsRequest] = []
        self.stream_requests: list[TtsRequest] = []

    async def synthesize(self, request: TtsRequest) -> TtsResult:
        self.requests.append(request)
        if self.order is not None:
            self.order.append(f"tts:{request.text}")
        if self.delay_s > 0:
            import asyncio

            await asyncio.sleep(self.delay_s)
        if self.order is not None and self.append_done:
            self.order.append(f"tts_done:{request.text}")
        if self.errors:
            raise self.errors.pop(0)
        if self.error:
            raise self.error
        return TtsResult(
            audio=self.audio_ref,
            timing=TtsTiming(started_at_ms=1, ended_at_ms=2, latency_ms=1),
            provider_info=TtsProviderInfo(provider="fake"),
        )

    async def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        self.stream_requests.append(request)
        await self.synthesize(request)
        for audio_ref in self.audio_refs or [self.audio_ref]:
            yield audio_ref


async def run_text_turn(pipeline: VoicePipeline, **kwargs: object) -> list[PipelineAudioChunk]:
    chunks: list[PipelineAudioChunk] = []

    async def send_chunk(chunk: PipelineAudioChunk) -> None:
        chunks.append(chunk)

    await pipeline.run_text_turn(**kwargs, send_chunk=send_chunk)
    return chunks


async def run_wake_turn(pipeline: VoicePipeline, **kwargs: object) -> list[PipelineAudioChunk]:
    chunks: list[PipelineAudioChunk] = []

    async def send_chunk(chunk: PipelineAudioChunk) -> None:
        chunks.append(chunk)

    await pipeline.run_wake_turn(**kwargs, send_chunk=send_chunk)
    return chunks


def stream_kwargs(
    *,
    user_text: str,
    kind: str,
    agent_session_key: str = "secret-key",
) -> dict[str, object]:
    return {
        "device_id": "dev",
        "session_id": "sess",
        "agent_session_key": agent_session_key,
        "turn_id": "turn",
        "trace_id": "trace",
        "user_text": user_text,
        "kind": kind,
    }


def audio_input() -> AudioTurnInput:
    return AudioTurnInput(
        audio=b"\x00\x00",
        upload=AudioUploadInfo(
            audio_format="pcm_s16le",
            sample_rate=16000,
            channels=1,
            bits_per_sample=16,
            actual_bytes=2,
            duration_ms=1,
        ),
        trace_id="trace",
    )


def done_event(*, full_text: str = "done") -> AgentStreamEvent:
    return AgentStreamEvent(event_type="done", full_text=full_text)


async def stream_with_done_probe(order: list[str]) -> AsyncIterator[AgentStreamEvent]:
    yield AgentStreamEvent(event_type="delta", delta="这是一句完整语音回复。")
    order.append("agent:done")
    yield done_event(full_text="这是一句完整语音回复。")


def make_wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 160)
    return buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
