"""Två familjemedlemmar får inte tyst skriva över varandras veckodokument."""
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.data_guard import isolated_test_data_dir  # noqa: E402
isolated_test_data_dir()
from services.household.store import HouseholdStore, HouseholdError  # noqa: E402
from services.household.routes import HouseholdRouter  # noqa: E402


class HouseholdDocumentRevisionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "household.db"
        self.store = HouseholdStore(self.path)
        self.addCleanup(self.store.close)
        self.household = self.store.create_household(1, "Testfamilj")["id"]
        invite = self.store.create_invite(self.household, 1)
        self.store.accept_invite(invite["token"], 2)

    def test_create_and_update_require_document_revision_not_household_revision(self):
        first = self.store.set_doc(self.household, 1, "week", {"monday": "soppa"}, expected_revision=0)
        self.store.set_doc(self.household, 2, "settings", {"budget": 800})
        updated = self.store.set_doc(self.household, 2, "week", {"monday": "taco"}, expected_revision=first["revision"])
        self.assertGreater(updated["revision"], first["revision"])
        self.assertEqual(self.store.get_doc(self.household, 1, "week"), {"monday": "taco"})

    def test_stale_write_does_not_change_revision_or_data(self):
        first = self.store.set_doc(self.household, 1, "week", {"monday": "soppa"}, expected_revision=0)
        with self.assertRaises(HouseholdError) as error:
            self.store.set_doc(self.household, 2, "week", {"monday": "taco"}, expected_revision=0)
        self.assertEqual(error.exception.current_revision, first["revision"])
        self.assertEqual(self.store.revision(self.household), first["revision"])
        self.assertEqual(self.store.get_doc(self.household, 2, "week"), {"monday": "soppa"})

    def test_concurrent_two_connections_can_commit_only_one_version(self):
        other = HouseholdStore(self.path)
        self.addCleanup(other.close)
        first = self.store.set_doc(self.household, 1, "week", {}, expected_revision=0)
        barrier = threading.Barrier(2)
        def writer(store, user_id, value):
            barrier.wait(timeout=3)
            try:
                result = store.set_doc(self.household, user_id, "week", {"monday": value}, expected_revision=first["revision"])
                return ("committed", result["revision"], value)
            except HouseholdError as error:
                return ("conflict", error.current_revision, value)
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(writer, self.store, 1, "soppa")
            right = pool.submit(writer, other, 2, "taco")
            outcomes = [left.result(timeout=10), right.result(timeout=10)]
        self.assertCountEqual([row[0] for row in outcomes], ["committed", "conflict"])
        committed = next(row for row in outcomes if row[0] == "committed")
        conflict = next(row for row in outcomes if row[0] == "conflict")
        self.assertEqual(committed[1], conflict[1])
        self.assertEqual(self.store.docs_since(self.household, first["revision"])["week"]["body"], {"monday": committed[2]})

    def test_legacy_write_compatible_and_bad_revision_rejected(self):
        prior = self.store.set_doc(self.household, 1, "week", {"monday": "soppa"})
        for value in (None, True, "1", -1, 1.5):
            with self.subTest(value=value), self.assertRaises(HouseholdError):
                self.store.set_doc(self.household, 2, "week", {"monday": "taco"}, expected_revision=value)
        self.assertEqual(self.store.revision(self.household), prior["revision"])
        self.assertEqual(self.store.get_doc(self.household, 2, "week"), {"monday": "soppa"})

    def test_route_conflict_reports_current_version_without_notifying(self):
        router = HouseholdRouter(self.store, Mock(), Mock())
        router._notify = Mock()
        status, first = router._doc(1, "", {"doc": "week", "body": {"monday": "soppa"}, "expectedRevision": 0})
        self.assertEqual(status, 200)
        router._notify.assert_called_once()
        router._notify.reset_mock()
        status, response = router._doc(2, "", {"doc": "week", "body": {"monday": "taco"}, "expectedRevision": 0})
        self.assertEqual(status, 409)
        self.assertEqual(response["currentRevision"], first["revision"])
        router._notify.assert_not_called()
        self.assertEqual(self.store.get_doc(self.household, 2, "week"), {"monday": "soppa"})
        status, result = router._doc(2, "", {"doc": "week", "body": {"monday": "taco"}, "expectedRevision": response["currentRevision"]})
        self.assertEqual(status, 200)
        self.assertGreater(result["revision"], first["revision"])
        router._notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
