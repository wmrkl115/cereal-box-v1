"""Tests for the more-than-five-agents warning and proceed/abort guard."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import init  # noqa: E402
import pipeline  # noqa: E402


def job(index: int) -> dict[str, str]:
    return {"worker": f"worker-{index}", "command": f"do part {index}"}


def plan_json(count: int, reason: str | None = None) -> str:
    data: dict[str, object] = {
        "work_name": "guard-test",
        "summary": "test plan",
        "jobs": [job(index) for index in range(1, count + 1)],
    }
    if reason is not None:
        data["agent_count_reason"] = reason
    return json.dumps(data)


class FakeManager:
    def __init__(self, root: Path):
        self.port = 65500
        self.terminal_process = None
        self.log_path = root / "managerlog.txt"
        self.entries: list[str] = []

    def log(self, text: str) -> None:
        self.entries.append(text)


class ValidationTests(unittest.TestCase):
    def test_validate_agent_count_accepts_positive_whole_numbers(self) -> None:
        self.assertEqual(pipeline.validate_agent_count(1), 1)
        self.assertEqual(pipeline.validate_agent_count(5), 5)
        self.assertEqual(pipeline.validate_agent_count(6), 6)

    def test_validate_agent_count_rejects_zero_negative_and_non_integers(self) -> None:
        for value in (0, -1, "3", 2.5, True, None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    pipeline.validate_agent_count(value)  # type: ignore[arg-type]

    def test_warning_mentions_count_threshold_and_reason(self) -> None:
        warning = pipeline.agent_count_warning(
            6, "six independent services", context="Manager triage plan"
        )
        self.assertIn("WARNING", warning)
        self.assertIn("6 agents", warning)
        self.assertIn("more than 5", warning)
        self.assertIn("six independent services", warning)
        self.assertIn("Manager triage plan", warning)
        self.assertIn("terminal window", warning)


class ConfirmTests(unittest.TestCase):
    def test_five_or_fewer_agents_are_not_prompted(self) -> None:
        prompts: list[str] = []
        outputs: list[str] = []
        result = pipeline.confirm_agent_count(
            5,
            "",
            input_func=lambda prompt: prompts.append(prompt) or "n",
            print_func=outputs.append,
        )
        self.assertTrue(result)
        self.assertEqual(prompts, [])
        self.assertEqual(outputs, [])

    def test_more_than_five_agents_warn_and_require_yes_to_proceed(self) -> None:
        prompts: list[str] = []
        outputs: list[str] = []
        result = pipeline.confirm_agent_count(
            6,
            "six independent modules",
            context="Manager triage plan",
            input_func=lambda prompt: prompts.append(prompt) or "y",
            print_func=outputs.append,
        )
        self.assertTrue(result)
        self.assertEqual(len(prompts), 1)
        self.assertIn("Proceed with 6 agents", prompts[0])
        warning = "\n".join(outputs)
        self.assertIn("WARNING", warning)
        self.assertIn("six independent modules", warning)
        self.assertIn("more than 5", warning)

    def test_no_and_empty_answers_abort(self) -> None:
        for answer in ("n", "no", "abort", ""):
            with self.subTest(answer=answer):
                outputs: list[str] = []
                result = pipeline.confirm_agent_count(
                    6,
                    "why",
                    input_func=lambda prompt, answer=answer: answer,
                    print_func=outputs.append,
                )
                self.assertFalse(result)
                self.assertIn("WARNING", "\n".join(outputs))

    def test_invalid_confirmation_answer_reprompts(self) -> None:
        answers = iter(["maybe", "yes"])
        outputs: list[str] = []
        result = pipeline.confirm_agent_count(
            8,
            "eight parts",
            input_func=lambda prompt: next(answers),
            print_func=outputs.append,
        )
        self.assertTrue(result)
        self.assertIn("Please answer yes to proceed or no to abort.", "\n".join(outputs))

    def test_init_manager_confirmation_uses_manager_context(self) -> None:
        outputs: list[str] = []
        self.assertTrue(
            init.confirm_manager_agent_count(
                6,
                "six modules",
                input_func=lambda prompt: "y",
                print_func=outputs.append,
            )
        )
        self.assertIn("Manager triage plan", "\n".join(outputs))

    def test_init_manager_confirmation_can_abort(self) -> None:
        self.assertFalse(
            init.confirm_manager_agent_count(
                6,
                "six modules",
                input_func=lambda prompt: "n",
                print_func=lambda text: None,
            )
        )


class TriageValidationTests(unittest.TestCase):
    def test_five_jobs_do_not_require_a_reason(self) -> None:
        work_name, summary, commands, reason = init.parse_triage(plan_json(5))
        self.assertEqual(work_name, "guard-test")
        self.assertEqual(summary, "test plan")
        self.assertEqual(len(commands), 5)
        self.assertEqual(reason, "")

    def test_six_jobs_without_reason_are_rejected_with_warning(self) -> None:
        with self.assertRaises(ValueError) as caught:
            init.parse_triage(plan_json(6))
        message = str(caught.exception)
        self.assertIn("6 agents", message)
        self.assertIn("more than 5", message)
        self.assertIn("agent_count_reason", message)

    def test_six_jobs_with_blank_reason_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            init.parse_triage(plan_json(6, "   "))

    def test_six_jobs_with_reason_are_accepted(self) -> None:
        work_name, _, commands, reason = init.parse_triage(
            plan_json(6, "six independent services")
        )
        self.assertEqual(work_name, "guard-test")
        self.assertEqual(len(commands), 6)
        self.assertEqual(reason, "six independent services")

    def test_reason_whitespace_is_normalized(self) -> None:
        _, _, _, reason = init.parse_triage(plan_json(6, "  six\n  distinct   parts "))
        self.assertEqual(reason, "six distinct parts")

    def test_retry_prompt_states_reason_requirement(self) -> None:
        prompt = init.retry_prompt("missing agent_count_reason")
        self.assertIn("more than 5", prompt)
        self.assertIn("agent_count_reason", prompt)


class DirectPromptTests(unittest.TestCase):
    def test_five_agents_skip_reason_and_confirmation(self) -> None:
        answers = iter(["5"])
        outputs: list[str] = []
        self.assertEqual(
            pipeline.ask_agent_count(
                input_func=lambda prompt: next(answers),
                print_func=outputs.append,
            ),
            5,
        )
        self.assertEqual(outputs, [])
        self.assertEqual(list(answers), [])

    def test_six_agents_require_reason_then_proceed(self) -> None:
        answers = iter(["6", "six independent modules", "y"])
        prompts: list[str] = []
        outputs: list[str] = []

        def answer(prompt: str) -> str:
            prompts.append(prompt)
            return next(answers)

        self.assertEqual(
            pipeline.ask_agent_count(input_func=answer, print_func=outputs.append),
            6,
        )
        self.assertEqual(len(prompts), 3)
        self.assertIn("Why are more than 5 agents needed?", prompts[1])
        self.assertIn("Proceed with 6 agents", prompts[2])
        output = "\n".join(outputs)
        self.assertIn("WARNING", output)
        self.assertIn("six independent modules", output)

    def test_six_agents_abort_returns_none(self) -> None:
        answers = iter(["6", "six independent modules", "n"])
        self.assertIsNone(
            pipeline.ask_agent_count(
                input_func=lambda prompt: next(answers),
                print_func=lambda text: None,
            )
        )

    def test_blank_reason_is_rejected_then_reasked(self) -> None:
        answers = iter(["6", "", "  ", "six independent modules", "y"])
        outputs: list[str] = []
        self.assertEqual(
            pipeline.ask_agent_count(
                input_func=lambda prompt: next(answers),
                print_func=outputs.append,
            ),
            6,
        )
        self.assertIn(
            "A reason is required when requesting more than 5 agents.",
            "\n".join(outputs),
        )

    def test_invalid_counts_are_rejected_then_reasked(self) -> None:
        answers = iter(["0", "abc", "2"])
        outputs: list[str] = []
        self.assertEqual(
            pipeline.ask_agent_count(
                input_func=lambda prompt: next(answers),
                print_func=outputs.append,
            ),
            2,
        )
        output = "\n".join(outputs)
        self.assertIn("At least one agent is required.", output)
        self.assertIn("Please enter a whole number.", output)


class EntryPointGuardTests(unittest.TestCase):
    def test_init_aborts_before_starting_pipeline_when_user_declines(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            (root / init.MANAGER_FOLDER).mkdir()
            manager = FakeManager(root)
            with (
                mock.patch.object(init, "ask_request", return_value="build six things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(init, "ask_manager", return_value=plan_json(6, "six modules")),
                mock.patch.object(init, "confirm_manager_agent_count", return_value=False),
                mock.patch.object(init, "run_pipeline") as run_pipeline,
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
            ):
                code = init.main(["--root", temp])
        self.assertEqual(code, 1)
        run_pipeline.assert_not_called()
        log = "\n".join(manager.entries)
        self.assertIn("WARNING: MANAGER REQUESTED 6 AGENTS", log)
        self.assertIn("USER ABORTED 6-AGENT PLAN; NO WORKERS STARTED", log)

    def test_init_starts_pipeline_after_user_confirms_six_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            (root / init.MANAGER_FOLDER).mkdir()
            manager = FakeManager(root)
            answers = iter([plan_json(6, "six modules"), "briefing text"])
            with (
                mock.patch.object(init, "ask_request", return_value="build six things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(init, "ask_manager", side_effect=lambda *a, **k: next(answers)),
                mock.patch.object(init, "confirm_manager_agent_count", return_value=True) as confirm,
                mock.patch.object(init, "run_pipeline", return_value=(0, "pipeline done\n")) as run_pipeline,
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
            ):
                code = init.main(["--root", temp])
        self.assertEqual(code, 0)
        confirm.assert_called_once_with(6, "six modules")
        run_pipeline.assert_called_once()
        self.assertEqual(len(run_pipeline.call_args.args[2]), 6)
        log = "\n".join(manager.entries)
        self.assertIn("USER CONFIRMED 6-AGENT PLAN", log)

    def test_init_warns_manager_and_requires_reason_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pipeline.py").write_text("# placeholder\n", encoding="utf-8")
            (root / init.MANAGER_FOLDER).mkdir()
            manager = FakeManager(root)
            answers = iter(
                [
                    plan_json(6),
                    plan_json(6, "six independent modules"),
                    "briefing text",
                ]
            )
            with (
                mock.patch.object(init, "ask_request", return_value="build six things"),
                mock.patch.object(init, "start_manager", return_value=manager),
                mock.patch.object(
                    init, "ask_manager", side_effect=lambda *a, **k: next(answers)
                ) as ask_manager,
                mock.patch.object(init, "confirm_manager_agent_count", return_value=True),
                mock.patch.object(init, "run_pipeline", return_value=(0, "pipeline done\n")),
                mock.patch.object(pipeline, "kill_port_listeners"),
                mock.patch.object(pipeline, "close_terminal"),
            ):
                code = init.main(["--root", temp])
        self.assertEqual(code, 0)
        self.assertEqual(ask_manager.call_count, 3)
        retry = ask_manager.call_args_list[1].args[1]
        self.assertIn("Your previous answer was not usable", retry)
        self.assertIn("more than 5", retry)
        self.assertIn("agent_count_reason", retry)

    def test_direct_pipeline_abort_stops_before_worker_setup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with (
                mock.patch.dict("os.environ", {"DISPLAY": ":0"}),
                mock.patch.object(pipeline, "ask_work_name", return_value="guard-test"),
                mock.patch.object(pipeline, "ask_agent_count", return_value=None),
                mock.patch.object(pipeline, "ask_commands") as ask_commands,
                mock.patch.object(pipeline, "find_free_port") as find_port,
            ):
                code = pipeline.main(["--root", temp])
        self.assertEqual(code, 1)
        ask_commands.assert_not_called()
        find_port.assert_not_called()


if __name__ == "__main__":
    unittest.main()
