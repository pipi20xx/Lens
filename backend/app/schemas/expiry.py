# -*- coding: utf-8 -*-
"""到期提醒 Pydantic 模型。"""

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

CycleType = Literal["none", "month", "quarter", "year"]


class ExpiryItemBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, description="服务/会员名称")
    site: str = Field("", max_length=255, description="网站或平台")
    expiry_date: date = Field(..., description="到期日")
    cycle: CycleType = Field("none", description="续费周期")
    amount: Optional[float] = Field(None, ge=0, description="金额（可选）")
    remind_days: int = Field(7, ge=0, le=365, description="提前几天提醒")
    note: str = Field("", max_length=500, description="备注")
    enabled: bool = Field(True, description="是否启用提醒")


class ExpiryItemCreate(ExpiryItemBase):
    pass


class ExpiryItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    site: Optional[str] = Field(None, max_length=255)
    expiry_date: Optional[date] = None
    cycle: Optional[CycleType] = None
    amount: Optional[float] = Field(None, ge=0)
    remind_days: Optional[int] = Field(None, ge=0, le=365)
    note: Optional[str] = Field(None, max_length=500)
    enabled: Optional[bool] = None


class ExpiryItemOut(ExpiryItemBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    last_notified_on: Optional[date] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    days_left: Optional[int] = None
    status: str = "ok"
