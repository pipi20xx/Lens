# -*- coding: utf-8 -*-
"""到期提醒数据模型。"""

from datetime import datetime

from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String, Text

from app.db.session import Base


class ExpiryItem(Base):
    """一条「服务/会员到期」记录。"""

    __tablename__ = "expiry_items"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False, index=True)
    site = Column(String(255), default="")
    expiry_date = Column(Date, nullable=False, index=True)
    cycle = Column(String(16), default="none")  # none / month / quarter / year
    amount = Column(Float, nullable=True)
    remind_days = Column(Integer, default=7)
    note = Column(Text, default="")
    enabled = Column(Boolean, default=True)
    # 当天已推送标记，避免同一天重复提醒
    last_notified_on = Column(Date, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
