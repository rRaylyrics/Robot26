import unittest

from robot_toolset_mcp.motion import MotionCoordinator


class MotionCoordinatorTest(unittest.TestCase):
    def test_claim_release_and_owner(self):
        coordinator = MotionCoordinator()
        self.assertIsNone(coordinator.owner)
        coordinator.claim("background")
        self.assertEqual(coordinator.owner, "background")
        coordinator.release("someone-else")
        self.assertEqual(coordinator.owner, "background")
        coordinator.release("background")
        self.assertIsNone(coordinator.owner)

    def test_context_manager_rejects_second_owner_and_releases(self):
        coordinator = MotionCoordinator()
        coordinator.claim("background")
        with self.assertRaisesRegex(RuntimeError, "already owned"):
            with coordinator.external_motion("manual"):
                pass
        coordinator.release("background")
        with coordinator.external_motion("manual"):
            self.assertEqual(coordinator.owner, "manual")
        self.assertIsNone(coordinator.owner)


if __name__ == "__main__":
    unittest.main()
