"""Fixed-category recognition diagnostics never expose speech or biometric data."""

import importlib.util
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "voice_match/rootfs/opt/voice_match"))
HAS_DEPS = all(importlib.util.find_spec(name) for name in ("wyoming", "numpy", "aiohttp"))
PRIVATE = "private-transcript-marker"


@unittest.skipUnless(HAS_DEPS, "Requires Wyoming, numpy and aiohttp")
class RecognitionDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def test_safe_categories_remain_visible_with_production_privacy_filter(self):
        from launcher import PrivateLogs

        privacy = PrivateLogs()
        for name in ("proxy", "guided", "handler", "verify"):
            record = logging.LogRecord(name, logging.INFO, "", 0, "synthetic", (), None)
            self.assertEqual(privacy.filter(record), name in ("proxy", "guided"))

    def proxy(self, *, accepted=True, text=PRIVATE, error=None):
        from proxy import bounded_handler
        from wyoming.asr import Transcript
        from wyoming.audio import AudioStart, AudioStop

        class Base:
            def __init__(self):
                self.events = []
                self.forwarded = []
                self._audio_buffer = b""
                self.verifier = SimpleNamespace(verify=lambda *args: SimpleNamespace(
                    is_match=accepted, matched_speaker="private-voice-marker",
                    similarity=.87654321, all_scores={"private-voice-marker": .87654321},
                ))

            async def write_event(self, event):
                self.events.append(event)

            async def handle_event(self, event):
                if AudioStart.is_type(event.type):
                    self._audio_buffer = b""
                elif AudioStop.is_type(event.type):
                    result = self.verifier.verify(self._audio_buffer, 16000)
                    result_text = await self._forward_to_upstream(self._audio_buffer) if (
                        result.is_match and self._audio_buffer
                    ) else ""
                    await self.write_event(Transcript(text=result_text).event())
                return True

            async def _forward_to_upstream(self, audio):
                self.forwarded.append(audio)
                if error:
                    raise error
                return text

        return bounded_handler(Base)()

    async def stream(self, handler, *, audio=b"\x01\x00" * 100, rate=16000):
        from wyoming.audio import AudioStart, AudioChunk, AudioStop

        await handler.handle_event(AudioStart(rate=rate, width=2, channels=1).event())
        if audio:
            await handler.handle_event(AudioChunk(
                audio=audio, rate=rate, width=2, channels=1,
            ).event())
        await handler.handle_event(AudioStop().event())

    def private_safe(self, capture):
        output = "\n".join(capture.output)
        for marker in (PRIVATE, "private-voice-marker", "87654321", "private-error-marker"):
            self.assertNotIn(marker, output)
        return output

    async def test_proxy_classifies_without_changing_result_or_forwarding(self):
        cases = [
            ({}, {}, "transcribed", True, True),
            ({"accepted": False}, {}, "speaker_rejected", False, False),
            ({"text": ""}, {}, "asr_empty", False, True),
            ({"error": TimeoutError("private-error-marker")}, {}, "asr_timeout", False, True),
            ({}, {"rate": 8000}, "invalid_audio", False, False),
            ({}, {"audio": b""}, "empty_audio", False, False),
        ]
        for settings, stream, reason, text_present, forwarded in cases:
            with self.subTest(reason=reason):
                handler = self.proxy(**settings)
                with self.assertLogs("proxy", level="INFO") as capture:
                    await self.stream(handler, **stream)
                self.assertIn("reason=" + reason, self.private_safe(capture))
                self.assertEqual(bool(handler.events[-1].data["text"]), text_present)
                self.assertEqual(bool(handler.forwarded), forwarded)

    async def test_diagnostics_reset_between_requests(self):
        handler = self.proxy()
        with self.assertLogs("proxy", level="INFO"):
            await self.stream(handler, rate=8000)
        with self.assertLogs("proxy", level="INFO") as capture:
            await self.stream(handler)
        self.assertIn("reason=transcribed", self.private_safe(capture))
        self.assertNotIn("reason=invalid_audio", "\n".join(capture.output))

    async def test_gateway_categories_preserve_empty_results_and_privacy(self):
        from guided import Gateway
        from wyoming.info import Info

        for reason in (
            "worker_not_ready", "invalid_audio", "gateway_timeout", "worker_unavailable",
            "generation_changed", "worker_empty", "transcribed", "personalization_unavailable",
        ):
            with self.subTest(reason=reason):
                runtime = SimpleNamespace(
                    epoch=0, worker=SimpleNamespace(status="ready"),
                    store=SimpleNamespace(profiles={}),
                    connector=SimpleNamespace(wrap=lambda *args: ""),
                )
                handler = Gateway(
                    runtime, Info(), None, None,
                    personalized=reason == "personalization_unavailable",
                )
                handler.write_event = AsyncMock()
                handler.transcribe = AsyncMock(return_value=PRIVATE)
                kwargs = {}
                if reason == "worker_not_ready":
                    runtime.worker.status = "loading"
                elif reason == "invalid_audio":
                    kwargs["rate"] = 8000
                elif reason in ("gateway_timeout", "worker_unavailable"):
                    handler.transcribe.side_effect = (
                        TimeoutError("private-error-marker") if reason == "gateway_timeout"
                        else OSError("private-error-marker")
                    )
                elif reason == "generation_changed":
                    async def changed():
                        runtime.epoch += 1
                        return PRIVATE
                    handler.transcribe.side_effect = changed
                elif reason == "worker_empty":
                    handler.transcribe.return_value = ""
                with self.assertLogs("guided", level="INFO") as capture:
                    await self.stream(handler, **kwargs)
                self.assertIn("reason=" + reason, self.private_safe(capture))
                text = handler.write_event.call_args.args[0].data["text"]
                self.assertEqual(text, PRIVATE if reason == "transcribed" else "")
                if reason in ("worker_not_ready", "invalid_audio"):
                    handler.transcribe.assert_not_awaited()
