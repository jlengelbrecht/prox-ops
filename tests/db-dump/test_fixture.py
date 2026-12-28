"""Exercise the disposable shell lifetime without sleeping or launching Docker."""

import unittest
from unittest.mock import call, patch

import rehearse


class FixtureLifetimeTests(unittest.TestCase):
    def test_last_command_has_time_to_finish_before_cleanup(self):
        budget = rehearse.FIXTURE_BUDGET
        lifetime = budget + 2 * rehearse.DOCKER_TIMEOUT
        with patch.object(rehearse, "docker", return_value=b"fixture\n") as docker:
            clock = patch("rehearse.time.monotonic", side_effect=[0, budget - 1, budget])
            with clock, rehearse.fixture_shell("image") as execute:
                execute("true")
                with self.assertRaisesRegex(TimeoutError, "budget exhausted"):
                    execute("late")
            self.assertEqual(
                docker.call_args_list,
                [
                    call("run", "--rm", "-d", "image", "-c", f"exec sleep {lifetime}"),
                    call("exec", "-i", "fixture", "true"),
                    call("rm", "-f", "fixture"),
                ],
            )

    def test_command_failure_removes_the_container(self):
        with patch.object(
            rehearse, "docker", side_effect=[b"fixture", TimeoutError(), b""]
        ) as docker:
            with self.assertRaises(TimeoutError), rehearse.fixture_shell("image") as execute:
                execute("slow")
            self.assertEqual(docker.call_args, call("rm", "-f", "fixture"))


if __name__ == "__main__":
    unittest.main()
