"""现场服务规则测试：证据对账、承诺预留、使用归属、故障复核与结算闸门。"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from field_service import (  # noqa: E402
    FieldService, PRESENT, MISSING, UNCERTAIN, UNVERIFIED, OUT,
    load_site, process_file,
)

SITE = load_site(ROOT / "inputs" / "site.json")
EVENTS = ROOT / "inputs" / "events.jsonl"


def msg(received, kind, source, data):
    return {"received": received, "kind": kind, "source": source, "data": data}


def fresh():
    return FieldService(SITE)


class ReconcileTest(unittest.TestCase):
    def test_foreign_scan_tag_is_suspected_and_never_deducts_other_layer(self):
        svc = fresh()
        svc.handle(msg(4, "scan", "box",
                       {"layer": "upper", "candidates": ["drill", "bit-a", "clone"], "at": 4}))
        svc.handle(msg(5, "weight", "dock", {"layer": "upper", "grams": 540, "at": 5}))
        # upper 层名册两件全部确认在层
        self.assertEqual(svc.ledgers["drill"].status, PRESENT)
        self.assertEqual(svc.ledgers["bit-a"].status, PRESENT)
        # clone 是相邻 lower 层的标识：只留疑似，不改变 lower 账本，更不被核销
        self.assertEqual(svc.ledgers["clone"].status, UNVERIFIED)
        suspected = svc.physical_snapshot()["suspected_reads"]
        self.assertEqual([s["tool"] for s in suspected], ["clone"])
        self.assertEqual(suspected[0]["read_in_layer"], "upper")

    def test_missed_scan_alone_does_not_imply_missing(self):
        svc = fresh()
        svc.handle(msg(1, "scan", "box", {"layer": "upper", "candidates": ["drill"], "at": 1}))
        # 扫码漏报 bit-a：只有扫码时不得推定灭失
        self.assertEqual(svc.ledgers["bit-a"].status, UNCERTAIN)
        self.assertEqual(svc.ledgers["drill"].status, PRESENT)

    def test_scale_only_with_equal_weight_ambiguity_is_uncertain(self):
        svc = fresh()
        # 只有称重：drill 与 clone 同重（450g），单靠秤无法确认身份
        svc.handle(msg(1, "weight", "dock", {"layer": "upper", "grams": 450, "at": 1}))
        self.assertEqual(svc.ledgers["drill"].status, UNCERTAIN)
        self.assertEqual(svc.ledgers["bit-a"].status, UNCERTAIN)

    def test_weight_delta_plus_scan_confirms_missing_consumable(self):
        svc = fresh()
        svc.handle(msg(4, "scan", "box",
                       {"layer": "upper", "candidates": ["drill", "bit-a", "clone"], "at": 4}))
        svc.handle(msg(5, "weight", "dock", {"layer": "upper", "grams": 540, "at": 5}))
        svc.handle(msg(7, "loan", "dock",
                       {"id": "L1", "layer": "upper", "tools": ["drill", "bit-a"], "at": 7}))
        svc.handle(msg(10, "return", "dock", {"id": "L1", "layer": "upper", "at": 10}))
        svc.handle(msg(11, "scan", "box", {"layer": "upper", "candidates": ["drill"], "at": 11}))
        svc.handle(msg(12, "weight", "dock", {"layer": "upper", "grams": 450, "at": 12}))
        self.assertEqual(svc.ledgers["drill"].status, PRESENT)
        self.assertEqual(svc.ledgers["bit-a"].status, MISSING)
        svc.handle(msg(13, "check", "keeper",
                       {"layer": "upper", "present": ["drill"], "missing": ["bit-a"], "at": 13}))
        # 人工清点与设备证据一致，依据三套齐全
        self.assertEqual(svc.ledgers["bit-a"].status, MISSING)
        self.assertIn("manual", {e.basis for e in svc.ledgers["bit-a"].evidences})

    def test_manual_correction_is_logged_and_kept_separate_from_settlement(self):
        svc = fresh()
        svc.handle(msg(1, "scan", "box", {"layer": "upper", "candidates": ["drill", "bit-a"], "at": 1}))
        svc.handle(msg(2, "weight", "dock", {"layer": "upper", "grams": 540, "at": 2}))
        svc.handle(msg(3, "check", "keeper",
                       {"layer": "upper", "present": ["drill"], "missing": ["bit-a"], "at": 3}))
        corrections = svc.physical_snapshot()["corrections"]
        self.assertTrue(any(c["tool"] == "bit-a" and c["basis"] == "manual"
                            for c in corrections))
        # 人工更正进实物账本；没有任何借用/结算单据，不会凭空生成结算
        self.assertEqual(svc.loans, {})


class PromiseTest(unittest.TestCase):
    def test_later_request_cannot_take_promised_tool_and_keeps_shortage(self):
        svc = fresh()
        r1 = svc.handle(msg(1, "request", "A",
                            {"id": "L1", "needs": ["driver", "small"], "ends": 10}))
        self.assertEqual(r1["plan"]["allocated"],
                         {"driver": "drill", "small": "bit-a"})
        r2 = svc.handle(msg(2, "request", "B",
                            {"id": "L2", "needs": ["driver", "small"], "ends": 20}))
        # 第二组只能在剩余实物里选，拿不到已承诺给 A 的 drill/bit-a
        self.assertEqual(r2["plan"]["allocated"],
                         {"driver": "clone", "small": "bit-b"})
        self.assertEqual(svc.ledgers["drill"].reserved_by, "L1")

        r3 = svc.handle(msg(3, "request", "C",
                            {"id": "L3", "needs": ["driver"], "ends": 30}))
        # 所有 driver 已被承诺，缺口保留而不是抢占
        self.assertEqual(r3["plan"]["shortages"], ["driver"])
        self.assertFalse(r3["plan"]["promise_kept"])
        self.assertEqual(svc.ledgers["drill"].reserved_by, "L1")

    def test_cannot_loan_physically_missing_or_already_out_tool(self):
        svc = fresh()
        svc.ledgers["bit-a"].status = MISSING
        result = svc.handle(msg(1, "loan", "dock",
                                {"id": "X", "layer": "upper", "tools": ["bit-a"], "at": 1}))
        self.assertFalse(result["ok"])
        svc.ledgers["drill"].out_on = "other"
        result = svc.handle(msg(2, "loan", "dock",
                                {"id": "Y", "layer": "upper", "tools": ["drill"], "at": 2}))
        self.assertFalse(result["ok"])
        self.assertIn("承诺不可挤占", result["error"])

    def test_split_layer_loan_records_cross_layer_transfer(self):
        svc = fresh()
        svc.handle(msg(1, "request", "C", {"id": "LC", "needs": ["driver", "small"], "ends": 30}))
        # 把 drill 与备用层 bit-c 组到 upper 借给 C：bit-c 的跨层移动必须留痕
        result = svc.handle(msg(2, "loan", "dock",
                                {"id": "LC", "layer": "upper",
                                 "tools": ["drill", "bit-c"], "at": 2}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["transfers"],
                         [{"tool": "bit-c", "from": "spare", "to": "upper", "at": 2}])
        self.assertEqual(svc.ledgers["bit-c"].current_layer, "upper")

    def test_reorg_refuses_missing_piece(self):
        svc = fresh()
        svc.ledgers["bit-a"].status = MISSING
        result = svc.handle(msg(1, "reorg", "dock",
                                {"at": 1, "moves": [{"tool": "bit-a", "to": "lower"}]}))
        self.assertFalse(result["ok"])


class UsageAndGenerationTest(unittest.TestCase):
    def _loaned(self, svc, loan_id="L1", group="A", start=7, end=None, tools=("drill", "bit-a")):
        svc.handle(msg(1, "request", group,
                       {"id": loan_id, "needs": ["driver", "small"], "ends": 99}))
        svc.handle(msg(2, "scan", "box",
                       {"layer": "upper", "candidates": list(tools), "at": 2}))
        svc.handle(msg(3, "weight", "dock",
                       {"layer": "upper",
                        "grams": sum(SITE.weight(t) for t in tools), "at": 3}))
        svc.handle(msg(start, "loan", "dock",
                       {"id": loan_id, "layer": "upper", "tools": list(tools), "at": start}))
        if end is not None:
            svc.handle(msg(end + 1, "return", "dock",
                           {"id": loan_id, "layer": "upper", "at": end}))

    def test_baseline_difference_is_used_for_window_amount(self):
        svc = fresh()
        svc.handle(msg(0, "baseline_use", "drill", {"generation": 1, "at": 0, "count": 4}))
        self._loaned(svc, end=43)
        svc.handle(msg(30, "use", "drill",
                       {"generation": 1, "seq": 12, "at": 26, "count": 8}))
        usage = svc.window_usage("L1")["drill"]
        self.assertEqual(usage["amount"], 4)  # 8 - 基线 4

    def test_late_report_after_return_still_belongs_to_old_window(self):
        svc = fresh()
        svc.handle(msg(0, "baseline_use", "drill", {"generation": 1, "at": 0, "count": 4}))
        self._loaned(svc, end=43)
        svc.handle(msg(30, "use", "drill",
                       {"generation": 1, "seq": 12, "at": 26, "count": 8}))
        # 会话结束后离线补报：at=40 在旧窗口内，received=58 晚于归还
        svc.handle(msg(58, "use", "drill",
                       {"generation": 1, "seq": 13, "at": 40, "count": 12}))
        reading = svc.generations["drill"][1].readings[-1]
        self.assertTrue(reading.late)
        self.assertEqual(reading.loan_id, "L1")
        self.assertEqual(svc.window_usage("L1")["drill"]["amount"], 8)
        self.assertEqual(svc.window_usage("L1")["drill"]["generations"][0]["late_reports"], 1)

    def test_replaced_logger_resets_baseline_and_old_reading_not_charged_to_new_borrower(self):
        svc = fresh()
        svc.handle(msg(0, "baseline_use", "drill", {"generation": 1, "at": 0, "count": 4}))
        self._loaned(svc, loan_id="L1", group="A", start=7, end=43)
        svc.handle(msg(30, "use", "drill",
                       {"generation": 1, "seq": 12, "at": 26, "count": 8}))
        svc.handle(msg(44, "return", "dock", {"id": "L1", "layer": "upper", "at": 43}))
        svc.handle(msg(50, "replace_logger", "drill", {"generation": 2, "at": 50}))
        # 新一轮从新基线 0 起算
        self._loaned(svc, loan_id="L2", group="C", start=54, end=None)
        svc.handle(msg(58, "use", "drill",
                       {"generation": 1, "seq": 13, "at": 40, "count": 12}))
        svc.handle(msg(65, "use", "drill",
                       {"generation": 2, "seq": 1, "at": 60, "count": 1}))
        # 旧代次补报归 A，不进 C 的窗口
        self.assertEqual(svc.generations["drill"][1].readings[-1].loan_id, "L1")
        self.assertEqual(svc.window_usage("L2")["drill"]["amount"], 1)
        self.assertEqual(svc.window_usage("L1")["drill"]["amount"], 8)

    def test_use_outside_any_window_is_not_charged(self):
        svc = fresh()
        svc.handle(msg(0, "baseline_use", "drill", {"generation": 1, "at": 0, "count": 0}))
        result = svc.handle(msg(5, "use", "drill",
                                {"generation": 1, "seq": 1, "at": 3, "count": 1}))
        self.assertIsNone(svc.generations["drill"][1].readings[0].loan_id)
        self.assertIn("不记给借用人", result["note"])

    def test_non_monotonic_seq_is_rejected_but_service_survives(self):
        svc = fresh()
        svc.handle(msg(1, "baseline_use", "drill", {"generation": 1, "at": 0, "count": 0}))
        svc.handle(msg(2, "use", "drill", {"generation": 1, "seq": 5, "at": 2, "count": 1}))
        bad = svc.handle(msg(3, "use", "drill",
                            {"generation": 1, "seq": 4, "at": 3, "count": 2}))
        self.assertFalse(bad["ok"])
        self.assertEqual(len(svc.generations["drill"][1].readings), 1)
        self.assertTrue(svc.anomalies)


class FaultRoutingTest(unittest.TestCase):
    def test_fault_routes_by_physical_time_not_dock_receipt(self):
        svc = fresh()
        svc.handle(msg(1, "request", "C", {"id": "LC", "needs": ["driver"], "ends": 99}))
        svc.handle(msg(2, "scan", "box", {"layer": "upper", "candidates": ["drill"], "at": 2}))
        svc.handle(msg(3, "weight", "dock", {"layer": "upper", "grams": 450, "at": 3}))
        svc.handle(msg(54, "loan", "dock",
                       {"id": "LC", "layer": "upper", "tools": ["drill"], "at": 54}))
        result = svc.handle(msg(69, "fault", "drill",
                                {"at": 61, "generation": 2, "kind": "stall"}))
        review = svc.reviews[0]
        self.assertEqual(review.loan_id, "LC")       # 物理时刻 61 落在 C 的窗口
        self.assertEqual(review.received, 69)        # 工单到库只留档，不定责任
        self.assertTrue(svc.ledgers["drill"].disabled)
        self.assertEqual(result["loan"], "LC")
        # 复检通过后恢复可借
        svc.handle(msg(70, "return", "dock", {"id": "LC", "layer": "upper", "at": 70}))
        svc.close_review(review.id, "cleared")
        self.assertFalse(svc.ledgers["drill"].disabled)

    def test_fault_without_window_goes_to_keeper(self):
        svc = fresh()
        svc.handle(msg(9, "fault", "drill", {"at": 8, "generation": 1, "kind": "stall"}))
        self.assertIsNone(svc.reviews[0].loan_id)
        self.assertEqual(svc.reviews[0].group, None)


class SettlementTest(unittest.TestCase):
    def test_trace_blocks_loan_a_until_missing_bit_is_found(self):
        svc = process_file(ROOT / "inputs" / "site.json", EVENTS)
        view = svc.settlement("loan-a")
        self.assertFalse(view["signed_off"])
        bit_line = next(line for line in view["lines"] if line["tool"] == "bit-a")
        self.assertEqual(bit_line["state"], "missing")
        self.assertEqual(set(bit_line["bases"]), {"scan", "scale", "manual"})
        self.assertTrue(any("未找回" in b for b in view["blockers"]))

    def test_drill_evidence_freezes_for_old_window_after_reloan(self):
        svc = process_file(ROOT / "inputs" / "site.json", EVENTS)
        view = svc.settlement("loan-a")
        drill_line = next(line for line in view["lines"] if line["tool"] == "drill")
        # drill 已被 loan-c 再借走，但 loan-a 的结算仍以 43s 归还证据为准
        self.assertEqual(drill_line["state"], "returned_confirmed")
        self.assertEqual(svc.ledgers["drill"].out_on, "loan-c")  # 实物账本：当前在外

    def test_partial_return_keeps_unreturned_piece_outstanding(self):
        svc = fresh()
        svc.handle(msg(1, "request", "A", {"id": "LP", "needs": ["driver", "small"], "ends": 99}))
        svc.handle(msg(2, "scan", "box",
                       {"layer": "upper", "candidates": ["drill", "bit-a"], "at": 2}))
        svc.handle(msg(3, "weight", "dock", {"layer": "upper", "grams": 540, "at": 3}))
        svc.handle(msg(7, "loan", "dock",
                       {"id": "LP", "layer": "upper", "tools": ["drill", "bit-a"], "at": 7}))
        svc.handle(msg(20, "return", "dock",
                       {"id": "LP", "layer": "upper", "tools": ["drill"], "at": 20}))
        self.assertIsNone(svc.ledgers["drill"].out_on)
        self.assertEqual(svc.ledgers["bit-a"].out_on, "LP")
        view = svc.settlement("LP")
        self.assertFalse(view["signed_off"])
        states = {line["tool"]: line["state"] for line in view["lines"]}
        self.assertEqual(states["bit-a"], "outstanding")

    def test_consumable_settlement_waits_for_confirmed_evidence(self):
        svc = fresh()
        svc.handle(msg(1, "request", "A",
                       {"id": "LK", "needs": ["small"], "ends": 99,
                        "consumables": ["bit-a"]}))
        svc.handle(msg(2, "scan", "box", {"layer": "upper", "candidates": ["bit-a"], "at": 2}))
        svc.handle(msg(3, "weight", "dock", {"layer": "upper", "grams": 90, "at": 3}))
        svc.handle(msg(7, "loan", "dock",
                       {"id": "LK", "layer": "upper", "tools": ["bit-a"], "at": 7}))
        svc.handle(msg(20, "return", "dock", {"id": "LK", "layer": "upper", "at": 20}))
        # 归还后先到一条与名册短少相容的称重：耗材身份仍未证实，结算闸门保持关闭
        svc.handle(msg(20, "weight", "dock", {"layer": "upper", "grams": 0, "at": 20}))
        blocked = svc.settlement("LK")
        self.assertFalse(blocked["signed_off"])
        self.assertEqual(blocked["consumables"][0]["status"], "pending_verification")
        # 证据补齐后耗材可确认
        svc.handle(msg(21, "scan", "box", {"layer": "upper", "candidates": ["bit-a"], "at": 21}))
        svc.handle(msg(22, "weight", "dock", {"layer": "upper", "grams": 90, "at": 22}))
        done = svc.settlement("LK")
        self.assertEqual(done["consumables"][0]["status"], "confirmed")
        self.assertTrue(done["signed_off"])

    def test_group_report_shows_shortage_and_window_together(self):
        svc = process_file(ROOT / "inputs" / "site.json", EVENTS)
        report = svc.group_report("A")
        self.assertEqual([s["tool"] for s in report["physical_shortages"]], ["bit-a"])
        usage = report["usage_by_window"]
        self.assertEqual([(u["tool"], u["amount"], u["loan"]) for u in usage],
                         [("drill", 8, "loan-a")])
        self.assertFalse(report["all_signed_off"])

    def test_truly_lendable_requires_confirmed_evidence(self):
        svc = process_file(ROOT / "inputs" / "site.json", EVENTS)
        lendable = {row["tool"]: row for row in svc.lendable()}
        # 全部在外/停用/缺失：没有一件可确认再借
        self.assertTrue(all(not row["truly_lendable"] for row in lendable.values()))
        # 构造一个归还确认场景：drill 回来且复检通过后才算真能再借
        svc.handle(msg(80, "return", "dock", {"id": "loan-c", "layer": "upper", "at": 80}))
        svc.close_review("review-1", "cleared")
        svc.handle(msg(81, "scan", "box",
                       {"layer": "upper", "candidates": ["drill"], "at": 81}))
        svc.handle(msg(82, "weight", "dock", {"layer": "upper", "grams": 450, "at": 82}))
        drill = next(row for row in svc.lendable() if row["tool"] == "drill")
        self.assertTrue(drill["truly_lendable"])

    def test_two_ledgers_remain_distinct_after_reloan(self):
        svc = process_file(ROOT / "inputs" / "site.json", EVENTS)
        # 实物账本看当前：drill 在外；结算账本看历史：loan-a 的 drill 已凭证据归还
        self.assertEqual(svc.physical_snapshot()["items"]["drill"]["status"], OUT)
        old = svc.settlement("loan-a")
        self.assertEqual(
            next(l for l in old["lines"] if l["tool"] == "drill")["state"],
            "returned_confirmed")


class CliAndServerTest(unittest.TestCase):
    def test_text_cli_on_trace(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "field_service.py"), str(EVENTS)],
            capture_output=True, text=True, check=True, cwd=ROOT)
        self.assertIn("现场实物账本", run.stdout)
        self.assertIn("bit-a: 实物未找回", run.stdout)
        self.assertIn("review-1", run.stdout)

    def test_json_cli_is_valid_report(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "field_service.py"), str(EVENTS),
             "--format", "json"],
            capture_output=True, text=True, check=True, cwd=ROOT)
        report = json.loads(run.stdout)
        self.assertIn("physical_ledger", report)
        self.assertIn("settlement_ledger", report)
        self.assertFalse(report["settlement_ledger"]["loan-a"]["signed_off"])

    def test_server_accepts_feed_over_socket_and_reports_on_disconnect(self):
        # 端口传 0：由服务绑定后通过 BOUND 行公布实际端口，避免与监听套接字竞争
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "field_service.py"),
             "--port", "0", "--format", "json"],
            cwd=ROOT, stdout=subprocess.PIPE, text=True)
        try:
            bound = proc.stdout.readline().strip()
            self.assertTrue(bound.startswith("BOUND "))
            port = int(bound.split()[1])
            subprocess.run(
                [sys.executable, str(ROOT / "device_feed.py"), str(EVENTS),
                 "--port", str(port)],
                capture_output=True, text=True, check=True, cwd=ROOT, timeout=15)
            report = self._read_json_report(proc)
            self.assertEqual(
                report["settlement_ledger"]["loan-a"]["lines"][1]["state"], "missing")
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    @staticmethod
    def _read_json_report(proc):
        line = proc.stdout.readline()
        while line and not line.startswith("{"):
            line = proc.stdout.readline()
        return json.loads(line)

    def test_server_keeps_state_across_reconnects(self):
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "field_service.py"),
             "--port", "0", "--format", "json"],
            cwd=ROOT, stdout=subprocess.PIPE, text=True)
        try:
            port = int(proc.stdout.readline().strip().split()[1])
            lines = [json.loads(line) for line in EVENTS.read_text(encoding="utf-8").splitlines()]
            split = 10  # 前 10 条与后 10 条分两次连接喂入，模拟离线后恢复联机
            import socket as _socket
            report = None
            for batch in (lines[:split], lines[split:]):
                with _socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
                    for obj in batch:
                        conn.sendall((json.dumps(obj) + "\n").encode("utf-8"))
                report = self._read_json_report(proc)  # 每次断连一份快照
            # 两批消息合流后状态与一次性复放完全一致
            self.assertEqual(len(report["loans"]), 3)
            self.assertEqual(
                report["settlement_ledger"]["loan-a"]["lines"][1]["state"], "missing")
            self.assertEqual(len(report["usage"]), 3)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
