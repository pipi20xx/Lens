# -*- coding: utf-8 -*-
"""到期提醒定时巡检服务。

每天扫描一次「启用提醒」的到期记录，凡是已进入 remind_days 提醒窗口
（含已过期）且当天尚未提醒过的，统一通过现有通知通道（Telegram Bot）
推送一条汇总消息。
"""

import os
from datetime import date

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.models.expiry import ExpiryItem
from app.services.notification_service import NotificationService
from app.utils.logger import logger


class ExpiryReminderService:
    _scheduler = None
    _is_running = False

    @classmethod
    def get_scheduler(cls):
        if cls._scheduler is None:
            import pytz

            tz_name = os.getenv("TZ", "UTC")
            try:
                tz = pytz.timezone(tz_name)
            except Exception:
                tz = pytz.UTC
            cls._scheduler = AsyncIOScheduler(timezone=tz)
        return cls._scheduler

    @classmethod
    async def start_scheduler(cls):
        if cls._is_running:
            return
        scheduler = cls.get_scheduler()
        scheduler.start()
        cls._is_running = True
        scheduler.add_job(
            cls.check_and_notify,
            trigger=CronTrigger(hour=9, minute=0),
            id="expiry_reminder_daily",
            replace_existing=True,
        )
        logger.info(f"⏰ [Expiry] 到期提醒定时任务已启动（每天 09:00，时区: {os.getenv('TZ', 'UTC')}）")

    @classmethod
    async def check_and_notify(cls) -> int:
        """执行一次巡检并推送，返回本次提醒的记录数。"""
        today = date.today()
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(ExpiryItem).where(ExpiryItem.enabled == True))  # noqa: E712
                items = result.scalars().all()

                due = []
                for item in items:
                    days = (item.expiry_date - today).days
                    lead = item.remind_days if item.remind_days is not None else 7
                    if days <= lead and item.last_notified_on != today:
                        due.append((item, days))

                if not due:
                    return 0

                due.sort(key=lambda pair: pair[1])
                lines = []
                for item, days in due:
                    if days < 0:
                        state = f"已过期 {-days} 天"
                    elif days == 0:
                        state = "今天到期"
                    else:
                        state = f"还剩 {days} 天"
                    lines.append(f"· {item.name}（{item.expiry_date.isoformat()}，{state}）")

                title = f"到期提醒：{len(due)} 项服务需要关注"
                message = "\n".join(lines)
                await NotificationService.emit("expiry.reminder", title, message)

                for item, _ in due:
                    item.last_notified_on = today
                await db.commit()

                logger.info(f"🔔 [Expiry] 已推送到期提醒：{len(due)} 项")
                return len(due)
        except Exception as e:  # noqa: BLE001
            logger.error(f"❌ [Expiry] 到期巡检失败: {e}")
            return 0
