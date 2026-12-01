"""Offline tests for documentary topic selection and visual-fidelity fallback."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import documentary_engine as engine
from cairo_slot_gate import evaluate_slot, is_missed_active_schedule


class DocumentaryQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_state = engine.STATE
        engine.STATE = Path(self.temp_dir.name) / "documentary_queue.json"
        self.topics = [{"id": name, "title": name, "scenes": []} for name in ("rare", "common", "other")]

    def tearDown(self):
        engine.STATE = self.old_state
        self.temp_dir.cleanup()

    def write_state(self, **values):
        state = {"completed": [], "deferred": []}
        state.update(values)
        engine.STATE.write_text(json.dumps(state), encoding="utf-8")

    def test_deferred_topic_does_not_block_other_topics(self):
        self.write_state(deferred=["rare"])
        self.assertEqual(engine.choose_topic(self.topics)["id"], "common")

    def test_deferred_topics_are_retried_after_other_topics_get_a_turn(self):
        self.write_state(deferred=["rare", "common", "other"])
        selected = engine.choose_topic(self.topics)
        self.assertEqual(selected["id"], "rare")
        self.assertEqual(json.loads(engine.STATE.read_text(encoding="utf-8"))["deferred"], [])

    def test_successful_topic_is_completed_and_removed_from_deferred(self):
        self.write_state(deferred=["rare"])
        engine.mark_topic_completed(self.topics[0], "video123")
        state = json.loads(engine.STATE.read_text(encoding="utf-8"))
        self.assertIn("rare", state["completed"])
        self.assertNotIn("rare", state["deferred"])
        self.assertEqual(state["last_video_id"], "video123")


    def test_find_video_rejects_non_documentary_subject_matches(self):
        hits = [
            {
                "id": 1,
                "tags": "octopus, santa, cartoon, 3d, sea, ocean, water",
                "videos": {"large": {"url": "https://assets.invalid/santa.mp4", "width": 1920, "height": 1080}},
            },
            {
                "id": 2,
                "tags": "octopus, fair, folk festival, carousel, ride, fairground",
                "videos": {"large": {"url": "https://assets.invalid/fairground.mp4", "width": 1920, "height": 1080}},
            },
            {
                "id": 3,
                "tags": "octopus, underwater, reef, coral, marine life, swimming",
                "videos": {"large": {"url": "https://assets.invalid/relevant.mp4", "width": 1920, "height": 1080}},
            },
        ]

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"hits": hits}

        with patch.object(engine.requests, "get", return_value=FakeResponse()):
            url, asset_id = engine.find_video(
                "octopus underwater reef moving",
                "test-key",
                ["octopus"],
            )

        self.assertEqual(asset_id, 3)
        self.assertIn("relevant.mp4", url)


    def test_find_video_rejects_chroma_key_assets(self):
        hits = [
            {
                "id": 4,
                "tags": "octopus, underwater, reef, green screen, chroma key",
                "videos": {"large": {"url": "https://assets.invalid/green.mp4", "width": 1920, "height": 1080}},
            }
        ]

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"hits": hits}

        with patch.object(engine.requests, "get", return_value=FakeResponse()):
            with self.assertRaises(engine.NoSuitableFootageError):
                engine.find_video("octopus underwater reef", "test-key", ["octopus"])


class DocumentaryTtsTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_voice_retries_transient_no_audio(self):
        calls = []

        class FakeCommunicate:
            def __init__(self, text, voice, **kwargs):
                self.voice = voice

            async def save(self, path):
                calls.append(self.voice)
                if len(calls) == 1:
                    raise RuntimeError("NoAudioReceived")
                Path(path).write_bytes(b"ID3" + b"x" * 512)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "voice.mp3"
            with patch.object(engine, "ACTIVE_VOICE", engine.VOICE), patch.object(
                engine.edge_tts, "Communicate",
                side_effect=lambda *args, **kwargs: FakeCommunicate(*args, **kwargs)
            ), patch.object(engine.asyncio, "sleep", new_callable=AsyncMock):
                selected_voice = await engine.tts("اختبار صوت عربي", target)

            self.assertEqual(selected_voice, engine.VOICE)
            self.assertEqual(calls, [engine.VOICE, engine.VOICE])
            self.assertGreater(target.stat().st_size, 256)

    async def test_fallback_voice_is_used_after_primary_voice_retries(self):
        fallback = "ar-EG-SalmaNeural"
        calls = []

        class FakeCommunicate:
            def __init__(self, text, voice, **kwargs):
                self.voice = voice

            async def save(self, path):
                calls.append(self.voice)
                if self.voice == engine.VOICE:
                    raise RuntimeError("NoAudioReceived")
                Path(path).write_bytes(b"ID3" + b"x" * 512)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "voice.mp3"
            second_target = Path(directory) / "voice_second_scene.mp3"
            with patch.object(engine, "ACTIVE_VOICE", engine.VOICE), patch.dict(
                os.environ, {"DOCUMENTARY_FALLBACK_VOICE": fallback}
            ), patch.object(
                engine.edge_tts, "Communicate",
                side_effect=lambda *args, **kwargs: FakeCommunicate(*args, **kwargs)
            ), patch.object(engine.asyncio, "sleep", new_callable=AsyncMock):
                selected_voice = await engine.tts("اختبار صوت عربي", target)
                second_scene_voice = await engine.tts("مشهد تاني", second_target)
                self.assertEqual(engine.ACTIVE_VOICE, fallback)

            self.assertEqual(selected_voice, fallback)
            self.assertEqual(second_scene_voice, fallback)
            self.assertEqual(calls, [engine.VOICE, engine.VOICE, fallback, fallback])
            self.assertGreater(target.stat().st_size, 256)
            self.assertGreater(second_target.stat().st_size, 256)


class CairoSlotGateTests(unittest.TestCase):
    @staticmethod
    def cairo_time(hour, minute, offset=2, day=21):
        return datetime(2026, 11, day, hour, minute, tzinfo=timezone(timedelta(hours=offset)))

    def test_winter_crons_map_to_each_cairo_slot_when_on_time(self):
        expected = [
            ("5 8 * * *", "10:05", 10, 5),
            ("5 14 * * *", "16:05", 16, 5),
            ("5 20 * * *", "22:05", 22, 5),
        ]
        for cron, slot, hour, minute in expected:
            with self.subTest(cron=cron):
                self.assertEqual(
                    evaluate_slot("schedule", cron, self.cairo_time(hour, minute)),
                    (True, slot),
                )

    def test_summer_crons_map_to_each_cairo_slot_when_on_time(self):
        expected = [
            ("5 7 * * *", "10:05", 10, 5),
            ("5 13 * * *", "16:05", 16, 5),
            ("5 19 * * *", "22:05", 22, 5),
        ]
        for cron, slot, hour, minute in expected:
            with self.subTest(cron=cron):
                self.assertEqual(
                    evaluate_slot("schedule", cron, self.cairo_time(hour, minute, offset=3)),
                    (True, slot),
                )

    def test_run_within_thirty_minute_late_window_is_allowed(self):
        self.assertEqual(
            evaluate_slot("schedule", "5 14 * * *", self.cairo_time(16, 25)),
            (True, "16:05"),
        )

    def test_hours_late_run_is_skipped_instead_of_publishing_stale_slot(self):
        allowed, reason = evaluate_slot(
            "schedule", "5 14 * * *", self.cairo_time(22, 28)
        )
        self.assertFalse(allowed)
        self.assertIn("expired:16:05", reason)

    def test_missed_active_schedule_is_reported_as_workflow_failure(self):
        self.assertTrue(is_missed_active_schedule("schedule", "expired:16:05:late-by=456.4m"))
        self.assertTrue(is_missed_active_schedule("schedule", "too-early:10:05:early-by=6.0m"))
        self.assertFalse(is_missed_active_schedule("schedule", "inactive-season-or-unknown-cron"))
        self.assertFalse(is_missed_active_schedule("workflow_dispatch", "expired:16:05:late-by=456.4m"))

    def test_previous_day_late_run_is_skipped(self):
        allowed, reason = evaluate_slot(
            "schedule", "5 20 * * *", self.cairo_time(3, 8, day=22)
        )
        self.assertFalse(allowed)
        self.assertIn("expired:22:05", reason)

    def test_run_within_five_minute_early_tolerance_is_allowed(self):
        self.assertEqual(
            evaluate_slot("schedule", "5 8 * * *", self.cairo_time(10, 0)),
            (True, "10:05"),
        )

    def test_previous_day_event_before_todays_slot_is_expired_not_too_early(self):
        allowed, reason = evaluate_slot(
            "schedule", "5 20 * * *", self.cairo_time(11, 16, day=22)
        )
        self.assertFalse(allowed)
        self.assertIn("expired:22:05", reason)
        self.assertNotIn("too-early", reason)

    def test_inactive_season_crons_are_skipped(self):
        self.assertEqual(
            evaluate_slot("schedule", "5 7 * * *", self.cairo_time(10, 5)),
            (False, "inactive-season-or-unknown-cron"),
        )
        self.assertEqual(
            evaluate_slot("schedule", "5 8 * * *", self.cairo_time(10, 5, offset=3)),
            (False, "inactive-season-or-unknown-cron"),
        )

    def test_unknown_cron_is_skipped(self):
        self.assertEqual(
            evaluate_slot("schedule", "0 0 * * *", self.cairo_time(10, 5)),
            (False, "inactive-season-or-unknown-cron"),
        )

    def test_manual_dispatch_is_not_blocked_by_schedule_gate(self):
        self.assertEqual(
            evaluate_slot("workflow_dispatch", "", self.cairo_time(22, 28)),
            (True, "manual"),
        )

    def test_naive_datetime_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            evaluate_slot("schedule", "5 8 * * *", datetime(2026, 11, 21, 10, 5))


class YouTubeOAuthPreflightTests(unittest.TestCase):
    def test_refresh_token_is_validated_before_rendering_path_can_continue(self):
        credentials = Mock()
        with patch.object(engine, "Credentials", return_value=credentials), patch.object(
            engine, "Request", return_value="request"
        ), patch.dict(
            os.environ,
            {
                "YT_REFRESH_TOKEN": "test-refresh-token",
                "YT_CLIENT_ID": "test-client-id",
                "YT_CLIENT_SECRET": "test-client-secret",
            },
        ):
            self.assertIs(engine.youtube_credentials(), credentials)
        credentials.refresh.assert_called_once_with("request")

    def test_invalid_grant_fails_closed_during_preflight(self):
        credentials = Mock()
        credentials.refresh.side_effect = RuntimeError("invalid_grant")
        with patch.object(engine, "Credentials", return_value=credentials), patch.object(
            engine, "Request", return_value="request"
        ), patch.dict(
            os.environ,
            {
                "YT_REFRESH_TOKEN": "test-refresh-token",
                "YT_CLIENT_ID": "test-client-id",
                "YT_CLIENT_SECRET": "test-client-secret",
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid_grant"):
                engine.youtube_credentials()


    def test_main_stops_before_output_setup_when_oauth_preflight_fails(self):
        with patch.dict(
            os.environ,
            {
                "PIXABAY_API_KEY": "test-pixabay-key",
                "YT_REFRESH_TOKEN": "test-refresh-token",
                "YT_CLIENT_ID": "test-client-id",
                "YT_CLIENT_SECRET": "test-client-secret",
            },
        ), patch.object(
            engine, "youtube_credentials", side_effect=RuntimeError("invalid_grant")
        ) as oauth, patch.object(type(engine.DATA), "mkdir") as mkdir:
            with self.assertRaisesRegex(RuntimeError, "invalid_grant"):
                engine.main()

        oauth.assert_called_once_with()
        mkdir.assert_not_called()


class WorkflowPreflightTests(unittest.TestCase):
    def test_cairo_gate_job_checks_out_repository_before_running_gate(self):
        workflow_path = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "offline-documentary.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        gate_job = workflow.split("  check-cairo-slot:\n", 1)[1].split(
            "\n  documentary:\n", 1
        )[0]

        checkout_position = gate_job.index("uses: actions/checkout@v4")
        gate_position = gate_job.index("python cairo_slot_gate.py")
        self.assertLess(checkout_position, gate_position)
        self.assertIn("persist-credentials: false", gate_job)


    def test_only_documentary_workflow_has_schedule_trigger(self):
        workflow_dir = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        scheduled = []
        for workflow_path in sorted(workflow_dir.glob("*.yml")):
            workflow = workflow_path.read_text(encoding="utf-8")
            if re.search(r"(?m)^  schedule:\s*$", workflow):
                scheduled.append(workflow_path.name)
        self.assertEqual(scheduled, ["offline-documentary.yml"])

    def test_ai_workflow_stays_manual_and_quality_threshold_is_at_least_80(self):
        workflow_path = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "shorts.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotRegex(workflow, r"(?m)^  schedule:\s*$")
        for variable in ("SCRIPT_MIN_SCORE", "SCRIPT_TARGET_SCORE"):
            match = re.search(rf"(?m)^\s+{variable}:\s*[\"']?(\d+)", workflow)
            self.assertIsNotNone(match, f"{variable} is missing")
            self.assertGreaterEqual(int(match.group(1)), 80)


if __name__ == "__main__":
    unittest.main()
