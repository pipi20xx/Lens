# -*- coding: utf-8 -*-
"""到期提醒 API 路由。"""

import calendar
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.expiry import ExpiryItem
from app.schemas.expiry import ExpiryItemCreate, ExpiryItemOut, ExpiryItemUpdate

router = APIRouter()


def _add_months(d: date, months: int) -> date:
    """在日期上加 N 个月，自动处理月末（如 1/31 + 1 月 → 2/28）。"""
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def _next_expiry(d: date, cycle: str) -> date:
    if cycle == "month":
        return _add_months(d, 1)
    if cycle == "quarter":
        return _add_months(d, 3)
    if cycle == "year":
        return _add_months(d, 12)
    return d


def _status_of(days: int) -> str:
    if days < 0:
        return "overdue"
    if days == 0:
        return "today"
    if days <= 30:
        return "soon"
    return "ok"


def _serialize(item: ExpiryItem) -> dict:
    days = (item.expiry_date - date.today()).days
    return {
        "id": item.id,
        "name": item.name,
        "site": item.site or "",
        "expiry_date": item.expiry_date,
        "cycle": item.cycle or "none",
        "amount": item.amount,
        "remind_days": item.remind_days if item.remind_days is not None else 7,
        "note": item.note or "",
        "enabled": bool(item.enabled),
        "last_notified_on": item.last_notified_on,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "days_left": days,
        "status": _status_of(days),
    }


@router.post("/check-now", summary="立即检查并推送到期提醒")
async def check_now():
    from app.services.expiry_reminder_service import ExpiryReminderService

    count = await ExpiryReminderService.check_and_notify()
    return {"notified": count}


@router.get("/", response_model=list[ExpiryItemOut], summary="列出所有到期记录")
async def list_items(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ExpiryItem).order_by(ExpiryItem.expiry_date.asc()))
    return [_serialize(item) for item in result.scalars().all()]


@router.post("/", response_model=ExpiryItemOut, summary="新增到期记录")
async def create_item(payload: ExpiryItemCreate, db: AsyncSession = Depends(get_db)):
    item = ExpiryItem(**payload.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return _serialize(item)


@router.put("/{item_id}", response_model=ExpiryItemOut, summary="更新到期记录")
async def update_item(item_id: int, payload: ExpiryItemUpdate, db: AsyncSession = Depends(get_db)):
    item = await db.get(ExpiryItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="记录不存在")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return _serialize(item)


@router.delete("/{item_id}", summary="删除到期记录")
async def delete_item(item_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(ExpiryItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="记录不存在")
    await db.delete(item)
    await db.commit()
    return {"message": "已删除"}


@router.post("/{item_id}/renew", response_model=ExpiryItemOut, summary="已续费，顺延一个周期")
async def renew_item(item_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(ExpiryItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="记录不存在")
    item.expiry_date = _next_expiry(item.expiry_date, item.cycle or "none")
    item.last_notified_on = None
    await db.commit()
    await db.refresh(item)
    return _serialize(item)
