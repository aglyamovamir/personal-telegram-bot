# Раз в минуту проверяем личные расписания. Это работает и после перезапуска:
# уведомление можно догнать в течение 30 минут, но нельзя отправить дважды.
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import chat
from access import allowed_telegram_ids, open_registration_enabled
from database import db, metrics
from database.db import get_user, get_user_settings, notification_users

scheduler = AsyncIOScheduler(timezone='UTC')
logger = logging.getLogger(__name__)
REMINDER_WINDOW = timedelta(minutes=30)


def reminder_status(user_id):
    user = get_user(user_id)
    settings = get_user_settings(user_id)
    zone = ZoneInfo(user['timezone'])
    lines = [f"Время бота {datetime.now(zone):%H:%M} · {zone}"]
    if not settings:
        return '\n'.join(lines + ['Расписание ещё не задано.'])
    with db._connection() as c:
        for i, period in enumerate(('morning', 'evening')):
            clock = settings[i] if settings[i+2] else 'выключено'
            last = c.execute("""SELECT sent_at FROM chat_messages WHERE user_id=? AND scope LIKE ?
                                ORDER BY sent_at DESC LIMIT 1""", (user_id, f'reminder:{period}:%')).fetchone()
            delivery = datetime.fromisoformat(last[0]).astimezone(zone).strftime('%d.%m %H:%M') if last else 'пока нет'
            lines.append(f'{metrics.PERIODS[period]} · {clock} · последняя отправка {delivery}')
    lines.append('За заполненный опрос напоминание не приходит.')
    return '\n'.join(lines)


def reminder_time(value):
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(value.strip(), fmt).time()
        except ValueError:
            continue
    raise ValueError('Некорректное время напоминания.')


async def send_reminder(bot, user_id, period, *, day=None):
    if period not in ('morning', 'evening'):
        raise ValueError('Неизвестный период напоминания.')
    user = get_user(user_id)
    settings = get_user_settings(user_id)
    offset = 0 if period == 'morning' else 1
    if (not settings or not settings[offset + 2]
            or (not open_registration_enabled() and user['telegram_user_id'] not in allowed_telegram_ids())
            or user['private_chat_id'] != user['telegram_user_id']):
        return
    day = day or db.user_today(user_id)
    scope = f'reminder:{period}:{day}'
    text = ('🌅 Доброе утро! Начать опрос: /morning'
            if period == 'morning' else '🌙 Вечерний опрос: /evening')
    if metrics.available():
        with db._connection() as c:
            if c.execute('SELECT 1 FROM chat_messages WHERE user_id=? AND scope=? LIMIT 1', (user_id, scope)).fetchone():
                return
        if metrics.is_complete(user_id, day, period):
            logger.info('Reminder skipped: no unanswered questions (user %s, %s)', user_id, period)
            return
        if metrics.answers(user_id, day, period):
            text = 'Продолжить утренний опрос: /morning' if period == 'morning' else 'Продолжить вечерний опрос: /evening'
    token = chat.activate(user_id)
    try:
        markup = None
        if day != db.user_today(user_id):
            label = 'Утренний' if period == 'morning' else 'Вечерний'
            text = f'{label} опрос за {datetime.fromisoformat(day):%d.%m.%Y} ещё можно заполнить.'
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text='Заполнить', callback_data=f'mt:resume:{period}:{day}')]])
        sent = await bot.send_message(user['private_chat_id'], text, reply_markup=markup)
        # Сохраняем факт доставки в существующем учёте сообщений, без новой миграции.
        chat.remember(user_id, scope, sent)
        logger.info('Reminder delivered (user %s, %s, %s)', user_id, period, day)
    except TelegramAPIError as error:
        # Без отметки доставки следующая минутная проверка повторит попытку.
        logger.warning('Reminder delivery failed (user %s, %s): %s', user_id, period, type(error).__name__)
    finally:
        chat.reset(token)


async def send_due_reminders(bot, *, now=None):
    now = now or datetime.now(timezone.utc)
    for (user_id,) in notification_users():
        try:
            user = get_user(user_id)
            settings = get_user_settings(user_id)
            if not settings:
                continue
            zone = ZoneInfo(user['timezone'])
            local = now.astimezone(zone)
            for offset, period in enumerate(('morning', 'evening')):
                if not settings[offset + 2]:
                    continue
                try:
                    clock = reminder_time(settings[offset])
                except ValueError:
                    logger.warning('Invalid reminder time (user %s, %s)', user_id, period)
                    continue
                # Вчерашнее 23:50 может быть ещё актуально в 00:05 после запуска.
                for day in (local.date(), local.date() - timedelta(days=1)):
                    scheduled = datetime.combine(day, clock, zone)
                    delay = now.astimezone(timezone.utc) - scheduled.astimezone(timezone.utc)
                    if timedelta(0) <= delay <= REMINDER_WINDOW:
                        await send_reminder(bot, user_id, period, day=day.isoformat())
        except Exception:
            # Ошибочная настройка одного пользователя не останавливает остальных.
            logger.exception('Reminder schedule unavailable (user %s)', user_id)


def reschedule_notifications(bot, user_id):
    # Времена читаются из SQLite при каждой проверке. Смена настроек не требует
    # пересоздавать персональные задачи и не теряется при перезапуске Amvera.
    if not scheduler.get_job('daily-reminders'):
        scheduler.add_job(send_due_reminders, 'interval', minutes=1,
                          next_run_time=datetime.now(timezone.utc), args=[bot],
                          id='daily-reminders', replace_existing=True,
                          coalesce=True, max_instances=1, misfire_grace_time=1800)


def schedule_all_notifications(bot):
    reschedule_notifications(bot, None)
    logger.info('Reminder checking enabled; users with settings: %s', len(notification_users()))
