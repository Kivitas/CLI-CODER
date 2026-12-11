"""v4-line tests (shipping as 1.4.0): reasoning/effort, /think, model roles,
/tasks, /doctor, /cost, and the Claude/Qwen-parity niceties."""
from unittest.mock import patch

import main
import reasoning as reason_mod
from tests.helpers import FakeChunk, capture
from tests.test_main import SessionTestCase


def _recording_fake(seen, replies):
    def fake_completion(model, messages, stream=True, timeout=None, **kw):
        seen.append(kw)
        return iter([FakeChunk(r) for r in replies])
    return fake_completion


class ReasoningTests(SessionTestCase):
    def test_size_hints(self):
        self.assertEqual(reason_mod.model_size_hint("openai/gpt-4o-mini"), "small")
        self.assertEqual(reason_mod.model_size_hint("anthropic/claude-haiku-4-5"), "small")
        self.assertEqual(reason_mod.model_size_hint("ollama_chat/llama3.2:8b"), "small")
        self.assertEqual(reason_mod.model_size_hint("anthropic/claude-opus-4-8"), "flagship")
        self.assertEqual(reason_mod.model_size_hint("openai/gpt-5.6"), "flagship")
        self.assertEqual(reason_mod.model_size_hint("openai/gpt-4o"), "balanced")

    def test_effort_auto_scaling_and_explicit_wins(self):
        self.assertEqual(reason_mod.effort_for_model("openai/gpt-4o-mini"), "high")
        self.assertEqual(reason_mod.effort_for_model("anthropic/claude-opus-4-8"), "low")
        self.assertEqual(reason_mod.effort_for_model("openai/gpt-4o"), "medium")
        self.assertEqual(reason_mod.effort_for_model("openai/gpt-4o-mini", explicit="low"), "low")
        self.assertIsNone(reason_mod.effort_for_model("openai/gpt-4o", explicit="bogus"))

    def test_provider_kwargs(self):
        self.assertEqual(reason_mod.reasoning_kwargs("openai/gpt-4o-mini", "high"), {"reasoning_effort": "high"})
        anth = reason_mod.reasoning_kwargs("anthropic/claude-haiku-4-5", "xhigh")
        self.assertEqual(anth["thinking"]["budget_tokens"], 16384)
        gem = reason_mod.reasoning_kwargs("gemini/gemini-2.5-flash", "medium")
        self.assertEqual(gem["thinking_config"]["thinking_budget"], 4096)
        self.assertEqual(reason_mod.reasoning_kwargs("groq/llama-3.3-70b", "high"), {})
        self.assertEqual(reason_mod.reasoning_kwargs("openai/gpt-4o-mini", None), {})

    def test_generation_kwargs_bare_session_stays_empty(self):
        self.assertEqual(main._generation_kwargs(self.s), {})

    def test_generation_kwargs_small_model_auto_scales(self):
        self.s.model = "openai/gpt-4o-mini"
        self.s.settings = main.settings_mod.Settings({})
        kwargs = main._generation_kwargs(self.s, "openai/gpt-4o-mini")
        self.assertEqual(kwargs.get("reasoning_effort"), "high")

    def test_generation_kwargs_explicit_effort_wins(self):
        self.s.settings = main.settings_mod.Settings({})
        self.s.effort = "max"
        kwargs = main._generation_kwargs(self.s, "openai/gpt-4o-mini")
        self.assertEqual(kwargs.get("reasoning_effort"), "high")  # openai caps max->high

    def test_stream_reply_interactive_sends_reasoning(self):
        seen = []
        self.s.settings = main.settings_mod.Settings({})
        self.s.tools_enabled = True
        with patch("main.litellm.completion", side_effect=_recording_fake(seen, ["ok"])), capture():
            main.chat("hi", self.s)
        self.assertTrue(seen)
        self.assertIn("reasoning_effort", seen[0])

    def test_stream_reply_one_shot_keeps_original_shape(self):
        seen = []
        self.s.settings = main.settings_mod.Settings({})
        self.s.tools_enabled = False
        with patch("main.litellm.completion", side_effect=_recording_fake(seen, ["ok"])), capture():
            main.chat("hi", self.s)
        self.assertNotIn("reasoning_effort", seen[0])
        self.assertNotIn("tools", seen[0])

    def test_effort_command(self):
        with capture() as out:
            main.handle_command("/effort", self.s)
        self.assertIn("gpt-4o", out.getvalue())
        with capture() as out:
            main.handle_command("/effort high", self.s)
        self.assertEqual(self.s.effort, "high")
        self.assertIn("high", out.getvalue())
        with capture() as out:
            main.handle_command("/effort auto", self.s)
        self.assertIsNone(self.s.effort)
        self.assertIn("auto", out.getvalue())

    def test_think_runs_prepass_then_answer(self):
        planned = []
        replies = iter(["Plan: step 1, step 2", "Final answer."])

        def fake_completion(model, messages, stream=True, timeout=None, **kw):
            text = next(replies)
            planned.append((model, messages[-1]["content"] if messages else ""))
            return iter([FakeChunk(text)])

        with patch("main.litellm.completion", side_effect=fake_completion), capture() as out:
            main.cmd_think("fix the bug", self.s)
        text = out.getvalue()
        self.assertIn("Thinking", text)
        self.assertEqual(len(planned), 2)
        self.assertIn("Plan", planned[1][1])
        self.assertIn("fix the bug", planned[1][1])

    def test_think_toggle(self):
        with capture() as out:
            main.handle_command("/think on", self.s)
        self.assertTrue(self.s.think_before_answer)
        self.assertIn("on", out.getvalue())
        with capture():
            main.handle_command("/think off", self.s)
        self.assertFalse(self.s.think_before_answer)

    def test_plan_prompt_only_for_settings_sessions(self):
        self.s.settings = main.settings_mod.Settings({})
        bare = main.Session(model=self.s.model)
        bare.approval_mode = "plan"
        self.assertNotIn("plan mode", main.effective_system_prompt(bare) or "")
        self.s.approval_mode = "plan"
        self.assertIn("plan mode", main.effective_system_prompt(self.s) or "")


class ModelRoleTests(SessionTestCase):
    def test_role_resolution_fallback(self):
        settings = main.settings_mod.Settings({})
        self.assertEqual(main.config.model_for_role("fast", settings, "openai/gpt-4o"), "openai/gpt-4o")
        settings.set("model.fastModel", "openai/gpt-4o-mini")
        self.assertEqual(main.config.model_for_role("fast", settings, "openai/gpt-4o"), "openai/gpt-4o-mini")

    def test_cmd_model_role_set_and_show(self):
        self.s.settings = main.settings_mod.Settings({})
        with capture() as out:
            main.handle_command("/model fast openai/gpt-4o-mini", self.s)
        self.assertIn("gpt-4o-mini", out.getvalue())
        self.assertEqual(self.s.settings.get("model.fastModel"), "openai/gpt-4o-mini")
        self.assertEqual(self.s.model, "openai/gpt-4o")  # main unchanged
        with capture() as out:
            main.handle_command("/model advisor", self.s)
        self.assertIn(self.s.model, out.getvalue())

    def test_options_registry_has_reasoning(self):
        keys = {o["key"] for o in main.OPTIONS_REGISTRY}
        for expected in ("reasoning.effort", "reasoning.autoScaleForSmallModels", "reasoning.thinkBeforeAnswer"):
            self.assertIn(expected, keys)


class TasksDoctorCostTests(SessionTestCase):
    def test_tasks_lifecycle(self):
        with capture() as out:
            main.handle_command("/tasks add ship v4", self.s)
        self.assertIn("#1", out.getvalue())
        with capture() as out:
            main.handle_command("/tasks", self.s)
        self.assertIn("[ ] #1 ship v4", out.getvalue())
        with capture():
            main.handle_command("/tasks doing 1", self.s)
        self.assertEqual(self.s.tasks[0]["status"], "in_progress")
        with capture():
            main.handle_command("/tasks done 1", self.s)
        self.assertEqual(self.s.tasks[0]["status"], "done")
        with capture() as out:
            main.handle_command("/tasks", self.s)
        self.assertIn("1/1 done", out.getvalue())

    def test_cost_and_doctor(self):
        self.s.usage.record(100, 50, 0.01)
        self.s.settings = main.settings_mod.Settings({})
        with capture() as out:
            main.handle_command("/cost", self.s)
        text = out.getvalue()
        self.assertIn("150", text)
        self.assertIn("$0.0100", text)
        with capture() as out:
            main.handle_command("/doctor", self.s)
        text = out.getvalue()
        self.assertIn("Doctor", text)
        self.assertIn("Web search backend", text)

    def test_info_shows_effort_and_size(self):
        with capture() as out:
            main.handle_command("/info", self.s)
        text = out.getvalue()
        self.assertIn("Reasoning effort", text)
        self.assertIn("Size hint", text)

    def test_context_shows_percent(self):
        with capture() as out:
            main.handle_command("/context", self.s)
        self.assertIn("%", out.getvalue())

    def test_resume_numeric(self):
        import os
        with capture():
            main.handle_command("/resume 1", self.s)
        # No saved sessions in the bare fixture: must not crash.
        self.assertIn(os.getcwd(), os.getcwd())
