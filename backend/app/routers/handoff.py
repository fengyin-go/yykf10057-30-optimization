"""隔离交接文件导出端点：打包受理 → 领取前复核 → 领取 → 接班核对 → 补审。

所有写操作在服务层以单事务落盘，并通过业务编号幂等；重发不会增发资格。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services.handoff_package import HandoffError, handoff_package_service

router = APIRouter(prefix="/api/handoff-packages", tags=["隔离交接"])


def run(fn, *args, **kwargs) -> ActionResult:
    try:
        result = fn(*args, **kwargs)
    except HandoffError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return ActionResult(
        ok=result["ok"], message=result["message"],
        entry={key: value for key, value in result.items() if key not in ("ok", "message")},
    )


class PackageRequest(BaseModel):
    scope: str = Field(min_length=1, max_length=100, description="交接范围编号，如 Q41")
    worker: str = Field(min_length=1, max_length=100, description="发起打包的班务人员")
    request_ref: str = Field(min_length=1, max_length=100, description="打包请求业务编号，相同编号重发幂等")


class PickupRequest(BaseModel):
    worker: str = Field(min_length=1, max_length=100, description="接班人员")
    evidence: str = Field(
        default="accepted",
        description="accepted=领取受理时承诺的旧证据；current=领取追加后的最新版正式证据",
    )


class AcceptanceRequest(BaseModel):
    worker: str = Field(min_length=1, max_length=100, description="接班人")


class SupplementRequest(BaseModel):
    bases: list[str] | None = Field(
        default=None, description="指定补审的隔离依据（任务编号或登记编号，如 R12）；缺省补入全部最新依据"
    )
    supplement_ref: str | None = Field(default=None, max_length=100, description="补审请求业务编号，重发幂等")


@router.post("", response_model=ActionResult, status_code=201)
def request_package(payload: PackageRequest) -> ActionResult:
    """受理隔离交接打包请求，签发交接查验回执并固化第一版证据快照。"""
    return run(
        handoff_package_service.request_package,
        payload.scope, payload.worker, payload.request_ref,
    )


@router.get("/{package_id}", response_model=ActionResult)
def get_package(package_id: int) -> ActionResult:
    return run(handoff_package_service.get_package, package_id)


@router.post("/{package_id}/refresh", response_model=ActionResult)
def refresh_package(package_id: int) -> ActionResult:
    """领取前复核新登记的隔离依据；旧包快照不变，仅追加新版本。"""
    return run(handoff_package_service.refresh_package, package_id)


@router.post("/{package_id}/pickup", response_model=ActionResult)
def pickup(package_id: int, payload: PickupRequest) -> ActionResult:
    """接班人实际领取交接文件，答复注明交付的是旧证据还是追加后的正式证据。"""
    return run(handoff_package_service.pickup, package_id, payload.worker, payload.evidence)


@router.post("/{package_id}/acceptance", response_model=ActionResult)
def submit_acceptance(package_id: int, payload: AcceptanceRequest) -> ActionResult:
    """接班人提交核对，签发唯一一份接手资格；重发不增发，只回原资格与证据代次。"""
    return run(handoff_package_service.submit_acceptance, package_id, payload.worker)


@router.get("/{package_id}/document")
def download_document(package_id: int) -> JSONResponse:
    """导出同一份交接文件：留存策略、隔离依据、来源报告、有效异常、接受资格与回执。"""
    try:
        document = handoff_package_service.download_document(package_id)
    except HandoffError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    filename = f"handoff-{document['scope']}-v{document['version']}.json"
    return JSONResponse(
        document,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


supplement_router = APIRouter(prefix="/api/handoff-claims", tags=["隔离交接"])


@supplement_router.post("/{claim_id}/supplements", response_model=ActionResult)
def supplement_review(claim_id: int, payload: SupplementRequest) -> ActionResult:
    """正式接班后凭原交接查验回执办理一轮指定补审。"""
    return run(
        handoff_package_service.supplement_review,
        claim_id, payload.bases, payload.supplement_ref,
    )


# 供路由汇总统一注册
ROUTERS = [router, supplement_router]
