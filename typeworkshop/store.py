"""Persistent workshop state.

Single SQLite database (stdlib) guarded by a process-wide re-entrant lock so the
threaded HTTP server serializes every block check-and-claim.  Every state
transition is appended to ``events`` with a monotonically increasing sequence
and receipts get a server-assigned ``seq``; that sequence is the
"server-confirmed order" for removal receipts and competing job claims.

The database file lives under ``state/workshop.db`` by default so installation
and receipt records survive server restarts (old impression query).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

from . import ConflictError, WorkshopError
from .schema import extract_catalog_ids


def _now() -> float:
    return time.time()


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    solution_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    instance_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    source TEXT
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    seq INTEGER UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    ref_type TEXT,
    ref_id TEXT,
    idempotency_key TEXT UNIQUE,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS impressions (
    impression_id TEXT PRIMARY KEY,
    install_id TEXT,
    job_id TEXT,
    page_no INTEGER,
    solution_id TEXT,
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'mounted',
    layout_json TEXT,
    instance_json TEXT,
    blocks_json TEXT NOT NULL DEFAULT '[]',
    install_receipt_id TEXT,
    removal_receipt_id TEXT,
    removed_at REAL,
    idempotency_key TEXT
);
CREATE TABLE IF NOT EXISTS blocks (
    bid TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'box',
    impression_id TEXT,
    updated_seq INTEGER
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    bid TEXT,
    impression_id TEXT,
    receipt_id TEXT,
    detail_json TEXT
);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.lock = threading.RLock()
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False,
                                    isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.executescript(SCHEMA)
        self._seq = int(self._meta_get("receipt_seq", "0") or "0")

    def close(self):
        with self.lock:
            self.conn.close()

    # -- low level --------------------------------------------------------
    def _meta_get(self, k: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row["v"] if row else default

    def _meta_set(self, k: str, v: str):
        self.conn.execute(
            "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, v))

    def _next_receipt_seq(self) -> int:
        self._seq += 1
        self._meta_set("receipt_seq", str(self._seq))
        return self._seq

    def _event(self, kind: str, *, bid: str | None = None,
               impression_id: str | None = None,
               receipt_id: str | None = None, detail: dict | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO events(ts,kind,bid,impression_id,receipt_id,detail_json)"
            " VALUES(?,?,?,?,?,?)",
            (_now(), kind, bid, impression_id, receipt_id,
             json.dumps(detail or {}, ensure_ascii=False)))
        return int(cur.lastrowid)

    def reset(self):
        with self.lock:
            for t in ("events", "impressions", "receipts", "plans", "blocks", "meta"):
                self.conn.execute(f"DELETE FROM {t}")
            self._seq = 0

    # -- plans ------------------------------------------------------------
    def save_plan(self, instance: dict, plan: dict, *, source: str = "solve",
                  solution_id: str | None = None) -> str:
        sid = solution_id or _uid("SOL")
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO plans(solution_id,created_at,"
                "instance_json,plan_json,source) VALUES(?,?,?,?,?)",
                (sid, _now(), json.dumps(instance, ensure_ascii=False),
                 json.dumps(plan, ensure_ascii=False), source))
            self._event("solve", detail={"solution_id": sid,
                                          "pages": plan.get("objective", {}).get("pages")})
        return sid

    def get_plan(self, solution_id: str) -> dict | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM plans WHERE solution_id=?", (solution_id,)).fetchone()
        if not row:
            return None
        return {"solution_id": row["solution_id"],
                "instance": json.loads(row["instance_json"]),
                "plan": json.loads(row["plan_json"]),
                "created_at": row["created_at"], "source": row["source"]}

    # -- block catalog / inventory ---------------------------------------
    def upsert_catalog(self, bids: list[str]):
        with self.lock:
            for bid in dict.fromkeys(bids):
                self.conn.execute(
                    "INSERT INTO blocks(bid,state) VALUES(?, 'box') "
                    "ON CONFLICT(bid) DO NOTHING", (bid,))

    def block_inventory(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT bid,state,impression_id,updated_seq FROM blocks "
                "ORDER BY bid").fetchall()
        return [dict(r) for r in rows]

    def mounted_bids(self) -> set[str]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT bid FROM blocks WHERE state='mounted'").fetchall()
        return {r["bid"] for r in rows}

    def _require_box(self, bids: list[str], *, impression_id: str,
                     receipt_id: str) -> None:
        """Check-and-claim bids atomically (caller holds lock)."""
        conflicts = []
        for bid in dict.fromkeys(bids):
            row = self.conn.execute("SELECT * FROM blocks WHERE bid=?",
                                    (bid,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO blocks(bid,state,impression_id) VALUES(?, 'box', NULL)",
                    (bid,))
                row = self.conn.execute("SELECT * FROM blocks WHERE bid=?",
                                         (bid,)).fetchone()
            if row["state"] != "box":
                holder = row["impression_id"]
                imp = self.conn.execute(
                    "SELECT impression_id, install_receipt_id FROM impressions "
                    "WHERE impression_id=?", (holder,)).fetchone()
                conflicts.append({
                    "block_id": bid,
                    "holder_impression_id": holder,
                    "holder_receipt_id": imp["install_receipt_id"] if imp else None,
                })
        if conflicts:
            raise ConflictError(
                "字块已上机占用，服务器拒绝重复确认",
                details={"conflicts": conflicts})
        seq = self._event  # noqa: F841 (clarity)
        for bid in dict.fromkeys(bids):
            evseq = self._event("claim", bid=bid, impression_id=impression_id,
                                receipt_id=receipt_id)
            self.conn.execute(
                "UPDATE blocks SET state='mounted', impression_id=?, "
                "updated_seq=? WHERE bid=?", (impression_id, evseq, bid))

    def _release(self, bids: list[str], *, impression_id: str,
                 receipt_id: str):
        for bid in dict.fromkeys(bids):
            evseq = self._event("release", bid=bid, impression_id=impression_id,
                                receipt_id=receipt_id)
            self.conn.execute(
                "UPDATE blocks SET state='box', impression_id=NULL, "
                "updated_seq=? WHERE bid=?", (evseq, bid))

    # -- receipts ---------------------------------------------------------
    def _find_idem_receipt(self, key: str | None) -> dict | None:
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM receipts WHERE idempotency_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def list_receipts(self, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM receipts ORDER BY seq DESC LIMIT ?",
                (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            out.append(d)
        return out

    def get_receipt(self, rid: str) -> dict | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM receipts WHERE receipt_id=?",
                                    (rid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["payload"] = json.loads(d.pop("payload_json") or "{}")
        return d

    def list_events(self, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY seq DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r, detail=json.loads(r["detail_json"] or "{}")) for r in rows]

    def record_event(self, kind: str, *, detail: dict | None = None,
                     bid: str | None = None, impression_id: str | None = None,
                     receipt_id: str | None = None) -> int:
        with self.lock:
            return self._event(kind, bid=bid, impression_id=impression_id,
                               receipt_id=receipt_id, detail=detail)

    # -- impressions (actual installed sheets) ----------------------------
    def _impression_dict(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["layout"] = json.loads(d.pop("layout_json") or "null")
        d["instance"] = json.loads(d.pop("instance_json") or "null")
        d["blocks"] = json.loads(d.pop("blocks_json") or "[]")
        return d

    def list_impressions(self, *, status: str | None = None,
                         job_id: str | None = None,
                         include_removed: bool = True) -> list[dict]:
        q = "SELECT * FROM impressions WHERE 1=1"
        args: list[Any] = []
        if status:
            q += " AND status=?"
            args.append(status)
        if job_id:
            q += " AND job_id=?"
            args.append(job_id)
        if not include_removed and not status:
            q += " AND status='mounted'"
        q += " ORDER BY created_at, impression_id"
        with self.lock:
            rows = self.conn.execute(q, args).fetchall()
        return [self._impression_dict(r) for r in rows]

    def get_impression(self, iid: str) -> dict | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM impressions WHERE impression_id=?",
                                    (iid,)).fetchone()
        return self._impression_dict(row) if row else None

    # -- install / remove operations --------------------------------------
    def install_page(self, *, instance: dict, plan: dict, page_no: int,
                     job_id: str | None = None, install_id: str | None = None,
                     idempotency_key: str | None = None,
                     client: str | None = None) -> dict:
        """Confirm installation of one page; atomically claim its blocks."""
        with self.lock:
            existing = self._find_idem_receipt(idempotency_key)
            if existing and existing["kind"] == "install":
                imp = self.get_impression(existing["ref_id"])
                return {"receipt": self.get_receipt(existing["receipt_id"]),
                        "impression": imp, "idempotent_replay": True}
            page = next((p for p in plan.get("pages", [])
                         if int(p.get("page", -1)) == int(page_no)), None)
            if page is None:
                raise WorkshopError(f"方案中不存在第 {page_no} 页",
                                    code="INVALID_INPUT")
            bids = [g["type_block_id"]
                    for pl in page.get("placements", [])
                    for g in pl.get("glyphs", [])
                    if g.get("type_block_id")]
            if len(bids) != len(set(bids)):
                raise WorkshopError("同一页内字块编号重复", code="INVALID_INPUT")
            self.upsert_catalog(extract_catalog_ids(instance or {}))
            # Also catalog any bid missing (defensive).
            self.upsert_catalog(bids)

            impression_id = _uid("IMP")
            install_id = install_id or _uid("INS")
            receipt_id = _uid("RCP")
            # Atomic check-and-claim first: a conflict must not consume the
            # server-confirmed receipt sequence.
            self._require_box(bids, impression_id=impression_id,
                              receipt_id=receipt_id)
            seq = self._next_receipt_seq()
            self.conn.execute(
                "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                "ref_id,idempotency_key,payload_json) VALUES(?,?, 'install',?,"
                "'impression',?,?,?)",
                (receipt_id, seq, _now(), impression_id, idempotency_key,
                 json.dumps({"page": page_no, "job_id": job_id, "client": client,
                             "blocks": bids, "install_id": install_id},
                            ensure_ascii=False)))
            self.conn.execute(
                "INSERT INTO impressions(impression_id,install_id,job_id,page_no,"
                "solution_id,created_at,status,layout_json,instance_json,"
                "blocks_json,install_receipt_id,idempotency_key) "
                "VALUES(?,?,?,?,?,?,'mounted',?,?,?,?,?)",
                (impression_id, install_id, job_id, page_no,
                 plan.get("solution_id"), _now(),
                 json.dumps(page, ensure_ascii=False),
                 json.dumps(instance, ensure_ascii=False),
                 json.dumps(bids, ensure_ascii=False), receipt_id,
                 idempotency_key))
            self._event("install", impression_id=impression_id,
                        receipt_id=receipt_id,
                        detail={"page": page_no, "blocks": bids,
                                "seq": seq, "client": client})
            receipt = self.get_receipt(receipt_id)
            imp = self.get_impression(impression_id)
            return {"receipt": receipt, "impression": imp,
                    "idempotent_replay": False}

    def remove(self, *, impression_id: str | None = None,
               install_id: str | None = None, job_id: str | None = None,
               claim_id: str | None = None,
               idempotency_key: str | None = None,
               reason: str | None = None) -> dict:
        """Issue a simulated plate-removal receipt and return blocks to box."""
        target_id = impression_id or claim_id
        with self.lock:
            existing = self._find_idem_receipt(idempotency_key)
            if existing and existing["kind"] == "remove":
                payload = existing["payload"] if "payload" in existing else \
                    json.loads(existing["payload_json"] or "{}")
                imps = [self.get_impression(i) for i in
                        payload.get("impression_ids", [])]
                return {"receipt": self.get_receipt(existing["receipt_id"]),
                        "impressions": [i for i in imps if i],
                        "idempotent_replay": True}

            q = "SELECT * FROM impressions WHERE status='mounted'"
            args: list[Any] = []
            if target_id:
                q += " AND impression_id=?"
                args.append(target_id)
            elif install_id:
                q += " AND install_id=?"
                args.append(install_id)
            elif job_id:
                q += " AND job_id=?"
                args.append(job_id)
            else:
                raise WorkshopError("卸版需要指定 impression_id / install_id / job_id",
                                    code="INVALID_INPUT")
            rows = self.conn.execute(q, args).fetchall()
            if not rows:
                # Maybe it exists but already removed.
                if target_id:
                    row = self.conn.execute(
                        "SELECT * FROM impressions WHERE impression_id=?",
                        (target_id,)).fetchone()
                    if row:
                        d = self._impression_dict(row)
                        rid = d.get("removal_receipt_id")
                        if rid:
                            return {"receipt": self.get_receipt(rid),
                                    "impressions": [d],
                                    "idempotent_replay": True,
                                    "already_removed": True}
                raise WorkshopError("没有处于实装状态、可卸版的印张",
                                    code="IMPRESSION_NOT_FOUND")

            targets = [self._impression_dict(r) for r in rows]
            all_bids = sorted({b for t in targets for b in t["blocks"]})
            receipt_id = _uid("RCP")
            self._release(all_bids,
                          impression_id=targets[0]["impression_id"],
                          receipt_id=receipt_id)
            seq = self._next_receipt_seq()
            now = _now()
            for t in targets:
                self.conn.execute(
                    "UPDATE impressions SET status='removed', "
                    "removal_receipt_id=?, removed_at=? WHERE impression_id=?",
                    (receipt_id, now, t["impression_id"]))
            self.conn.execute(
                "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                "ref_id,idempotency_key,payload_json) VALUES(?,?, 'remove',?,"
                "'impression',?,?,?)",
                (receipt_id, seq, now, target_id or install_id or job_id,
                 idempotency_key,
                 json.dumps({"impression_ids": [t["impression_id"] for t in targets],
                             "blocks_returned": all_bids, "reason": reason},
                            ensure_ascii=False)))
            self._event("remove", receipt_id=receipt_id,
                        detail={"seq": seq,
                                "impression_ids": [t["impression_id"] for t in targets],
                                "blocks_returned": all_bids, "reason": reason})
            return {"receipt": self.get_receipt(receipt_id),
                    "impressions": [self.get_impression(t["impression_id"])
                                    for t in targets],
                    "blocks_returned": all_bids,
                    "idempotent_replay": False}

    def claim_blocks(self, bids: list[str], *, idempotency_key: str | None = None,
                     note: str | None = None) -> dict:
        """Atomic raw block claim (used by concurrency tests / other jobs).

        Creates a claim impression + install receipt; release via ``remove``
        with the returned ``impression_id`` (a 卸版回执 is mandatory to return
        blocks to the common box).
        """
        with self.lock:
            existing = self._find_idem_receipt(idempotency_key)
            if existing and existing["kind"] == "claim":
                imp = self.get_impression(existing["ref_id"])
                return {"receipt": self.get_receipt(existing["receipt_id"]),
                        "impression": imp, "idempotent_replay": True}
            bids = list(dict.fromkeys(bids))
            claim_id = _uid("CLM")
            receipt_id = _uid("RCP")
            self.upsert_catalog(bids)
            self._require_box(bids, impression_id=claim_id, receipt_id=receipt_id)
            seq = self._next_receipt_seq()
            self.conn.execute(
                "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                "ref_id,idempotency_key,payload_json) VALUES(?,?, 'claim',?,"
                "'claim',?,?,?)",
                (receipt_id, seq, _now(), claim_id, idempotency_key,
                 json.dumps({"blocks": bids, "note": note}, ensure_ascii=False)))
            self.conn.execute(
                "INSERT INTO impressions(impression_id,install_id,job_id,page_no,"
                "created_at,status,blocks_json,install_receipt_id,"
                "idempotency_key) VALUES(?,?, 'claim',0,?,'mounted',?,?,?)",
                (claim_id, claim_id, _now(), json.dumps(bids), receipt_id,
                 idempotency_key))
            self._event("claim-install", impression_id=claim_id,
                        receipt_id=receipt_id, detail={"blocks": bids, "seq": seq})
            return {"receipt": self.get_receipt(receipt_id),
                    "impression": self.get_impression(claim_id),
                    "idempotent_replay": False}

    # -- scenario seeding --------------------------------------------------
    def seed_scenario(self, spec: dict) -> dict:
        """Seed catalog and pre-existing pages (mounted or already removed).

        spec::
            {
              "catalog": ["T001", ...] or [{"id": "T001", "glyphs": [...]}],
              "mounted": [{"impression_id":"OLD-1","job_id":"JOB-OLD",
                           "page":1,"blocks":["T001","T002"],
                           "layout": {...optional page dict...}}],
              "removed": [{"impression_id":"OLD-0", ...,
                           "removal_receipt": {"reason": "..."}}]
            }
        """
        with self.lock:
            catalog = []
            for tb in spec.get("catalog", []) or []:
                if isinstance(tb, str):
                    catalog.append(tb)
                elif isinstance(tb, dict):
                    catalog.append(str(tb.get("id") or tb.get("block_id")))
            self.upsert_catalog(catalog)
            created = {"mounted": [], "removed": []}
            for m in spec.get("mounted", []) or []:
                iid = m["impression_id"]
                bids = m.get("blocks", [])
                self.upsert_catalog(bids)
                rid = _uid("RCP")
                seq = self._next_receipt_seq()
                self.conn.execute(
                    "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                    "ref_id,payload_json) VALUES(?,?, 'install',?,'impression',?,?)",
                    (rid, seq, _now(), iid,
                     json.dumps({"seed": True, "blocks": bids}, ensure_ascii=False)))
                self.conn.execute(
                    "INSERT OR REPLACE INTO impressions(impression_id,install_id,job_id,page_no,"
                    "created_at,status,layout_json,blocks_json,"
                    "install_receipt_id) VALUES(?,?,?,?,?,'mounted',?,?,?)",
                    (iid, m.get("install_id", iid), m.get("job_id"),
                     m.get("page", 1), _now(),
                     json.dumps(m.get("layout"), ensure_ascii=False)
                     if m.get("layout") else None,
                     json.dumps(bids), rid))
                for bid in bids:
                    ev = self._event("seed-mount", bid=bid, impression_id=iid,
                                     receipt_id=rid)
                    self.conn.execute(
                        "UPDATE blocks SET state='mounted', impression_id=?, "
                        "updated_seq=? WHERE bid=?", (iid, ev, bid))
                created["mounted"].append(iid)
            for m in spec.get("removed", []) or []:
                iid = m["impression_id"]
                bids = m.get("blocks", [])
                self.upsert_catalog(bids)
                rid_in = _uid("RCP")
                seq_in = self._next_receipt_seq()
                rid_out = _uid("RCP")
                seq_out = self._next_receipt_seq()
                now = _now()
                self.conn.execute(
                    "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                    "ref_id,payload_json) VALUES(?,?, 'install',?,'impression',?,?)",
                    (rid_in, seq_in, now, iid,
                     json.dumps({"seed": True}, ensure_ascii=False)))
                self.conn.execute(
                    "INSERT INTO receipts(receipt_id,seq,kind,created_at,ref_type,"
                    "ref_id,payload_json) VALUES(?,?, 'remove',?,'impression',?,?)",
                    (rid_out, seq_out, now, iid,
                     json.dumps({"seed": True, "blocks_returned": bids,
                                 "reason": (m.get("removal_receipt") or {})
                                 .get("reason", "模拟卸版回执（种子）")},
                                ensure_ascii=False)))
                self.conn.execute(
                    "INSERT OR REPLACE INTO impressions(impression_id,install_id,job_id,page_no,"
                    "created_at,status,layout_json,blocks_json,"
                    "install_receipt_id,removal_receipt_id,removed_at) "
                    "VALUES(?,?,?,?,?,'removed',?,?,?,?,?)",
                    (iid, m.get("install_id", iid), m.get("job_id"),
                     m.get("page", 1), now,
                     json.dumps(m.get("layout"), ensure_ascii=False)
                     if m.get("layout") else None,
                     json.dumps(bids), rid_in, rid_out, now))
                for bid in bids:
                    self._event("seed-remove", bid=bid, impression_id=iid,
                                receipt_id=rid_out)
                    self.conn.execute(
                        "UPDATE blocks SET state='box', impression_id=NULL WHERE bid=?",
                        (bid,))
                created["removed"].append(iid)
            self._event("seed", detail={"catalog": len(catalog), **created})
            return {"ok": True, **created, "catalog_size": len(catalog)}

    def state_snapshot(self) -> dict:
        with self.lock:
            return {
                "blocks": self.block_inventory(),
                "impressions": self.list_impressions(),
                "receipts": self.list_receipts(limit=50),
                "events": self.list_events(limit=50),
                "receipt_seq": self._seq,
            }
