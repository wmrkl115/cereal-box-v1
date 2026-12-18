from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import init
import pipeline


def plan(agent_count: int) -> str:
    return json.dumps(
        {
            "work_name": "budget-test",
            "summary": "test",
            "agent_count_reason": "test",
            "jobs": [
                {"worker": f"worker-{index}", "command": "do one thing"}
                for index in range(1, agent_count + 1)
            ],
        }
    )


class BudgetHelpersTest(unittest.TestCase):
    def test_hard_max_agents(self) -> None:
        self.assertEqual(len(init.parse_triage(plan(8))[2]), 8)
        with self.assertRaises(ValueError):
            init.parse_triage(plan(9))

    def test_heavy_artifact_detection(self) -> None:
        self.assertTrue(
            pipeline.is_heavy_artifact_call(
                "bash", json.dumps({"command": "python build_chart.py"})
            )
        )
        self.assertFalse(
            pipeline.is_heavy_artifact_call("bash", json.dumps({"command": "ls -la"}))
        )

    def test_prompt_names_limits(self) -> None:
        prompt = pipeline.build_prompt(
            "task", Path("/tmp"), Path("/tmp/results"), pipeline.WorkerLimits()
        )
        self.assertIn("60 tool calls", prompt)
        self.assertIn("3 image reads", prompt)
        self.assertIn("8 web searches", prompt)


class FakeClient:
    def __init__(self, events: list[dict]) -> None:
        self._events = events
        self.cancelled = False

    def prompt(self, session_id: str, text: str) -> None:
        return None

    def events(self, session_id: str) -> list[dict]:
        return list(self._events)

    def cancel(self, session_id: str) -> None:
        self.cancelled = True

    def state(self, session_id: str) -> dict:
        return {}


class MonitorBudgetTest(unittest.TestCase):
    def test_image_cap_stops_worker(self) -> None:
        events = [
            {
                "seq": index,
                "type": "tool/call",
                "data": {"name": "read_image", "arguments": "{}"},
            }
            for index in range(1, 5)
        ]
        client = FakeClient(events)
        with tempfile.TemporaryDirectory() as temp:
            state = pipeline.WorkerState(
                name="worker-1", directory=Path(temp), port=0, session_id="s1"
            )
            state.client = client
            pipeline.monitor_worker(state, "prompt", timeout=5, limits=pipeline.WorkerLimits())
            self.assertEqual(state.status, "stopped")
            self.assertTrue(client.cancelled)
            self.assertIn("image reads", state.error)

    def test_token_cap_stops_worker(self) -> None:
        events = [
            {
                "seq": 1,
                "type": "assistant/message",
                "data": {
                    "message": {"content": []},
                    "usage": {"totalTokens": 11_000_000, "cacheReadTokens": 10_000_000},
                },
            }
        ]
        client = FakeClient(events)
        with tempfile.TemporaryDirectory() as temp:
            state = pipeline.WorkerState(
                name="worker-1", directory=Path(temp), port=0, session_id="s1"
            )
            state.client = client
            pipeline.monitor_worker(state, "prompt", timeout=5, limits=pipeline.WorkerLimits())
            self.assertEqual(state.status, "stopped")
            self.assertTrue(client.cancelled)
            self.assertIn("tokens used", state.error)


class RunBudgetTest(unittest.TestCase):
    def test_total_token_budget_sets_stop(self) -> None:
        budget = pipeline.RunBudget(mode="tokens", limit=10)
        self.assertFalse(budget.add(6, 0))
        self.assertTrue(budget.add(6, 0))
        self.assertTrue(budget.stop_event.is_set())
        self.assertIn("total tokens", budget.exceeded_reason)

    def test_total_cost_budget_uses_usd_and_cny(self) -> None:
        usd = pipeline.RunBudget(mode="cost", limit=1.0, currency="USD")
        self.assertFalse(usd.add(0, 0.6))
        self.assertTrue(usd.add(0, 0.6))

        cny = pipeline.RunBudget(mode="cost", limit=7.2, currency="CNY", cny_rate=7.2)
        self.assertFalse(cny.add(0, 0.6))
        self.assertTrue(cny.add(0, 0.6))
        self.assertIn("CNY", cny.exceeded_reason)


if __name__ == "__main__":
    unittest.main()
