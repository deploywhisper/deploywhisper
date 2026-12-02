"""Declared and observed environment classification."""

import unittest

from analysis.grounded_environment import classify_grounded_environment


class GroundedEnvironmentTests(unittest.TestCase):
    def test_sources_and_states(self):
        for declared, live, state in [
            (["PROD"], ["production"], "current"),
            (["test"], ["dev"], "conflicting"),
            (["nonprod"], ["preprod"], "conflicting"),
            (["QA"], ["production"], "conflicting"),
            (["dev"], [], "incomplete"),
            ([], [], "missing"),
            (["[MASKED_ACCOUNT]"], ["[masked_account]"], "missing"),
            (["Prod"], ["111111111111"], "incomplete"),
        ]:
            with self.subTest(declared=declared, live=live):
                self.assertEqual(
                    state, classify_grounded_environment(declared, live)["state"]
                )
