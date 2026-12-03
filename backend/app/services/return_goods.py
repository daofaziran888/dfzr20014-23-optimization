"""回单退回领域服务：收货人退回货物登记，处理退货后标记原运单异常。

退货记录携带「原票数量/换货件数」时，处理退货会在同一套可换货余量台账上
建立换货额度（见 :mod:`app.services.exchange`），退货经办与收货仓随后共用
该余量回执处理补发与补签。重复处理同一条退货记录按稳定请求号幂等回放，
不会多扣一次余量。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReturnGoodsService(BaseModuleService):
    MODULE = "return_goods"
    ENTITY = "退货记录"
    OPERATION_TERM = "处理退货"
    ACTION_HOLD = None
    LIST_FIELDS = ["原运单号", "退货原因", "退货数量", "处理意见", "原票数量",
                   "换货件数", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原运单号", "退货原因", "退货数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"处理退货": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    RETURN_REASONS = {"质量问题", "数量不符", "规格错误", "运输损坏", "其他"}

    @staticmethod
    def _optional_int(values: dict[str, Any], field: str) -> tuple[int | None, str | None]:
        raw = values.get(field)
        if raw is None or str(raw).strip() == "":
            return None, None
        try:
            value = int(raw)
        except (ValueError, TypeError):
            return None, f"{field}必须为有效整数"
        if value <= 0:
            return None, f"{field}必须大于0"
        return value, None

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        reason = str(values.get("退货原因", "")).strip()
        if reason and reason not in self.RETURN_REASONS:
            valid_str = "、".join(sorted(self.RETURN_REASONS))
            return f"退货原因必须为{valid_str}之一"
        try:
            qty = int(values.get("退货数量", 0))
            if qty <= 0:
                return "退货数量必须大于0"
        except (ValueError, TypeError):
            return "退货数量必须为有效整数"

        original_qty, err = self._optional_int(values, "原票数量")
        if err:
            return err
        exchange_qty, err = self._optional_int(values, "换货件数")
        if err:
            return err
        if exchange_qty is not None:
            if exchange_qty > qty:
                return "换货件数不能超过退货数量"
            if original_qty is not None and exchange_qty > original_qty:
                return "换货件数不能超过原票数量"
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        """处理退货后标记原运单异常，并为换货部分建立可换货余量台账。"""
        if action != "处理退货" or entry.get("status") != "已确认":
            return
        waybill_id = str(entry.get("原运单号", ""))
        with store.edit("waybill"):
            waybill_rows = store.rows("waybill")
            for wb in waybill_rows:
                if str(wb.get("id", "")) == waybill_id:
                    wb["abnormal"] = True
                    break

        exchange_qty, _ = self._optional_int(entry, "换货件数")
        original_qty, _ = self._optional_int(entry, "原票数量")
        if not exchange_qty:
            return
        if not original_qty:
            # 未登记原票数量时维持历史行为，仅标记异常，不建立余量台账。
            return

        from app.services.exchange import exchange_service

        # 请求号由退货记录稳定派生：重复处理同一退货只回放原结果，不重复占额度。
        exchange_service.open_ledger(
            waybill_id=waybill_id,
            original_quantity=original_qty,
            exchange_quantity=exchange_qty,
            request_no=f"RETURN-{entry['id']}",
            reason=str(entry.get("退货原因", "")),
        )
