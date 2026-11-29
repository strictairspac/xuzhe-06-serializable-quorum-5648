from fastapi import APIRouter, Depends, HTTPException, Query

from src.constants import HANDOFF_PAGE_SIZE
from src.repositories.handoff import (
    HandoffError, create_package, download_page, find_package, list_packages,
)
from src.schemas.jobs import HandoffCreate
from src.security.access import Actor, actor, can_write


router = APIRouter(prefix="/api/handoffs", tags=["handoffs"])


def _raise(error: HandoffError):
    raise HTTPException(
        error.status_code,
        {"message": error.message, "issues": error.details} if error.details else error.message,
    )


@router.get("", dependencies=[Depends(actor)])
def index(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return {"items": list_packages(limit, offset), "limit": limit, "offset": offset}


@router.post("", status_code=201)
def create(body: HandoffCreate, current: Actor = Depends(can_write)):
    try:
        return create_package(body.label, current.email)
    except HandoffError as error:
        _raise(error)


@router.get("/{package_ref}", dependencies=[Depends(actor)])
def detail(package_ref: str):
    package = find_package(package_ref)
    if package is None:
        raise HTTPException(404, "Handoff package not found")
    return package


@router.get("/{package_ref}/entries")
def entries(
    package_ref: str,
    current: Actor = Depends(actor),
    offset: int = Query(0, ge=0),
    limit: int = Query(HANDOFF_PAGE_SIZE, ge=1, le=HANDOFF_PAGE_SIZE),
):
    """
    按批下载。offset 即断点游标：中断后凭原包编号 + 上次 next_offset 续领。
    重试同一 (包, offset) 内容与顺序完全一致；has_more=false 表示整包领完。
    """
    package = find_package(package_ref)
    if package is None:
        raise HTTPException(404, "Handoff package not found")
    try:
        return download_page(package["id"], offset, limit, actor=current.email)
    except HandoffError as error:
        _raise(error)
