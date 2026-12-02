"""Workshop business orchestration: pure solving plus stateful installation,
removal receipts, old-impression queries and reprint-batch planning.

The key lifecycle rule enforced here:
  * a solve only sees the blocks named in its payload's ``mounted`` list and,
    when ``inventory_source="live"``, the server's current mounted ledger
    (blocks that are in the warehouse but already on a machine are excluded);
  * installation re-checks the ledger atomically and confirms page by page;
  * blocks return to the common box ONLY through a removal receipt;
  * a reprint batch plans against the *currently confirmed* free pool and
    reserves disjoint blocks across its new pages, so its printing order is
    executable without depending on any future/uncertain removal;
  * an old page that must keep its original mount is reprinted from the actual
    installed impression (no block movement, no fake borrowed layout).
"""
from __future__ import annotations

import copy
import time
import uuid
from typing import Any

from . import ConflictError, NoSolution, WorkshopError
from .schema import parse_instance
from .solver import solve as solver_solve
from .store import Store


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class WorkshopService:
    def __init__(self, store: Store | None = None, db_path: str | None = None):
        if store is not None:
            self.store = store
        else:
            import os
            db_path = db_path or os.environ.get(
                "TYPEWORKSHOP_DB", "/workspace/state/workshop.db")
            self.store = Store(db_path)

    # ------------------------------------------------------------------ solve
    def solve(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = self._extract_instance(body)
        inst = parse_instance(raw)
        inventory_source = str(body.get("inventory_source", "payload")).lower()
        if inventory_source in ("live", "workshop", "server"):
            inst.mounted |= self.store.mounted_bids()
        exhaustive = body.get("exhaustive")
        if exhaustive is None and isinstance(body.get("options"), dict):
            exhaustive = body["options"].get("exhaustive")
        plan = solver_solve(
            inst,
            exhaustive=bool(exhaustive) if exhaustive is not None else None,
            time_limit_ms=body.get("time_limit_ms"),
            max_nodes=body.get("max_nodes"))
        sid = self.store.save_plan(raw, plan, source="solve")
        plan["solution_id"] = sid
        return plan

    def exhaust(self, body: dict[str, Any] | None = None,
                raw: dict | None = None) -> dict[str, Any]:
        """Complete brute-force rerun for the small type box (HTTP /exhaust)."""
        if raw is None:
            raw = self._extract_instance(body or {})
        inst = parse_instance(raw)
        from .solver import exhaustive_report
        report = exhaustive_report(inst)
        if report.get("ok"):
            sid = self.store.save_plan(raw, report["plan"], source="exhaustive")
            report["plan"]["solution_id"] = sid
            report["solution_id"] = sid
        return report

    def validate(self, body: dict[str, Any]) -> dict[str, Any]:
        from .layout import validate_plan
        if body.get("solution_id"):
            rec = self.store.get_plan(str(body["solution_id"]))
            if rec is None:
                raise WorkshopError("求解方案不存在", code="SOLUTION_NOT_FOUND")
            inst = parse_instance(rec["instance"])
            plan = body.get("plan") or rec["plan"]
        else:
            raw = self._extract_instance(body)
            inst = parse_instance(raw)
            plan = body.get("plan")
            if plan is None:
                raise WorkshopError("validate 需要 plan 或 solution_id",
                                    code="INVALID_INPUT")
        return validate_plan(inst, plan)

    @staticmethod
    def _extract_instance(body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise WorkshopError("请求体必须是 JSON 对象", code="INVALID_INPUT")
        for key in ("instance", "problem", "input", "spec", "job"):
            v = body.get(key)
            if isinstance(v, dict):
                return v
        # The body itself may be the instance.
        if any(k in body for k in ("plate", "blocks", "text_blocks", "印版",
                                   "文本块", "type_box", "活字盒")):
            return body
        raise WorkshopError(
            "未找到问题实例：请在 JSON 中提供 instance/problem，或直接提交实例对象",
            code="INVALID_INPUT")

    # ---------------------------------------------------------------- install
    def install(self, body: dict[str, Any]) -> dict[str, Any]:
        raw, plan = self._resolve_plan(body)
        page_spec = body.get("page", body.get("pages", "all"))
        page_nos = self._page_numbers(plan, page_spec)
        job_id = body.get("job_id") or body.get("job")
        install_id = body.get("install_id") or _uid("INS")
        idem = body.get("idempotency_key") or body.get("idem_key")
        client = body.get("client")

        receipts, impressions, completed = [], [], []
        conflicts: list[dict] = []
        for pno in page_nos:
            page_key = f"{idem}::p{pno}" if idem and len(page_nos) > 1 else idem
            try:
                res = self.store.install_page(
                    instance=raw, plan=plan, page_no=pno, job_id=job_id,
                    install_id=install_id, idempotency_key=page_key,
                    client=client)
            except ConflictError as e:
                conflicts.extend(e.details.get("conflicts", []))
                break
            receipts.append(res["receipt"])
            impressions.append(res["impression"])
            completed.append(pno)
        if conflicts:
            raise ConflictError(
                "逐页实装时发现字块占用冲突，已确认的页保持实装",
                details={"conflicts": conflicts, "completed_pages": completed,
                        "install_id": install_id,
                        "receipt_ids": [r["receipt_id"] for r in receipts]})
        return {"ok": True, "install_id": install_id, "job_id": job_id,
                "pages_confirmed": completed, "receipts": receipts,
                "impressions": impressions}

    def _resolve_plan(self, body: dict[str, Any]) -> tuple[dict, dict]:
        if body.get("solution_id"):
            rec = self.store.get_plan(str(body["solution_id"]))
            if rec is None:
                raise WorkshopError("求解方案不存在，请先 /solve",
                                    code="SOLUTION_NOT_FOUND")
            raw = rec["instance"]
            plan = body.get("plan") or rec["plan"]
            if isinstance(body.get("instance"), dict):
                raw = body["instance"]
            return raw, plan
        raw = body.get("instance") or body.get("problem")
        plan = body.get("plan") or body.get("solution")
        if not isinstance(raw, dict) or not isinstance(plan, dict):
            raise WorkshopError(
                "install 需要 solution_id，或同时提供 instance 与 plan",
                code="INVALID_INPUT")
        return raw, plan

    @staticmethod
    def _page_numbers(plan: dict, spec: Any) -> list[int]:
        all_pages = sorted(int(p["page"]) for p in plan.get("pages", []))
        if spec is None or spec == "all" or spec == "*":
            return all_pages
        if isinstance(spec, int):
            return [spec]
        if isinstance(spec, list):
            return [int(x) for x in spec]
        if isinstance(spec, str):
            s = spec.strip().lower()
            if s in ("all", "*", "全部"):
                return all_pages
            return [int(s)]
        raise WorkshopError(f"无法解析 page 选择：{spec!r}", code="INVALID_INPUT")

    # ---------------------------------------------------------------- remove
    def remove(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.store.remove(
            impression_id=body.get("impression_id") or body.get("sheet_id"),
            install_id=body.get("install_id"),
            job_id=body.get("job_id"),
            claim_id=body.get("claim_id"),
            idempotency_key=body.get("idempotency_key") or body.get("receipt_key"),
            reason=body.get("reason"))

    # ------------------------------------------------------------ impressions
    def impressions(self, query: dict[str, Any]) -> dict[str, Any]:
        items = self.store.list_impressions(
            status=query.get("status"), job_id=query.get("job_id"),
            include_removed=_as_bool(query.get("include_removed"), True))
        return {"ok": True, "count": len(items), "impressions": items}

    def impression(self, iid: str) -> dict[str, Any]:
        imp = self.store.get_impression(iid)
        if imp is None:
            raise WorkshopError(f"旧印张 {iid} 不存在",
                                code="IMPRESSION_NOT_FOUND")
        return {"ok": True, "impression": imp}

    def receipts(self, query: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "receipts": self.store.list_receipts(
            limit=int(query.get("limit", 200)))}

    def inventory(self) -> dict[str, Any]:
        return {"ok": True, "blocks": self.store.block_inventory(),
                "mounted": sorted(self.store.mounted_bids())}

    def claim(self, body: dict[str, Any]) -> dict[str, Any]:
        bids = body.get("blocks") or body.get("block_ids")
        if not isinstance(bids, list) or not bids:
            raise WorkshopError("claim 需要非空 blocks 列表",
                                code="INVALID_INPUT")
        return {"ok": True, **self.store.claim_blocks(
            [str(b) for b in bids],
            idempotency_key=body.get("idempotency_key"),
            note=body.get("note"))}

    def seed(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.store.seed_scenario(body)

    def reset(self) -> dict[str, Any]:
        self.store.reset()
        return {"ok": True, "reset": True}

    def state(self) -> dict[str, Any]:
        return {"ok": True, **self.store.state_snapshot()}

    # --------------------------------------------------------- reprint batch
    def reprint_batch(self, body: dict[str, Any], *, execute: bool = False
                      ) -> dict[str, Any]:
        requests = body.get("requests") or body.get("batch") or []
        if not isinstance(requests, list) or not requests:
            raise WorkshopError("reprint-batch 需要非空 requests 列表",
                                code="INVALID_INPUT")
        batch_id = body.get("batch_id") or _uid("BATCH")
        idem = body.get("idempotency_key")
        reserved: set[str] = set()
        order: list[dict[str, Any]] = []
        steps: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        free_before = sorted(self.store.mounted_bids())

        for idx, req in enumerate(requests, start=1):
            if not isinstance(req, dict):
                errors.append({"order": idx, "code": "INVALID_INPUT",
                               "reason": "请求项必须是对象"})
                continue
            rid = str(req.get("id") or req.get("request_id") or f"REQ-{idx}")
            imp_id = req.get("impression_id") or req.get("old_impression")
            mode = str(req.get("mode", "auto")).lower()
            retain = _as_bool(req.get("retain_mount"), False) or \
                _as_bool(req.get("urgent"), False) or \
                mode in ("reprint_installed", "keep_mount", "保留原实装")
            imp = self.store.get_impression(str(imp_id)) if imp_id else None

            # Path A: the old page stays mounted -> reprint from the actual
            # installation; never move its blocks.
            if imp_id and imp is not None and imp["status"] == "mounted" and retain:
                step = {
                    "order": idx, "request_id": rid, "kind": "print_installed",
                    "mode": "reprint_installed",
                    "impression_id": imp["impression_id"],
                    "job_id": imp.get("job_id"),
                    "page": imp.get("page_no"),
                    "blocks": imp.get("blocks", []),
                    "install_receipt_id": imp.get("install_receipt_id"),
                    "layout": imp.get("layout"),
                    "reason": "旧页急需再印且保留原实装：按服务器记录的实装直接开印，"
                              "其字块继续上机，不参与任何新页排版",
                    "executable": True,
                }
                order.append({k: step[k] for k in
                              ("order", "request_id", "kind", "impression_id",
                               "blocks")})
                steps.append(step)
                continue

            # Path B: compose a fresh layout from the currently free pool,
            # additionally reserving blocks already allocated to earlier steps
            # of THIS batch (so the order is jointly legal now, no future
            # removal is assumed).
            raw = req.get("instance") or req.get("problem") or req.get("input")
            stored_plan = None
            if raw is None and req.get("solution_id"):
                rec = self.store.get_plan(str(req["solution_id"]))
                if rec:
                    raw, stored_plan = rec["instance"], rec["plan"]
            if raw is None and imp is not None:
                raw = imp.get("instance")
            if not isinstance(raw, dict):
                err = {"order": idx, "request_id": rid,
                       "code": "INVALID_INPUT",
                       "reason": "补印请求缺少 instance/problem/solution_id/"
                                 "impression_id"}
                errors.append(err)
                steps.append({"order": idx, "request_id": rid, "kind": "compose",
                              "ok": False, "error": err})
                continue

            inst = parse_instance(raw)
            inst.mounted |= self.store.mounted_bids() | reserved
            try:
                plan = solver_solve(
                    inst,
                    exhaustive=bool(req.get("exhaustive",
                                            inst.options.get("exhaustive", False))),
                    time_limit_ms=req.get("time_limit_ms"),
                    max_nodes=req.get("max_nodes"))
            except NoSolution as e:
                err = {"order": idx, "request_id": rid, "code": e.code,
                       "reason": str(e), "diagnostics": e.diagnostics}
                errors.append(err)
                steps.append({"order": idx, "request_id": rid, "kind": "compose",
                              "ok": False, "error": err})
                continue

            sid = self.store.save_plan(raw, plan, source="reprint-batch")
            plan["solution_id"] = sid
            used = list(plan["inventory"]["used_blocks"])
            overlap = sorted(reserved & set(used))
            if overlap:  # defensive; the mounted merge should prevent this
                err = {"order": idx, "request_id": rid,
                       "code": "BATCH_BLOCK_CONFLICT",
                       "reason": f"与本批先前步骤争用字块：{overlap}"}
                errors.append(err)
                continue
            reserved.update(used)
            step = {
                "order": idx, "request_id": rid, "kind": "compose",
                "mode": "recompose", "solution_id": sid,
                "pages": plan["objective"]["pages"],
                "non_preferred_glyphs": plan["objective"][
                    "non_preferred_glyphs"],
                "blocks": used,
                "plan": plan,
                "reason": "使用当前公用盒（含已卸旧页凭回执归还的字块）新排；"
                          "未依赖任何尚未发生的卸版",
                "executable": True,
            }
            steps.append(step)
            order.append({"order": idx, "request_id": rid, "kind": "compose",
                          "solution_id": sid, "pages": step["pages"],
                          "blocks": used})

        feasible = not errors
        result: dict[str, Any] = {
            "ok": feasible,
            "batch_id": batch_id,
            "idempotency_key": idem,
            "feasible": feasible,
            "print_order": order,
            "steps": [_public_step(s) for s in steps],
            "errors": errors,
            "block_pool": {
                "currently_mounted": free_before,
                "reserved_by_batch": sorted(reserved),
                "free_after_planning": sorted(
                    b["bid"] for b in self.store.block_inventory()
                    if b["state"] == "box" and b["bid"] not in reserved),
            },
            "note": "开印次序即 print_order；新页所需字块在规划时已全部处于公用盒"
                    "且批内互不重复。保留原实装的旧页按实装加印，不移动字块。",
        }

        if execute and feasible:
            exec_results = []
            for s in steps:
                if s["kind"] == "print_installed":
                    self.store.record_event(
                        "reprint", impression_id=s["impression_id"],
                        detail={"batch_id": batch_id,
                                "request_id": s["request_id"],
                                "mode": "reprint_installed"})
                    exec_results.append({"request_id": s["request_id"],
                                        "action": "print_from_mount",
                                        "impression_id": s["impression_id"],
                                        "ok": True})
                else:
                    try:
                        inst_res = self.install({
                            "solution_id": s["solution_id"],
                            "page": "all",
                            "job_id": batch_id,
                            "idempotency_key":
                                f"{idem or batch_id}:{s['request_id']}",
                            "client": "reprint-batch"})
                        exec_results.append({"request_id": s["request_id"],
                                             "action": "install_pages",
                                             "ok": True,
                                             "pages_confirmed":
                                                 inst_res["pages_confirmed"],
                                             "receipt_ids":
                                                 [r["receipt_id"]
                                                  for r in inst_res["receipts"]]})
                    except ConflictError as e:
                        exec_results.append({"request_id": s["request_id"],
                                             "action": "install_pages",
                                             "ok": False,
                                             "code": e.code,
                                             "conflicts":
                                                 e.details.get("conflicts")})
                        result["ok"] = False
            result["execution"] = exec_results
        return result


def _public_step(s: dict) -> dict:
    """Strip the full inline plan from batch step summaries (kept via sid)."""
    out = {k: v for k, v in s.items() if k != "plan"}
    return out


def _as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in {"true", "1", "yes", "y", "是", "真"}
