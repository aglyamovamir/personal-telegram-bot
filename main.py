# Точка входа: собирает бота, доступ, обработчики и расписание уведомлений.
# Начинай чтение проекта здесь; краткое объяснение — в README.md.
import asyncio
import os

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
from handlers.daily import router as daily_router, configure_scheduler
from handlers.today import router as today_router
from handlers.analytics import router as analytics_router
from handlers.program_editor import router as program_editor_router
from scheduler import scheduler, schedule_all_notifications


async def main():
    init_db(required_version=5)  # Миграцию с резервной копией запускают отдельно.
    allowed_telegram_ids()  # Ошибочная политика доступа останавливает запуск.
    bot = Bot(token=os.environ['BOT_TOKEN'])
    bot.session.middleware(CaptureMessages())
    await bot.set_my_commands([
        BotCommand(command='metrics', description='Мои показатели'),
        BotCommand(command='programs', description='Мои программы'),
        BotCommand(command='change_time', description='Время напоминаний'),
        BotCommand(command='instructions', description='Инструкция'),
        BotCommand(command='help', description='Как записывать подходы'),
        BotCommand(command='resume', description='Продолжить тренировку'),
    ])
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dp.message.outer_middleware(PrivateAccessMiddleware())
    dp.callback_query.outer_middleware(PrivateAccessMiddleware())
    dp.include_router(analytics_router)
    dp.include_router(start_router)
    dp.include_router(program_editor_router)
    dp.include_router(daily_router)
    dp.include_router(today_router)
    configure_scheduler(bot)
    scheduler.start()
    try:
        schedule_all_notifications(bot)
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await dp.storage.close()
        await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
