import json
from threading import Event, Thread

from app.errors import BusinessError, Forbidden
from tests.support import CatalogCase, VIEWER

# A second branch syncs its manual: local numbering differs, while source,
# edition, section and (mostly) passage match the already published clauses.
BRANCH_B = [
    {"id": "B-101", "sequence": 1, "record": {
        "topic": "pickup", "title": "到馆取件", "terms": ["pickup", "booking", "取件", "最迟"],
        "source": "GL-PICKUP", "version": 3, "section": "2.1", "access": "public",
        "passage": "请在预约起始时间后 10 分钟内到借出柜台。超时后该预约转候补。"}},
    {"id": "B-102", "sequence": 1, "record": {
        "topic": "pickup", "title": "取件延误处理", "terms": ["late", "delay", "pickup", "延误"],
        "source": "GL-PICKUP", "version": 3, "section": "2.3", "access": "public",
        "passage": "预计无法准时取件时，请通过馆内预约页选择改期。有候补的预约不可延长保留时间。"}},
    {"id": "B-103", "sequence": 1, "record": {
        "topic": "pickup", "title": "自习位暂留", "terms": ["自习", "座位"],
        "source": "GL-BRANCH", "version": 1, "section": "7.1", "access": "public",
        "passage": "本分馆自习位保留 30 分钟，超时自动释放。"}},
]


class BranchSyncTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.edit("ingest", {"events": BRANCH_B}, "branch-b-sync")
        self.generation = self.edit("publish", {"revision": 1, "expected_generation": 1},
                                    "branch-b-release")["generation"]

    def search(self, query):
        return self.catalog.search(VIEWER, query)

    def test_latest_query_still_cites_pickup_clause_after_sync(self):
        result = self.search({"text": "最迟"})
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["citation"],
                         {"source": "GL-PICKUP", "document_version": 3, "section": "2.1"})
        self.assertEqual(item["copies"], 2)

    def test_conflicting_retention_answers_conservatively_without_guarantee(self):
        result = self.search({"text": "最迟"})
        item = result["items"][0]
        self.assertIn("10 分钟", item["passage"])
        self.assertNotIn("20 分钟", item["passage"])
        self.assertEqual(item["conflict"]["status"], "unverified")
        self.assertEqual(item["conflict"]["applied_minutes"], 10)
        self.assertEqual([variant["minutes"] for variant in item["conflict"]["variants"]], [10, 20])
        self.assertIn("10 分钟", item["conflict"]["reply"])
        self.assertIn("勿当作保证", item["conflict"]["reply"])
        self.assertTrue(result["metadata"]["unverified"])

    def test_identical_branch_copy_cites_the_same_section_once(self):
        result = self.search({"text": "延误", "history": ["取件"]})
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["citation"],
                         {"source": "GL-PICKUP", "document_version": 3, "section": "2.3"})
        self.assertEqual(item["copies"], 2)
        self.assertNotIn("conflict", item)
        self.assertNotIn("unverified", result["metadata"])

    def retract(self, key, local_id, version):
        result = self.edit("operate", {"command": "withdraw-passage",
                                       "payload": {"id": local_id, "expected_version": version},
                                       "expected_generation": self.generation}, key)
        self.generation = result["generation"]
        return result

    def test_retraction_hides_text_and_keeps_other_clauses(self):
        self.retract("retract-b101", "B-101", 3)
        result = self.search({"text": "最迟"})
        item = result["items"][0]
        self.assertIn("20 分钟", item["passage"])
        self.assertNotIn("conflict", item)
        self.assertNotIn("10 分钟", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("unverified", result["metadata"])
        # The identical-copy clause and the branch-local clause stay citable.
        self.assertEqual(self.search({"text": "延误", "history": ["取件"]})["items"][0]["citation"]["section"],
                         "2.3")
        self.assertEqual(len(self.search({"text": "自习"})["items"]), 1)

    def test_retracting_one_identical_copy_keeps_section_citable(self):
        self.retract("retract-b102", "B-102", 3)
        result = self.search({"text": "延误", "history": ["取件"]})
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["citation"]["section"], "2.3")
        self.assertNotIn("copies", item)

    def test_retracting_unique_clause_removes_only_that_text(self):
        self.retract("retract-b103", "B-103", 1)
        result = self.search({"text": "自习"})
        self.assertEqual(result["items"], [])
        self.assertNotIn("自习位", json.dumps(result, ensure_ascii=False))
        self.assertEqual(len(self.search({"text": "最迟"})["items"]), 1)
        self.assertEqual(len(self.search({"text": "归还 延误"})["items"]), 1)

    def test_withdraw_requires_staff_and_matching_version(self):
        with self.assertRaises(Forbidden):
            self.catalog.edit(VIEWER, "operate", {"command": "withdraw-passage",
                                                  "payload": {"id": "B-101", "expected_version": 3},
                                                  "expected_generation": self.generation}, "viewer-retract")
        with self.assertRaises(BusinessError):
            self.edit("operate", {"command": "withdraw-passage",
                                  "payload": {"id": "B-101", "expected_version": 99},
                                  "expected_generation": self.generation}, "stale-retract")

    def test_retraction_during_peak_never_leaks_withdrawn_text(self):
        before = self.generation
        stop = Event()
        failures, generations = [], []

        def reader():
            while not stop.is_set():
                try:
                    generations.append(self.search({"text": "最迟"})["generation"])
                except Exception as error:  # noqa: BLE001 - collected and asserted below
                    failures.append(error)

        readers = [Thread(target=reader, daemon=True) for _ in range(4)]
        for thread in readers:
            thread.start()
        self.retract("peak-retract", "B-101", 3)
        stop.set()
        for thread in readers:
            thread.join(5)
        self.assertEqual(failures, [])
        self.assertTrue(set(generations) <= {before, self.generation})
        result = self.search({"text": "最迟"})
        self.assertNotIn("10 分钟", json.dumps(result, ensure_ascii=False))
        self.assertIn("20 分钟", result["items"][0]["passage"])
