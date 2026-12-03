"""退换货一致性领域服务。

退货经办与收货仓共用一份「可换货余量回执」处理同一批回货：

- ``exchange`` 模块保存按原运单聚合的余量台账（原票数量、换货额度、
  已补发件数、已补签件数、回收件数、净收件数、待回收/待取消件数）。
- ``exchange_request`` 模块保存每次补发/补签/换货的请求流水，按请求号幂等，
  重复提交同一补签或退货处理不会多扣一次余量，原办理结果仍可查。

所有额度变更都在同一个 ``store.edit`` 写事务（底层 ``BEGIN IMMEDIATE``）内完成，
SQLite 的写锁把并发请求串行化，保证每件回货在余量上只生效一次。
"""
from __future__ import annotations

from typing import Any

from app.store import store

LEDGER_MODULE = "exchange"
JOURNAL_MODULE = "exchange_request"

# 请求流水的业务类型
REQUEST_EXCHANGE = "换货登记"
REQUEST_REISSUE = "补发"
REQUEST_RESIGN = "补签"

# 流水结果
OUTCOME_EFFECTIVE = "已生效"
OUTCOME_REJECTED = "已驳回"
OUTCOME_REPLAY = "幂等回放"


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


class ExchangeService:
    """可换货余量回执：补发与补签在同一份额度上串行生效。"""

    # ── 内部工具 ──────────────────────────────────────────────

    @staticmethod
    def _ledger(db_rows: list[dict[str, Any]], waybill_id: str) -> dict[str, Any] | None:
        return next(
            (row for row in db_rows if str(row.get("原运单号")) == str(waybill_id)),
            None,
        )

    @staticmethod
    def _find_request(rows: list[dict[str, Any]], request_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in rows if str(r.get("请求号")) == str(request_no)),
            None,
        )

    @staticmethod
    def _next_id(rows: list[dict[str, Any]]) -> int:
        return max((_to_int(r.get("id")) for r in rows), default=0) + 1

    def _receipt(self, ledger: dict[str, Any]) -> dict[str, Any]:
        """生成一份可换货余量回执，供退货经办和收货仓核验。"""
        reissued = _to_int(ledger.get("已补发件数"))
        resigned = _to_int(ledger.get("已补签件数"))
        recalled = _to_int(ledger.get("已回收件数"))
        pending = _to_int(ledger.get("待回收件数"))
        allowance = _to_int(ledger.get("换货额度"))
        # 已被顶替、待回收的替代货其额度已释放，不再计入占用。
        used = reissued + resigned - recalled - pending
        return {
            "原运单号": ledger["原运单号"],
            "原票数量": _to_int(ledger.get("原票数量")),
            "换货额度": allowance,
            "已补发件数": reissued,
            "已补签件数": resigned,
            "已回收件数": recalled,
            "已占用余量": used,
            "可换货余量": max(0, allowance - used),
            "净收件数": _to_int(ledger.get("净收件数")),
            "待回收件数": pending,
            "待取消补发票数": _to_int(ledger.get("待取消补发票数")),
            "结案": bool(ledger.get("可结案")),
        }

    def _add_journal(
        self,
        rows: list[dict[str, Any]],
        *,
        request_no: str,
        waybill_id: str,
        request_type: str,
        quantity: int,
        outcome: str,
        detail: str,
        payload: dict[str, Any],
        reissue_waybill_no: str | None = None,
        handoff: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = {
            "id": self._next_id(rows),
            "请求号": request_no,
            "原运单号": str(waybill_id),
            "请求类型": request_type,
            "数量": quantity,
            "处理结果": outcome,
            "说明": detail,
            "补发运单号": reissue_waybill_no,
            "移交退货经办": handoff or None,
            "请求内容": payload,
        }
        rows.append(record)
        return record

    # ── 1. 退货经办：登记/追加换货额度（打开余量台账） ────────

    def open_ledger(
        self,
        *,
        waybill_id: str,
        original_quantity: int,
        exchange_quantity: int,
        request_no: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """处理退货时登记换货：为原运单建立可换货余量台账。

        换货额度累计不得超过原票数量；同一请求号重复提交只回放原台账。
        """
        original_quantity = _to_int(original_quantity)
        exchange_quantity = _to_int(exchange_quantity)
        if original_quantity <= 0:
            return {"ok": False, "code": "INVALID_QUANTITY",
                    "message": "原票数量必须大于0", "receipt": None}
        if exchange_quantity <= 0:
            return {"ok": False, "code": "INVALID_QUANTITY",
                    "message": "换货件数必须大于0", "receipt": None}

        with store.edit(LEDGER_MODULE):
            ledgers = store.rows(LEDGER_MODULE)
            journals = store.rows(JOURNAL_MODULE)
            duplicate = self._find_request(journals, request_no) if request_no else None
            if duplicate is not None:
                ledger = self._ledger(ledgers, waybill_id)
                return {"ok": True, "code": "REPLAY",
                        "message": "该换货登记已生效，回放原办理结果",
                        "receipt": self._receipt(ledger), "request": duplicate}

            ledger = self._ledger(ledgers, waybill_id)
            payload = {
                "原运单号": str(waybill_id), "原票数量": original_quantity,
                "换货件数": exchange_quantity, "退货原因": reason,
            }
            if ledger is None:
                if exchange_quantity > original_quantity:
                    record = self._add_journal(
                        journals, request_no=request_no, waybill_id=waybill_id,
                        request_type=REQUEST_EXCHANGE, quantity=exchange_quantity,
                        outcome=OUTCOME_REJECTED,
                        detail="换货件数超过原票数量，登记驳回", payload=payload,
                    )
                    return {"ok": False, "code": "EXCHANGE_EXCEEDS_ORIGINAL",
                            "message": "换货件数不能超过原票数量",
                            "receipt": None, "request": record}
                ledger = {
                    "id": self._next_id(ledgers),
                    "原运单号": str(waybill_id),
                    "原票数量": original_quantity,
                    "换货额度": exchange_quantity,
                    "已补发件数": 0,
                    "已补签件数": 0,
                    "已回收件数": 0,
                    "净收件数": 0,
                    "待回收件数": 0,
                    "待取消补发票数": 0,
                    "可结案": False,
                }
                ledgers.append(ledger)
                action_detail = f"建立余量台账，换货额度{exchange_quantity}件"
            else:
                if _to_int(ledger.get("原票数量")) != original_quantity:
                    return {"ok": False, "code": "ORIGINAL_QUANTITY_CONFLICT",
                            "message": "原票数量与已登记台账不一致",
                            "receipt": self._receipt(ledger)}
                new_allowance = _to_int(ledger.get("换货额度")) + exchange_quantity
                if new_allowance > original_quantity:
                    record = self._add_journal(
                        journals, request_no=request_no, waybill_id=waybill_id,
                        request_type=REQUEST_EXCHANGE, quantity=exchange_quantity,
                        outcome=OUTCOME_REJECTED,
                        detail="累计换货件数超过原票数量，登记驳回", payload=payload,
                    )
                    return {"ok": False, "code": "EXCHANGE_EXCEEDS_ORIGINAL",
                            "message": "累计换货件数不能超过原票数量",
                            "receipt": self._receipt(ledger), "request": record}
                ledger["换货额度"] = new_allowance
                action_detail = f"追加换货额度{exchange_quantity}件"

            ledger["可结案"] = self._compute_closable(ledger)
            record = self._add_journal(
                journals, request_no=request_no, waybill_id=waybill_id,
                request_type=REQUEST_EXCHANGE, quantity=exchange_quantity,
                outcome=OUTCOME_EFFECTIVE, detail=action_detail, payload=payload,
            )
            return {"ok": True, "code": "EFFECTIVE",
                    "message": "换货登记已生效", "receipt": self._receipt(ledger),
                    "request": record}

    # ── 2. 退货经办：补发（替代货出库） ───────────────────────

    def reissue(
        self,
        *,
        waybill_id: str,
        quantity: int,
        request_no: str,
        reissue_waybill_no: str | None = None,
    ) -> dict[str, Any]:
        """补发替代货：占用可换货余量并出库，每件只生效一次。"""
        quantity = _to_int(quantity)
        if quantity <= 0:
            return {"ok": False, "code": "INVALID_QUANTITY",
                    "message": "补发件数必须大于0", "receipt": None}

        with store.edit(LEDGER_MODULE):
            ledgers = store.rows(LEDGER_MODULE)
            journals = store.rows(JOURNAL_MODULE)
            duplicate = self._find_request(journals, request_no) if request_no else None
            if duplicate is not None:
                ledger = self._ledger(ledgers, waybill_id)
                return {"ok": True, "code": "REPLAY",
                        "message": "该补发指令已生效，回放原办理结果",
                        "receipt": self._receipt(ledger), "request": duplicate}

            ledger = self._ledger(ledgers, waybill_id)
            payload = {"原运单号": str(waybill_id), "补发件数": quantity,
                       "补发运单号": reissue_waybill_no}
            if ledger is None:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type=REQUEST_REISSUE, quantity=quantity,
                    outcome=OUTCOME_REJECTED, detail="原运单尚未登记换货，无可用余量",
                    payload=payload, reissue_waybill_no=reissue_waybill_no,
                )
                return {"ok": False, "code": "LEDGER_NOT_FOUND",
                        "message": "原运单尚未建立可换货余量台账",
                        "receipt": None, "request": record}

            receipt_before = self._receipt(ledger)
            if quantity > receipt_before["可换货余量"]:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type=REQUEST_REISSUE, quantity=quantity,
                    outcome=OUTCOME_REJECTED,
                    detail=(f"可换货余量不足：需要{quantity}件，"
                            f"仅剩{receipt_before['可换货余量']}件"),
                    payload=payload, reissue_waybill_no=reissue_waybill_no,
                )
                return {"ok": False, "code": "INSUFFICIENT_ALLOWANCE",
                        "message": "可换货余量不足，补发驳回",
                        "receipt": receipt_before, "request": record}

            ledger["已补发件数"] = _to_int(ledger.get("已补发件数")) + quantity
            # 替代货出库即构成有效收件，计入净收件数；后续被顶替回收时再退出。
            ledger["净收件数"] = _to_int(ledger.get("净收件数")) + quantity
            if reissue_waybill_no:
                ledger.setdefault("补发运单号", [])
                numbers = ledger["补发运单号"]
                for _ in range(quantity):
                    numbers.append(reissue_waybill_no)
            ledger["可结案"] = self._compute_closable(ledger)
            record = self._add_journal(
                journals, request_no=request_no, waybill_id=waybill_id,
                request_type=REQUEST_REISSUE, quantity=quantity,
                outcome=OUTCOME_EFFECTIVE,
                detail=f"替代货{quantity}件已出库并占用余量，出库后不可改回未出库",
                payload=payload, reissue_waybill_no=reissue_waybill_no,
            )
            return {"ok": True, "code": "EFFECTIVE",
                    "message": "补发已生效", "receipt": self._receipt(ledger),
                    "request": record}

    # ── 3. 收货仓：原货补签 ───────────────────────────────────

    def resign(
        self,
        *,
        waybill_id: str,
        quantity: int,
        request_no: str,
    ) -> dict[str, Any]:
        """仓库补签一件原货：与补发竞争同一份可换货余量。

        - 余量足够：补签生效，占用对应换货额度，原货与替代货不会同时占同一件有效签收。
        - 余量不足但已有替代货出库：补签不占新额度，改为回收/复核冲突的替代货，
          原补发运单保留已出库状态，只生成待回收/待取消移交退货经办。
        - 没有可回收的替代货：驳回，保证净收件数不超过原票数量。
        """
        quantity = _to_int(quantity)
        if quantity <= 0:
            return {"ok": False, "code": "INVALID_QUANTITY",
                    "message": "补签件数必须大于0", "receipt": None}

        with store.edit(LEDGER_MODULE):
            ledgers = store.rows(LEDGER_MODULE)
            journals = store.rows(JOURNAL_MODULE)
            duplicate = self._find_request(journals, request_no) if request_no else None
            if duplicate is not None:
                ledger = self._ledger(ledgers, waybill_id)
                return {"ok": True, "code": "REPLAY",
                        "message": "该补签已生效，回放原办理结果",
                        "receipt": self._receipt(ledger), "request": duplicate}

            ledger = self._ledger(ledgers, waybill_id)
            payload = {"原运单号": str(waybill_id), "补签件数": quantity}
            if ledger is None:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type=REQUEST_RESIGN, quantity=quantity,
                    outcome=OUTCOME_REJECTED, detail="原运单尚未登记换货，无法核验补签",
                    payload=payload,
                )
                return {"ok": False, "code": "LEDGER_NOT_FOUND",
                        "message": "原运单尚未建立可换货余量台账",
                        "receipt": None, "request": record}

            receipt_before = self._receipt(ledger)
            original_qty = _to_int(ledger.get("原票数量"))
            # 仍在有效签收中的替代货（待回收的已退出有效签收，不计入）。
            effective_replacement = (
                receipt_before["已补发件数"]
                - receipt_before["已回收件数"]
                - receipt_before["待回收件数"]
            )

            handoff = None
            if quantity <= receipt_before["可换货余量"]:
                # 原货补签直接占用换货余量，替代货与原货不会重复占用同一件额度。
                free = quantity
                overlap = 0
            else:
                # 余量已被补发占满：用原货补签顶替，冲突的替代货转回收/复核。
                free = receipt_before["可换货余量"]
                overlap = quantity - free

            # 不变量：净收件数 = 顶替后仍有效的替代货 + 原货有效签收。
            # 替代货最多被顶替到 0（待回收替代货不计入），超出部分不能抵消新增原货。
            remaining_replacement = max(0, effective_replacement - overlap)
            projected_net = (
                remaining_replacement
                + receipt_before["已补签件数"] + quantity
            )

            # 已经确认的净收件数最多为原票数量（硬不变量，优先于可回收判定）。
            if projected_net > original_qty:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type=REQUEST_RESIGN, quantity=quantity,
                    outcome=OUTCOME_REJECTED,
                    detail=(f"净收件数将达{projected_net}件，超过原票{original_qty}件，"
                            "补签驳回"),
                    payload=payload,
                )
                return {"ok": False, "code": "NET_CAP_EXCEEDED",
                        "message": "净收件数不能超过原票数量",
                        "receipt": receipt_before, "request": record}

            if overlap and overlap > effective_replacement:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type=REQUEST_RESIGN, quantity=quantity,
                    outcome=OUTCOME_REJECTED,
                    detail=(f"可换货余量仅剩{free}件，"
                            f"且无可回收替代货（需顶替{overlap}件），补签驳回"),
                    payload=payload,
                )
                return {"ok": False, "code": "NO_RECOVERABLE_REPLACEMENT",
                        "message": "余量不足且无已出库替代货可回收，补签驳回",
                        "receipt": receipt_before, "request": record}

            ledger["已补签件数"] = _to_int(ledger.get("已补签件数")) + quantity
            ledger["净收件数"] = projected_net
            if overlap:
                ledger["待回收件数"] = receipt_before["待回收件数"] + overlap
                ledger["待取消补发票数"] = (
                    receipt_before["待取消补发票数"] + overlap
                )
                handoff = {
                    "处置类型": "回收或复核替代货",
                    "件数": overlap,
                    "原因": "原货补签与已出库替代货签收资格冲突",
                    "补发运单状态": "保持已出库，不回改未出库",
                }
                detail = (f"原货{quantity}件补签生效：{free}件占用剩余余量，"
                          f"{overlap}件顶替已出库替代货并移交退货经办回收/复核")
            else:
                detail = f"原货{quantity}件补签生效，占用可换货余量{quantity}件"
            outcome = OUTCOME_EFFECTIVE

            ledger["可结案"] = self._compute_closable(ledger)
            record = self._add_journal(
                journals, request_no=request_no, waybill_id=waybill_id,
                request_type=REQUEST_RESIGN, quantity=quantity,
                outcome=outcome, detail=detail, payload=payload, handoff=handoff,
            )
            return {"ok": True, "code": "EFFECTIVE",
                    "message": "补签已生效", "receipt": self._receipt(ledger),
                    "request": record, "handoff": handoff}

    # ── 4. 替代货回收登记（退货经办后续办理） ─────────────────

    def recall_replacement(self, *, waybill_id: str, quantity: int, request_no: str) -> dict[str, Any]:
        """回收已出库的替代货：释放对应余量并核销待回收件数。

        原补发运单维持已出库，只登记回收结果，不会被改回未出库。
        """
        quantity = _to_int(quantity)
        if quantity <= 0:
            return {"ok": False, "code": "INVALID_QUANTITY",
                    "message": "回收件数必须大于0", "receipt": None}

        with store.edit(LEDGER_MODULE):
            ledgers = store.rows(LEDGER_MODULE)
            journals = store.rows(JOURNAL_MODULE)
            duplicate = self._find_request(journals, request_no) if request_no else None
            if duplicate is not None:
                ledger = self._ledger(ledgers, waybill_id)
                return {"ok": True, "code": "REPLAY",
                        "message": "该回收登记已生效，回放原办理结果",
                        "receipt": self._receipt(ledger), "request": duplicate}

            ledger = self._ledger(ledgers, waybill_id)
            payload = {"原运单号": str(waybill_id), "回收件数": quantity}
            if ledger is None:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type="替代货回收", quantity=quantity,
                    outcome=OUTCOME_REJECTED, detail="原运单尚未登记换货",
                    payload=payload,
                )
                return {"ok": False, "code": "LEDGER_NOT_FOUND",
                        "message": "原运单尚未建立可换货余量台账",
                        "receipt": None, "request": record}

            pending = _to_int(ledger.get("待回收件数"))
            if quantity > pending:
                record = self._add_journal(
                    journals, request_no=request_no, waybill_id=waybill_id,
                    request_type="替代货回收", quantity=quantity,
                    outcome=OUTCOME_REJECTED,
                    detail=f"待回收替代货仅{pending}件，回收{quantity}件驳回",
                    payload=payload,
                )
                return {"ok": False, "code": "RECALL_EXCEEDS_PENDING",
                        "message": "回收件数不能超过待回收件数",
                        "receipt": self._receipt(ledger), "request": record}

            ledger["已回收件数"] = _to_int(ledger.get("已回收件数")) + quantity
            ledger["待回收件数"] = pending - quantity
            ledger["待取消补发票数"] = max(
                0, _to_int(ledger.get("待取消补发票数")) - quantity
            )
            # 回收完成时该替代货已在顶替补签环节退出有效签收，净收件数不再变动。
            ledger["可结案"] = self._compute_closable(ledger)
            record = self._add_journal(
                journals, request_no=request_no, waybill_id=waybill_id,
                request_type="替代货回收", quantity=quantity,
                outcome=OUTCOME_EFFECTIVE,
                detail="替代货回收/复核完成，原补发运单保持已出库",
                payload=payload,
            )
            return {"ok": True, "code": "EFFECTIVE",
                    "message": "替代货回收已生效", "receipt": self._receipt(ledger),
                    "request": record}

    # ── 5. 查询：余量回执、流水与结案核验 ─────────────────────

    @staticmethod
    def _compute_closable(ledger: dict[str, Any]) -> bool:
        """结案条件：换货额度全部被有效处理且没有挂起的回收/取消。"""
        allowance = _to_int(ledger.get("换货额度"))
        reissued = _to_int(ledger.get("已补发件数"))
        resigned = _to_int(ledger.get("已补签件数"))
        recalled = _to_int(ledger.get("已回收件数"))
        pending = _to_int(ledger.get("待回收件数"))
        if pending or _to_int(ledger.get("待取消补发票数")):
            return False
        return (reissued + resigned - recalled) >= allowance

    def get_receipt(self, waybill_id: str) -> dict[str, Any] | None:
        rows = store.rows(LEDGER_MODULE)
        ledger = self._ledger(rows, waybill_id)
        return self._receipt(ledger) if ledger else None

    def verify_closure(self, waybill_id: str) -> dict[str, Any]:
        """签收核验：以可换货余量回执判断来货能否结案。"""
        rows = store.rows(LEDGER_MODULE)
        ledger = self._ledger(rows, waybill_id)
        if ledger is None:
            return {"ok": False, "可结案": False,
                    "message": "原运单尚未建立可换货余量台账", "receipt": None,
                    "移交事项": []}
        receipt = self._receipt(ledger)
        handoffs = [
            r.get("移交退货经办")
            for r in store.rows(JOURNAL_MODULE)
            if str(r.get("原运单号")) == str(waybill_id) and r.get("移交退货经办")
        ]
        can_close = self._compute_closable(ledger)
        ledger["可结案"] = can_close
        reasons = []
        if receipt["待回收件数"] or receipt["待取消补发票数"]:
            reasons.append("存在需退回或取消补发的货件，先交退货经办处理")
        if receipt["可换货余量"] > 0:
            reasons.append(f"仍有{receipt['可换货余量']}件可换货余量未处理")
        if receipt["净收件数"] > receipt["原票数量"]:
            reasons.append("净收件数超过原票数量")
        return {
            "ok": True,
            "可结案": can_close,
            "message": "来货可结案" if can_close else "暂不能结案：" + "；".join(reasons),
            "receipt": receipt,
            "移交事项": handoffs,
        }

    def list_requests(self, waybill_id: str | None = None) -> list[dict[str, Any]]:
        """查询请求流水：哪个请求已生效、哪个被驳回，原办理结果均可查。"""
        rows = store.rows(JOURNAL_MODULE)
        if waybill_id is not None:
            rows = [r for r in rows if str(r.get("原运单号")) == str(waybill_id)]
        return sorted(rows, key=lambda r: _to_int(r.get("id")))

    def next_exchange_capacity(self, waybill_id: str) -> int:
        """下一次换货（补发）最多还能发几件。"""
        receipt = self.get_receipt(waybill_id)
        return receipt["可换货余量"] if receipt else 0


exchange_service = ExchangeService()
