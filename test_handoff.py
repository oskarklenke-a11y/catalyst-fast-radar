import unittest

from handoff import build_marker

COMMIT = "a" * 40
FIRST = "1" * 64
SECOND = "2" * 64


class HandoffTest(unittest.TestCase):
    def previous(self, *ids):
        return {"schema": 1, "kind": "signals", "signals": list(ids)}

    def test_batch_includes_existing_and_new_ids_only(self):
        state = {"signals": [{"id": FIRST}, {"id": SECOND, "title": "not published"}, {"id": SECOND}]}
        marker = build_marker(state, self.previous(FIRST), COMMIT)
        self.assertEqual(marker, {
            "schema": 1, "kind": "signals", "state_commit": COMMIT, "signals": [FIRST, SECOND],
        })

    def test_unchanged_or_empty_does_not_trigger(self):
        self.assertIsNone(build_marker({"signals": [{"id": FIRST}]}, self.previous(FIRST), COMMIT))
        self.assertIsNone(build_marker({"signals": []}, self.previous(FIRST), COMMIT))

    def test_test_marker_preserves_previous_ids(self):
        marker = build_marker({"signals": [{"id": SECOND}]}, self.previous(FIRST), COMMIT, "123-1")
        self.assertEqual(marker["kind"], "transport_test")
        self.assertEqual(marker["test_id"], "123-1")
        self.assertEqual(marker["signals"], [FIRST])

    def test_rejects_noncanonical_signal_ids(self):
        with self.assertRaises(ValueError):
            build_marker({"signals": [{"id": "unsafe"}]}, self.previous(), COMMIT)


if __name__ == "__main__":
    unittest.main()
