"""Store/service lifecycle and HTTP API tests, including the concurrent
same-block claim race and the reprint-batch ordering semantics."""
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from typeworkshop import ConflictError
from typeworkshop.server import make_server
from typeworkshop.service import WorkshopService
from typeworkshop.store import Store

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"


def load_example(name):
    return json.loads((EX / name).read_text("utf-8"))


class TestStoreLifecycle(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.service = WorkshopService(store=self.store)

    def tearDown(self):
        self.store.close()

    def _solve_small(self):
        return self.service.solve(load_example("small_box.json"))

    def test_install_conflict_idempotent_and_removal(self):
        plan = self._solve_small()
        sid = plan["solution_id"]
        res = self.service.install({"solution_id": sid, "page": 1,
                                    "idempotency_key": "k1"})
        self.assertEqual(res["pages_confirmed"], [1])
        iid = res["impressions"][0]["impression_id"]
        self.assertEqual(len(res["receipts"]), 1)
        seq1 = res["receipts"][0]["seq"]

        # Replay with the same idempotency key returns the same impression.
        replay = self.service.install({"solution_id": sid, "page": 1,
                                       "idempotency_key": "k1"})
        self.assertEqual(replay["impressions"][0]["impression_id"], iid)

        # A new confirmation of the same page blocks -> 409-style conflict.
        with self.assertRaises(ConflictError) as ctx:
            self.service.install({"solution_id": sid, "page": 1,
                                   "idempotency_key": "k2"})
        conflicts = ctx.exception.details["conflicts"]
        self.assertTrue(any(c["block_id"] == "T001" for c in conflicts))
        self.assertEqual(ctx.exception.details["completed_pages"], [])

        # Inventory reflects 16 mounted blocks.
        inv = self.service.inventory()
        mounted = {b["bid"] for b in inv["blocks"] if b["state"] == "mounted"}
        self.assertEqual(len(mounted), 16)
        self.assertNotIn("T099", mounted)  # was already mounted in payload?

        # Removal receipt releases all blocks.
        rm = self.service.remove({"impression_id": iid,
                                  "idempotency_key": "rm1"})
        self.assertEqual(len(rm["blocks_returned"]), 16)
        seq2 = rm["receipt"]["seq"]
        self.assertGreater(seq2, seq1)
        inv = self.service.inventory()
        self.assertEqual({b["bid"] for b in inv["blocks"]
                          if b["state"] == "mounted"}, set())

        # Old impression query reads the actual installed record (now removed).
        imp = self.service.impression(iid)["impression"]
        self.assertEqual(imp["status"], "removed")
        self.assertEqual(imp["removal_receipt_id"], rm["receipt"]["receipt_id"])

        # Removal replay is idempotent.
        rm2 = self.service.remove({"impression_id": iid,
                                    "idempotency_key": "rm1"})
        self.assertEqual(rm2["receipt"]["receipt_id"], rm["receipt"]["receipt_id"])

    def test_concurrent_claims_single_winner_at_store_level(self):
        results = []
        barrier = threading.Barrier(12)

        def worker(i):
            barrier.wait()
            try:
                r = self.store.claim_blocks(["SHARED"], idempotency_key=f"c{i}")
                results.append(("win", i, r["receipt"]["seq"]))
            except ConflictError as e:
                results.append(("lose", i, e.details["conflicts"][0]["block_id"]))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wins = [r for r in results if r[0] == "win"]
        loses = [r for r in results if r[0] == "lose"]
        self.assertEqual(len(wins), 1)
        self.assertEqual(len(loses), 11)
        self.assertEqual(loses[0][2], "SHARED")
        # server-confirmed sequence is unique and monotonic
        self.assertEqual(len({r[2] for r in wins}), 1)
        inv = {b["bid"]: b for b in self.store.block_inventory()}
        self.assertEqual(inv["SHARED"]["state"], "mounted")


class TestReprintBatch(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.service = WorkshopService(store=self.store)
        self.store.seed_scenario(load_example("reprint_seed.json"))

    def test_batch_uses_returned_blocks_and_keeps_retained_mount(self):
        batch = load_example("reprint_batch_request.json")
        res = self.service.reprint_batch(batch)
        self.assertTrue(res["feasible"], res["errors"])
        kinds = [s["kind"] for s in res["print_order"]]
        self.assertEqual(kinds, ["print_installed", "compose", "compose"])
        self.assertEqual(res["steps"][1]["blocks"], ["T-C", "T-D", "T-E"])
        self.assertEqual(res["steps"][2]["blocks"], ["T-F", "T-G"])
        # retained old page still mounted on the original blocks
        keep = self.store.get_impression("OLD-KEEP")
        self.assertEqual(keep["status"], "mounted")
        self.assertEqual(keep["blocks"], ["T-A", "T-B"])

    def test_batch_rejects_borrowing_retained_blocks(self):
        bad = load_example("reprint_bad_request.json")
        res = self.service.reprint_batch(bad)
        self.assertFalse(res["feasible"])
        self.assertIn(res["errors"][0]["code"],
                      ("GLYPH_BLOCK_SCARCITY", "TYPE_BLOCK_SHORTAGE",
                       "NO_FEASIBLE_PLAN"))
        keep = self.store.get_impression("OLD-KEEP")
        self.assertEqual(keep["status"], "mounted")

    def test_batch_execute_installs_in_order(self):
        batch = load_example("reprint_batch_request.json")
        res = self.service.reprint_batch(batch, execute=True)
        self.assertTrue(res["ok"], res)
        mounted = self.store.mounted_bids()
        for bid in ("T-A", "T-B", "T-C", "T-D", "T-E", "T-F", "T-G"):
            self.assertIn(bid, mounted)
        # the retained reprint is logged as a print-from-mount event
        events = self.store.list_events(limit=50)
        self.assertTrue(any(e["kind"] == "reprint" and
                           e["impression_id"] == "OLD-KEEP" for e in events))


class TestHTTPAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Store(":memory:")
        cls.service = WorkshopService(store=cls.store)
        cls.httpd = make_server("127.0.0.1", 0, service=cls.service)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.store.close()
        cls.thread.join(timeout=5)

    def call(self, method, path, body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_health_and_manifest(self):
        st, h = self.call("GET", "/health")
        self.assertEqual(st, 200)
        self.assertTrue(h["ok"])
        st, m = self.call("GET", "/openapi.json")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(m["endpoints"]), 10)

    def test_solve_alias_and_full_flow(self):
        inst = load_example("small_box.json")
        st, plan = self.call("POST", "/api/solve", inst)
        self.assertEqual(st, 200)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["objective"]["pages"], 1)
        sid = plan["solution_id"]
        st, inst_res = self.call("POST", "/install",
                                 {"solution_id": sid, "page": 1,
                                  "idempotency_key": "http-k1"})
        self.assertEqual(st, 201, inst_res)
        iid = inst_res["impressions"][0]["impression_id"]
        st, imps = self.call("GET", "/impressions")
        self.assertEqual(st, 200)
        self.assertTrue(any(i["impression_id"] == iid for i in imps["impressions"]))
        st, rm = self.call("POST", "/remove",
                           {"impression_id": iid, "idempotency_key": "http-rm1"})
        self.assertEqual(st, 200, rm)
        self.assertEqual(len(rm["blocks_returned"]), 16)

    def test_exhaust_endpoint(self):
        st, rep = self.call("POST", "/exhaust", load_example("small_box.json"))
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["optimal_key"]["pages"], 1)
        self.assertEqual(rep["optimal_key"]["break_signature"],
                         [2, 5, 9, 12, 16])

    def test_no_solution_returns_reason_not_500(self):
        st, res = self.call("POST", "/solve",
                            load_example("unsolvable_layout.json"))
        self.assertEqual(st, 200)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "LINE_WIDTH_EXCEEDS_PLATE")

    def test_install_without_plan_returns_400(self):
        st, r = self.call("POST", "/install", {})
        self.assertEqual(st, 400)
        self.assertEqual(r["code"], "INVALID_INPUT")

    def test_malformed_json_400(self):
        req = urllib.request.Request(
            self.base + "/solve", data=b"{not json", method="POST",
            headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            body = json.loads(e.read().decode())
            self.assertFalse(body["ok"])

    def test_http_concurrent_claim_race(self):
        results = []
        barrier = threading.Barrier(10)

        def worker(i):
            barrier.wait()
            st, r = self.call("POST", "/blocks/claim",
                              {"blocks": ["HTTP-RACE"],
                               "idempotency_key": f"http-race-{i}"})
            results.append((i, st))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wins = [r for r in results if r[1] == 201]
        conflicts = [r for r in results if r[1] == 409]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(conflicts), 9)

    def test_reprint_batch_http(self):
        self.call("POST", "/admin/reset", {})
        st, seed = self.call("POST", "/admin/seed", load_example("reprint_seed.json"))
        self.assertEqual(st, 200, seed)
        st, batch = self.call("POST", "/reprint-batch",
                              load_example("reprint_batch_request.json"))
        self.assertEqual(st, 200)
        self.assertTrue(batch["feasible"], batch.get("errors"))
        st, ex = self.call("POST", "/reprint-batch/execute",
                           load_example("reprint_batch_request.json"))
        self.assertEqual(st, 200)
        self.assertTrue(ex["ok"])


if __name__ == "__main__":
    unittest.main()
