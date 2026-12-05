import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("GROQ_API_KEY", "test-key")
os.environ.setdefault("USAGE_DB_PATH", "/tmp/zed-whisper-resilience-tests.sqlite3")

from telegram.error import BadRequest, TimedOut  # noqa: E402

import bot  # noqa: E402

NO_DELAY = (0.0, 0.0, 0.0)


def flaky(failures, error=TimedOut):
    calls = []

    async def operation():
        calls.append(1)
        if len(calls) <= failures:
            raise error("boom")
        return "ok"

    return operation, calls


class TelegramRetryTests(unittest.TestCase):
    def run_retry(self, operation):
        with patch.object(bot, "TELEGRAM_RETRY_DELAYS", NO_DELAY):
            return asyncio.run(bot.telegram_retry("test", operation))

    def test_succeeds_after_three_timeouts(self):
        operation, calls = flaky(3)
        self.assertEqual(self.run_retry(operation), "ok")
        self.assertEqual(len(calls), 4)

    def test_gives_up_after_three_retries(self):
        operation, calls = flaky(10)
        with self.assertRaises(TimedOut):
            self.run_retry(operation)
        self.assertEqual(len(calls), 4)

    def test_permanent_error_is_not_retried(self):
        operation, calls = flaky(10, BadRequest)
        with self.assertRaises(BadRequest):
            self.run_retry(operation)
        self.assertEqual(len(calls), 1)

    def test_failed_status_update_is_ignored(self):
        operation, _calls = flaky(1)
        self.assertIsNone(asyncio.run(bot.best_effort(operation())))


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "FFmpeg and FFprobe are required",
)
class FastSplitTests(unittest.TestCase):
    def split(self, name, codec_args, extra_input=()):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / name
            output = Path(directory) / "chunks"
            output.mkdir()
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-y", *extra_input,
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=9",
                 *codec_args, str(source)],
                check=True,
            )

            async def run():
                chunks = await bot.split_media(str(source), str(output), [3.0, 3.0, 3.0])
                durations = [await bot.probe_duration(chunk) for chunk in chunks]
                codecs = [await bot.probe_audio_codec(chunk) for chunk in chunks]
                return [Path(c).suffix for c in chunks], durations, codecs

            return asyncio.run(run())

    def check(self, result, suffix, codec):
        suffixes, durations, codecs = result
        self.assertEqual(suffixes, [suffix] * 3)
        self.assertEqual(codecs, [codec] * 3)
        for duration in durations:
            self.assertAlmostEqual(duration, 3.0, delta=0.3)

    def test_mp3_is_copied(self):
        self.check(self.split("a.mp3", ["-c:a", "libmp3lame"]), ".mp3", "mp3")

    def test_m4a_is_copied(self):
        self.check(self.split("a.m4a", ["-c:a", "aac"]), ".m4a", "aac")

    def test_ogg_opus_is_copied(self):
        self.check(self.split("a.ogg", ["-c:a", "libopus"]), ".ogg", "opus")

    def test_video_audio_is_copied_without_the_picture(self):
        video = ("-f", "lavfi", "-i", "testsrc=size=64x64:duration=9")
        self.check(
            self.split("a.mp4", ["-c:v", "mpeg4", "-c:a", "aac"], video), ".m4a", "aac"
        )

    def test_other_codecs_are_reencoded(self):
        self.check(self.split("a.wav", ["-c:a", "pcm_s16le"]), ".mp3", "mp3")


class ChunkFallbackTests(unittest.TestCase):
    def test_rejected_chunk_is_reencoded_and_removed(self):
        class Rejected(Exception):
            status_code = 400

        seen = []

        async def fake_transcribe(path, _seconds, _wait=None):
            seen.append(path)
            if len(seen) == 1:
                raise Rejected()
            return "recovered"

        async def fake_ffmpeg(args):
            Path(args[-1]).write_bytes(b"mp3")

        with tempfile.TemporaryDirectory() as directory:
            chunk = Path(directory) / "chunk_0000.m4a"
            chunk.write_bytes(b"aac")
            with (
                patch.object(bot, "transcribe_file", new=fake_transcribe),
                patch.object(bot, "run_ffmpeg", new=fake_ffmpeg),
            ):
                result = asyncio.run(bot.transcribe_chunk(str(chunk), 30))
            self.assertEqual(result, "recovered")
            self.assertFalse(Path(seen[1]).exists())


if __name__ == "__main__":
    unittest.main()
