# Точка входа: собирает бота, доступ, обработчики и расписание уведомлений.
# Начинай чтение проекта здесь; краткое объяснение — в README.md.
import asyncio
import argparse
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# Настройки нужны до импортов: database.db читает DB_PATH при импорте.
load_dotenv()

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from chat import CaptureMessages
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from access import PrivateAccessMiddleware, allowed_telegram_ids
from database.db import init_db
from handlers.start import router as start_router
from handlers.start import finish_exports
from handlers.daily import router as daily_router
from handlers.today import router as today_router
from handlers.analytics import router as analytics_router
from handlers.program_editor import router as program_editor_router
from scheduler import scheduler, schedule_all_notifications


def prepare_release_database():
    """Разрешён только явный путь: случайную локальную базу не выбираем."""
    from database import db
    from database.migrations_v5 import prepare_for_deployment

    selected = os.environ.get('DB_PATH', '').strip()
    if not selected or not Path(selected).is_absolute():
        raise RuntimeError('Для обновления задайте DB_PATH — абсолютный путь к постоянной базе Amvera.')
    if Path(selected).resolve() != Path(db.DB_PATH).resolve():
        raise RuntimeError('DB_PATH изменился после загрузки настроек. Обновление остановлено.')
    init_db()  # До переноса проверяем существующую v4/v5 и владельца.
    prepare_for_deployment(selected)
    init_db(required_version=5)


async def main():
    init_db(required_version=5)  # Обычный запуск только проверяет готовую схему.
    allowed_telegram_ids()  # Ошибочная политика доступа останавливает запуск.
    bot = Bot(token=os.environ['BOT_TOKEN'])
    bot.session.middleware(CaptureMessages())
    await bot.set_my_commands([
        BotCommand(command='metrics', description='Мои показатели'),
        BotCommand(command='edit_day', description='Исправить или заполнить день'),
        BotCommand(command='programs', description='Мои программы'),
        BotCommand(command='change_time', description='Время напоминаний'),
        BotCommand(command='instructions', description='Инструкция'),
        BotCommand(command='help', description='Как записывать подходы'),
        BotCommand(command='resume', description='Продолжить тренировку'),
        BotCommand(command='cancel', description='Отменить тренировку без сохранения'),
    ])
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dp.message.outer_middleware(PrivateAccessMiddleware())
    dp.callback_query.outer_middleware(PrivateAccessMiddleware())
    dp.include_router(analytics_router)
    dp.include_router(start_router)
    dp.include_router(program_editor_router)
    dp.include_router(daily_router)
    dp.include_router(today_router)
    scheduler.start()
    try:
        schedule_all_notifications(bot)
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await finish_exports()
        await dp.storage.close()
        await bot.session.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Telegram-бот «Братка»')
    parser.add_argument('--prepare-v5', action='store_true',
                        help='перед запуском проверить копию и обновить выбранную DB_PATH до v5')
    parser.add_argument('--owner-reminders', nargs=2, metavar=('MORNING', 'EVENING'),
                        help='создать расписание владельца при первом запуске, если оно отсутствует')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger('scheduler').setLevel(logging.INFO)
    if args.owner_reminders and not args.prepare_v5:
        parser.error('--owner-reminders требует --prepare-v5')
    if args.prepare_v5:
        prepare_release_database()
        if args.owner_reminders:
            from database.db import ensure_owner_schedule
            if ensure_owner_schedule(*args.owner_reminders):
                print('Создано отсутствовавшее расписание владельца.', flush=True)
    asyncio.run(main())
