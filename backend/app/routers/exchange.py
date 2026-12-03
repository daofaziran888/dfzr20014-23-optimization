"""退换货一致性接口：可换货余量回执、补发、补签与结案核验。

退货经办（换货登记/补发/回收）与收货仓（补签/核验）通过同一组接口操作同一份余量台账，
写请求携带「请求号」实现幂等：重复提交返回原办理结果，不会重复扣减余量。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.exchange import exchange_service

router = APIRouter(prefix="/api/exchange", tags=["退换货一致性"])


class ExchangePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    waybill_id: str = Field(alias="原运单号", min_length=1)
    original_quantity: int = Field(alias="原票数量", gt=0)
    exchange_quantity: int = Field(alias="换货件数", gt=0)
    request_no: str = Field(alias="请求号", min_length=1)
    reason: str | None = Field(alias="退货原因", default=None)


class ReissuePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    waybill_id: str = Field(alias="原运单号", min_length=1)
    quantity: int = Field(alias="补发件数", gt=0)
    request_no: str = Field(alias="请求号", min_length=1)
    reissue_waybill_no: str | None = Field(alias="补发运单号", default=None)


class ResignPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    waybill_id: str = Field(alias="原运单号", min_length=1)
    quantity: int = Field(alias="补签件数", gt=0)
    request_no: str = Field(alias="请求号", min_length=1)


class RecallPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    waybill_id: str = Field(alias="原运单号", min_length=1)
    quantity: int = Field(alias="回收件数", gt=0)
    request_no: str = Field(alias="请求号", min_length=1)


def _raise_if_failed(result: dict) -> None:
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail={
            "code": result.get("code"),
            "message": result.get("message"),
            "request": result.get("request"),
        })


@router.post("/ledgers", summary="退货经办登记换货并建立可换货余量台账")
def open_ledger(payload: ExchangePayload) -> dict:
    result = exchange_service.open_ledger(
        waybill_id=payload.waybill_id,
        original_quantity=payload.original_quantity,
        exchange_quantity=payload.exchange_quantity,
        request_no=payload.request_no,
        reason=payload.reason or "",
    )
    _raise_if_failed(result)
    return result


@router.post("/reissues", summary="退货经办补发替代货（占用可换货余量）")
def reissue(payload: ReissuePayload) -> dict:
    result = exchange_service.reissue(
        waybill_id=payload.waybill_id,
        quantity=payload.quantity,
        request_no=payload.request_no,
        reissue_waybill_no=payload.reissue_waybill_no,
    )
    _raise_if_failed(result)
    return result


@router.post("/resigns", summary="收货仓补签原货（与补发共用同一份余量）")
def resign(payload: ResignPayload) -> dict:
    result = exchange_service.resign(
        waybill_id=payload.waybill_id,
        quantity=payload.quantity,
        request_no=payload.request_no,
    )
    _raise_if_failed(result)
    return result


@router.post("/recalls", summary="退货经办回收/复核已出库的替代货")
def recall(payload: RecallPayload) -> dict:
    result = exchange_service.recall_replacement(
        waybill_id=payload.waybill_id,
        quantity=payload.quantity,
        request_no=payload.request_no,
    )
    _raise_if_failed(result)
    return result


@router.get("/receipts/{waybill_id}", summary="查询原运单的可换货余量回执")
def receipt(waybill_id: str) -> dict:
    data = exchange_service.get_receipt(waybill_id)
    if data is None:
        raise HTTPException(status_code=404, detail="原运单尚未建立可换货余量台账")
    return data


@router.get("/receipts/{waybill_id}/closure", summary="签收核验来货能否结案")
def closure(waybill_id: str) -> dict:
    return exchange_service.verify_closure(waybill_id)


@router.get("/requests", summary="查询换货请求流水（已生效/已驳回/幂等回放）")
def requests(waybill_id: str | None = None) -> list[dict]:
    return exchange_service.list_requests(waybill_id)


@router.get("/receipts/{waybill_id}/next-capacity", summary="下一次换货最多还能发几件")
def next_capacity(waybill_id: str) -> dict:
    return {
        "原运单号": waybill_id,
        "下一次换货最多可发件数": exchange_service.next_exchange_capacity(waybill_id),
    }
