from __future__ import annotations

import unittest

import init


class ConfirmModePromptTests(unittest.TestCase):
    def test_prompt_includes_the_command_and_asks_for_reflection(self) -> None:
        prompt = init.confirmation_prompt("build a report")
        self.assertIn("build a report", prompt)
        self.assertIn("reflect back", prompt)
        self.assertIn("Do not call tools", prompt)

    def test_only_explicit_positive_answers_confirm(self) -> None:
        for answer in ("y", "yes", "confirm", "run", "ok", "proceed"):
            self.assertTrue(init.confirmation_accepted(answer))
        for answer in ("", "refine", "no", "n", "maybe", "  "):
            self.assertFalse(init.confirmation_accepted(answer))


if __name__ == "__main__":
    unittest.main()
