"""退换货一致性测试。

覆盖题目全部规则：
- 可换货余量回执驱动补发/补签，原货与替代货不能同时占同一件有效签收；
- 净收件数不超过原票数量；
- 已出库补发只能回收/复核，补发运单不回改未出库；
- 重复提交同一补签/退货处理幂等，不多扣余量，原结果可查；
- 多线程并发下每件回货只生效一次；
- 签收按余量回执核验结案，冲突货件移交退货经办；
- 退货处理联动建立余量台账。
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
import unittest


class ExchangeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        from contextlib import closing
        import json
        from app.seed import SEED_ROWS
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        from app.services.exchange import ExchangeService
        self.svc = ExchangeService()
        self.wb = "WB-10"

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    def _open(self, exchange_qty=3, original_qty=10, request_no="REQ-EX-1"):
        return self.svc.open_ledger(
            waybill_id=self.wb, original_quantity=original_qty,
            exchange_quantity=exchange_qty, request_no=request_no,
            reason="运输损坏",
        )


class TestExchangeLedger(ExchangeTestBase):
    def test_open_ledger_receipt(self):
        result = self._open()
        self.assertTrue(result["ok"])
        receipt = result["receipt"]
        self.assertEqual(receipt["原票数量"], 10)
        self.assertEqual(receipt["换货额度"], 3)
        self.assertEqual(receipt["可换货余量"], 3)
        self.assertEqual(receipt["净收件数"], 0)
        self.assertFalse(receipt["结案"])

    def test_exchange_cannot_exceed_original_quantity(self):
        result = self._open(exchange_qty=11)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "EXCHANGE_EXCEEDS_ORIGINAL")
        # 被驳回的请求也留痕，原办理结果可查。
        journals = self.svc.list_requests(self.wb)
        self.assertEqual(journals[0]["处理结果"], "已驳回")
        self.assertIsNone(self.svc.get_receipt(self.wb))

    def test_append_ledger_accumulates_but_caps_at_original(self):
        first = self._open(exchange_qty=2, request_no="A")
        self.assertTrue(first["ok"])
        ok = self.svc.open_ledger(
            waybill_id=self.wb, original_quantity=10, exchange_quantity=1,
            request_no="B")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["receipt"]["换货额度"], 3)
        overflow = self.svc.open_ledger(
            waybill_id=self.wb, original_quantity=10, exchange_quantity=8,
            request_no="C")
        self.assertFalse(overflow["ok"])
        self.assertEqual(overflow["code"], "EXCHANGE_EXCEEDS_ORIGINAL")

    def test_original_quantity_conflict_rejected(self):
        self._open()
        conflict = self.svc.open_ledger(
            waybill_id=self.wb, original_quantity=9, exchange_quantity=1,
            request_no="X")
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "ORIGINAL_QUANTITY_CONFLICT")

    def test_duplicate_exchange_request_replays_without_double_allowance(self):
        first = self._open(request_no="DUP")
        replay = self._open(request_no="DUP")
        self.assertTrue(replay["ok"])
        self.assertEqual(replay["code"], "REPLAY")
        self.assertEqual(first["receipt"]["换货额度"], replay["receipt"]["换货额度"])
        self.assertEqual(replay["receipt"]["换货额度"], 3)
        journals = self.svc.list_requests(self.wb)
        self.assertEqual(len(journals), 1)


class TestReissueAndResign(ExchangeTestBase):
    def test_reissue_consumes_allowance_and_cannot_revert(self):
        from app.store import store
        self._open()
        result = self.svc.reissue(
            waybill_id=self.wb, quantity=2, request_no="RE-1",
            reissue_waybill_no="REPL-WB-1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["receipt"]["已补发件数"], 2)
        self.assertEqual(result["receipt"]["可换货余量"], 1)
        ledger = self.svc._ledger(store.rows("exchange"), self.wb)
        self.assertEqual(ledger["补发运单号"], ["REPL-WB-1", "REPL-WB-1"])

    def test_reissue_over_allowance_rejected(self):
        self._open()
        blocked = self.svc.reissue(
            waybill_id=self.wb, quantity=4, request_no="RE-BIG")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "INSUFFICIENT_ALLOWANCE")
        self.assertEqual(blocked["receipt"]["可换货余量"], 3)

    def test_reissue_replay_does_not_double_ship(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=2, request_no="RE-DUP",
                         reissue_waybill_no="REPL-WB-2")
        replay = self.svc.reissue(
            waybill_id=self.wb, quantity=2, request_no="RE-DUP",
            reissue_waybill_no="REPL-WB-2")
        self.assertEqual(replay["code"], "REPLAY")
        self.assertEqual(replay["receipt"]["已补发件数"], 2)
        self.assertEqual(len(self.svc.list_requests(self.wb)), 2)

    def test_resign_takes_allowance_when_free(self):
        self._open()
        result = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="RS-1")
        self.assertTrue(result["ok"])
        receipt = result["receipt"]
        self.assertEqual(receipt["已补签件数"], 1)
        self.assertEqual(receipt["净收件数"], 1)
        # 补签占掉一件换货额度后，下一次换货最多还能发 2 件。
        self.assertEqual(self.svc.next_exchange_capacity(self.wb), 2)

    def test_duplicate_resign_replays_without_double_deduction(self):
        self._open()
        first = self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-DUP")
        replay = self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-DUP")
        self.assertEqual(replay["code"], "REPLAY")
        self.assertEqual(first["receipt"], replay["receipt"])
        self.assertEqual(replay["receipt"]["已补签件数"], 1)
        self.assertEqual(len(self.svc.list_requests(self.wb)), 2)

    def test_concurrent_reissue_and_resign_each_unit_effective_once(self):
        """题面场景：3 件替换安排与 1 件原货补签同时操作，总额度 3 件。

        写事务由 SQLite ``BEGIN IMMEDIATE`` 串行化，无论请求如何交错，
        已占用余量都恰好等于换货额度 3，每件回货在余量上只生效一次，
        净收件数不超过原票数量；被顶替的替代货走待回收移交，不产生双重占用。
        """
        self._open()
        outcomes: list[dict] = []
        barrier = threading.Barrier(4)

        def worker(call):
            barrier.wait()
            outcomes.append(call())

        threads = [
            threading.Thread(target=worker, args=(
                lambda: self.svc.reissue(waybill_id=self.wb, quantity=1,
                                         request_no="CONC-R1",
                                         reissue_waybill_no="C-R1"),)),
            threading.Thread(target=worker, args=(
                lambda: self.svc.reissue(waybill_id=self.wb, quantity=1,
                                         request_no="CONC-R2",
                                         reissue_waybill_no="C-R2"),)),
            threading.Thread(target=worker, args=(
                lambda: self.svc.reissue(waybill_id=self.wb, quantity=1,
                                         request_no="CONC-R3",
                                         reissue_waybill_no="C-R3"),)),
            threading.Thread(target=worker, args=(
                lambda: self.svc.resign(waybill_id=self.wb, quantity=1,
                                        request_no="CONC-S1"),)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 核心不变量：任何交错结果下，占用余量恰好 3，绝不可能超过换货额度。
        receipt = self.svc.get_receipt(self.wb)
        self.assertEqual(receipt["已占用余量"], 3)
        self.assertEqual(receipt["可换货余量"], 0)
        self.assertLessEqual(receipt["净收件数"], receipt["原票数量"])
        # 下一次换货已无额度可发。
        self.assertEqual(self.svc.next_exchange_capacity(self.wb), 0)

        # 若补签抢到余量则其占用 1 件，3 个补发中仅 2 个有额度、另 1 个被驳回，
        # 全程无待回收；若补发先占满则补签顶替 1 件替代货，产生 1 件待回收移交。
        conc_ids = {"CONC-R1", "CONC-R2", "CONC-R3", "CONC-S1"}
        journals = [j for j in self.svc.list_requests(self.wb)
                    if j["请求号"] in conc_ids]
        self.assertEqual(len(journals), 4)
        if receipt["待回收件数"]:
            self.assertEqual(receipt["待回收件数"], 1)
            handoffs = [j["移交退货经办"] for j in journals
                        if j.get("移交退货经办")]
            self.assertEqual(len(handoffs), 1)
            self.assertEqual(handoffs[0]["件数"], 1)
        else:
            # 补签占 1 件 + 补发占 2 件 = 3 件生效，第 3 个补发因余量不足驳回。
            self.assertEqual(
                sum(1 for j in journals if j["处理结果"] == "已生效"), 3)
            self.assertEqual(
                sum(1 for j in journals if j["处理结果"] == "已驳回"), 1)

        # 再跑一轮相同请求号：全部幂等回放，余量不变。
        replay = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="CONC-S1")
        self.assertEqual(replay["code"], "REPLAY")
        self.assertEqual(self.svc.get_receipt(self.wb)["已占用余量"], 3)

    def test_resign_after_full_reissue_moves_replacement_to_recall(self):
        """补发已出库后补签：冲突替代货转回收/复核，补发运单保持已出库。"""
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=3, request_no="RE-FULL",
                         reissue_waybill_no="REPL-FULL")
        result = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="RS-LATE")
        self.assertTrue(result["ok"])
        receipt = result["receipt"]
        self.assertEqual(receipt["已补签件数"], 1)
        # 净收件数维持 3：1 件替代货被原货顶替退出，另 2 件替代货仍有效。
        self.assertEqual(receipt["净收件数"], 3)
        self.assertEqual(receipt["待回收件数"], 1)
        self.assertEqual(receipt["待取消补发票数"], 1)
        handoff = result["handoff"]
        self.assertEqual(handoff["件数"], 1)
        self.assertEqual(handoff["补发运单状态"], "保持已出库，不回改未出库")
        # 已补发件数不回退，原补发运单不能被改成未出库。
        self.assertEqual(receipt["已补发件数"], 3)

    def test_recall_releases_allowance_and_keeps_waybill_shipped(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=3, request_no="RE-RC",
                         reissue_waybill_no="REPL-RC")
        self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-RC")
        recall = self.svc.recall_replacement(
            waybill_id=self.wb, quantity=1, request_no="RC-1")
        self.assertTrue(recall["ok"])
        receipt = recall["receipt"]
        self.assertEqual(receipt["已回收件数"], 1)
        self.assertEqual(receipt["待回收件数"], 0)
        self.assertEqual(receipt["待取消补发票数"], 0)
        # 已占用余量 = 补发3 + 补签1 - 回收1 = 3，恰好等于换货额度。
        self.assertEqual(receipt["已占用余量"], 3)
        self.assertEqual(receipt["可换货余量"], 0)
        # 原补发运单仍是已出库的 3 件，未被改回未出库。
        self.assertEqual(receipt["已补发件数"], 3)

    def test_recall_replay_is_idempotent(self):
        # 先把余量用补发占满，补签才能整体顶替出等额待回收替代货。
        self._open(exchange_qty=2, original_qty=10)
        self.svc.reissue(waybill_id=self.wb, quantity=2, request_no="RE-RR",
                         reissue_waybill_no="REPL-RR")
        self.svc.resign(waybill_id=self.wb, quantity=2, request_no="RS-RR")
        first = self.svc.recall_replacement(
            waybill_id=self.wb, quantity=2, request_no="RC-DUP")
        self.assertTrue(first["ok"])
        self.assertEqual(first["receipt"]["已回收件数"], 2)
        replay = self.svc.recall_replacement(
            waybill_id=self.wb, quantity=2, request_no="RC-DUP")
        self.assertEqual(replay["code"], "REPLAY")
        self.assertEqual(replay["receipt"]["已回收件数"], 2)

    def test_recall_more_than_pending_rejected(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=1, request_no="RE-X",
                         reissue_waybill_no="REPL-X")
        self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-X")
        blocked = self.svc.recall_replacement(
            waybill_id=self.wb, quantity=2, request_no="RC-X")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "RECALL_EXCEEDS_PENDING")

    def test_resign_without_recoverable_replacement_rejected(self):
        # 换货额度全部被原货补签占用、没有任何替代货出库时，再补签无件可顶替。
        self._open(exchange_qty=2, original_qty=10)
        self.assertTrue(self.svc.resign(
            waybill_id=self.wb, quantity=2, request_no="RS-FREE")["ok"])
        blocked = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="RS-NOSTOCK")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "NO_RECOVERABLE_REPLACEMENT")
        self.assertEqual(self.svc.get_receipt(self.wb)["已补签件数"], 2)

    def test_net_received_never_exceeds_original_quantity(self):
        # 原票 2 件全部换货，2 件替代货已出库（净收件数 2，已达原票上限）。
        self.assertTrue(self._open(exchange_qty=2, original_qty=2)["ok"])
        reissue = self.svc.reissue(
            waybill_id=self.wb, quantity=2, request_no="NC-RE",
            reissue_waybill_no="NC-R")
        self.assertTrue(reissue["ok"])
        self.assertEqual(reissue["receipt"]["净收件数"], 2)
        # 补签 3 件原货：2 件顶替替代货后仍多出 1 件有效签收，净收件数将达 3，触顶驳回。
        overflow = self.svc.resign(
            waybill_id=self.wb, quantity=3, request_no="NC-RS-OVER")
        self.assertFalse(overflow["ok"])
        self.assertEqual(overflow["code"], "NET_CAP_EXCEEDED")
        self.assertEqual(self.svc.get_receipt(self.wb)["净收件数"], 2)

        # 触顶驳回不改变台账：仍有 2 件有效替代货，补签 1 件可正常顶替，净收件不超原票。
        replaced_one = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="NC-RS-NORECOVER")
        self.assertTrue(replaced_one["ok"])
        self.assertEqual(replaced_one["receipt"]["净收件数"], 2)
        self.assertEqual(replaced_one["receipt"]["待回收件数"], 1)
        self.assertLessEqual(
            replaced_one["receipt"]["净收件数"],
            replaced_one["receipt"]["原票数量"])

        # 顶替回收场景：原票 2 件、2 件替代货已出库（净收件数 2），
        # 补签 1 件原货顶替 1 件替代货，净收件数维持 2，不突破原票数量。
        wb2 = "WB-NC2"
        self.assertTrue(self.svc.open_ledger(
            waybill_id=wb2, original_quantity=2, exchange_quantity=2,
            request_no="NC-2")["ok"])
        self.assertTrue(self.svc.reissue(
            waybill_id=wb2, quantity=2, request_no="NC2-RE",
            reissue_waybill_no="NC2-R")["ok"])
        replaced = self.svc.resign(
            waybill_id=wb2, quantity=1, request_no="NC2-RS")
        self.assertTrue(replaced["ok"])
        self.assertEqual(replaced["receipt"]["净收件数"], 2)
        self.assertLessEqual(
            replaced["receipt"]["净收件数"], replaced["receipt"]["原票数量"])


class TestClosureVerification(ExchangeTestBase):
    def test_not_closable_while_allowance_remains(self):
        self._open()
        verdict = self.svc.verify_closure(self.wb)
        self.assertFalse(verdict["可结案"])
        self.assertIn("可换货余量", verdict["message"])

    def test_not_closable_while_handoff_pending(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=3, request_no="RE-C",
                         reissue_waybill_no="REPL-C")
        self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-C")
        verdict = self.svc.verify_closure(self.wb)
        self.assertFalse(verdict["可结案"])
        self.assertEqual(len(verdict["移交事项"]), 1)
        self.assertIn("退回或取消补发", verdict["message"])

    def test_closable_after_full_reissue(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=3, request_no="RE-DONE",
                         reissue_waybill_no="REPL-DONE")
        verdict = self.svc.verify_closure(self.wb)
        self.assertTrue(verdict["可结案"])
        self.assertTrue(verdict["receipt"]["结案"])

    def test_closable_after_resign_and_recall(self):
        self._open()
        self.svc.reissue(waybill_id=self.wb, quantity=3, request_no="RE-MIX",
                         reissue_waybill_no="REPL-MIX")
        self.svc.resign(waybill_id=self.wb, quantity=1, request_no="RS-MIX")
        self.svc.recall_replacement(
            waybill_id=self.wb, quantity=1, request_no="RC-MIX")
        verdict = self.svc.verify_closure(self.wb)
        self.assertTrue(verdict["可结案"])
        self.assertEqual(verdict["receipt"]["可换货余量"], 0)

    def test_unknown_waybill_closure(self):
        verdict = self.svc.verify_closure("NO-SUCH-WB")
        self.assertFalse(verdict["可结案"])
        self.assertFalse(verdict["ok"])


class TestReturnGoodsIntegration(ExchangeTestBase):
    def _waybill(self):
        from app.services.waybill import WaybillService
        wb, _ = WaybillService().create_entry({
            "调度单号": "D-EX-1", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        return wb

    def test_processing_return_opens_exchange_ledger(self):
        from app.services.return_goods import ReturnGoodsService
        from app.store import store
        wb = self._waybill()
        ret, missing = ReturnGoodsService().create_entry({
            "原运单号": str(wb["id"]), "退货原因": "运输损坏", "退货数量": 3,
            "原票数量": 10, "换货件数": 3,
        })
        self.assertEqual(missing, [])
        ReturnGoodsService().run_action(ret["id"], "处理退货")
        # 原运单仍按历史规则标记异常。
        self.assertTrue(store.find("waybill", wb["id"])["abnormal"])
        receipt = self.svc.get_receipt(str(wb["id"]))
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["换货额度"], 3)
        self.assertEqual(receipt["可换货余量"], 3)

    def test_reprocessing_return_is_idempotent_on_allowance(self):
        from app.services.return_goods import ReturnGoodsService
        wb = self._waybill()
        ret, _ = ReturnGoodsService().create_entry({
            "原运单号": str(wb["id"]), "退货原因": "质量问题", "退货数量": 3,
            "原票数量": 10, "换货件数": 3,
        })
        ReturnGoodsService().run_action(ret["id"], "处理退货")
        # 再次触发同一退货的跨模块处理（模拟重复提交），额度不重复增加。
        ReturnGoodsService()._cross_module_side_effect(
            ReturnGoodsService().get_entry(ret["id"]), "处理退货")
        receipt = self.svc.get_receipt(str(wb["id"]))
        self.assertEqual(receipt["换货额度"], 3)
        journals = self.svc.list_requests(str(wb["id"]))
        self.assertEqual(len(journals), 1)

    def test_return_without_exchange_fields_keeps_legacy_behavior(self):
        from app.services.return_goods import ReturnGoodsService
        from app.store import store
        wb = self._waybill()
        ret, _ = ReturnGoodsService().create_entry({
            "原运单号": str(wb["id"]), "退货原因": "质量问题", "退货数量": 3,
        })
        ReturnGoodsService().run_action(ret["id"], "处理退货")
        self.assertTrue(store.find("waybill", wb["id"])["abnormal"])
        self.assertIsNone(self.svc.get_receipt(str(wb["id"])))

    def test_exchange_quantity_validation(self):
        from app.services.return_goods import ReturnGoodsService
        wb = self._waybill()
        _, missing = ReturnGoodsService().create_entry({
            "原运单号": str(wb["id"]), "退货原因": "质量问题", "退货数量": 2,
            "原票数量": 10, "换货件数": 3,
        })
        self.assertTrue(any("换货件数不能超过退货数量" in m for m in missing))


class TestScenarioNarrative(ExchangeTestBase):
    """题面完整叙事：原票 10 件，3 件换货，1 件原货补签与补发同时到达。"""

    def test_which_request_took_effect_and_remaining_capacity(self):
        # 退货经办先建立 10 件原票、3 件换货的余量台账。
        self.assertTrue(self._open(exchange_qty=3, original_qty=10)["ok"])

        # 仓库补签 1 件原货先生效。
        resign = self.svc.resign(
            waybill_id=self.wb, quantity=1, request_no="SCENE-RS-1")
        self.assertTrue(resign["ok"])

        # 补发指令同时送到：3 件替代货中只有 2 件还有余量，第 3 件冲突被驳回。
        r1 = self.svc.reissue(waybill_id=self.wb, quantity=1,
                              request_no="SCENE-RE-1", reissue_waybill_no="R-1")
        r2 = self.svc.reissue(waybill_id=self.wb, quantity=1,
                              request_no="SCENE-RE-2", reissue_waybill_no="R-2")
        r3 = self.svc.reissue(waybill_id=self.wb, quantity=1,
                              request_no="SCENE-RE-3", reissue_waybill_no="R-3")
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["code"], "INSUFFICIENT_ALLOWANCE")

        # 查哪个请求已生效。
        effective = [j["请求号"] for j in self.svc.list_requests(self.wb)
                     if j["处理结果"] == "已生效"]
        self.assertIn("SCENE-RS-1", effective)
        self.assertIn("SCENE-RE-1", effective)
        self.assertIn("SCENE-RE-2", effective)

        # 下一次换货最多还能发 0 件（3 件额度：1 补签 + 2 补发占满）。
        self.assertEqual(self.svc.next_exchange_capacity(self.wb), 0)
        receipt = self.svc.get_receipt(self.wb)
        self.assertEqual(receipt["已占用余量"], 3)
        # 净收件数 = 2 件已出库替代货 + 1 件原货补签，且不超过原票 10 件。
        self.assertEqual(receipt["净收件数"], 3)
        self.assertLessEqual(receipt["净收件数"], receipt["原票数量"])


if __name__ == "__main__":
    unittest.main()
