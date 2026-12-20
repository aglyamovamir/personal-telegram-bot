# Проверка доступа перед каждым сообщением и нажатием кнопки.
# Обработчики получают внутренний user_id для работы только с его данными.
"""Private-chat access with explicitly enabled public registration."""
import os

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from database.db import WorkoutAccessError, get_or_create_user, get_active_workout


def open_registration_enabled():
    value = os.getenv('OPEN_REGISTRATION', 'false').strip().lower()
    if value not in {'true', 'false', '1', '0'}:
        raise RuntimeError('OPEN_REGISTRATION: используйте true или false')
    return value in {'true', '1'}


def allowed_telegram_ids():
    opened = open_registration_enabled()
    raw = os.getenv('ALLOWED_TELEGRAM_IDS', '')
    try:
        result = {int(value.strip()) for value in raw.split(',') if value.strip()}
    except ValueError as error:
        raise RuntimeError('ALLOWED_TELEGRAM_IDS: нужны Telegram ID через запятую') from error
    if (not result and not opened) or any(value <= 0 for value in result):
        raise RuntimeError('Задайте непустой ALLOWED_TELEGRAM_IDS; публичная регистрация отключена')
    return result


class PrivateAccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        callback = isinstance(event, CallbackQuery)
        message = event.message if callback else event
        sender = event.from_user  # Автор сообщения с кнопкой — бот, а нажал человек.
        if (not isinstance(message, Message) or not sender or sender.is_bot
                or message.chat.type != 'private' or message.chat.id != sender.id):
            if callback:
                await event.answer('Доступно только в личном чате с ботом.', show_alert=True)
            elif isinstance(message, Message):
                await message.answer('Доступно только в личном чате с ботом.')
            return
        if not open_registration_enabled() and sender.id not in allowed_telegram_ids():
            await event.answer('Доступ пока закрыт.')
            return
        user = get_or_create_user(sender.id, message.chat.id)
        # Telegram ID — для доступа; users.id — для личных записей в SQLite.
        data['user_id'] = user['id']
        data['app_user'] = user
        state = data.get('state')
        current = await state.get_state() if state else None
        # Starting another dialog must not overwrite any active FSM flow.
        text = message.text or ''
        starts_dialog = (text.split('@')[0].split(' ')[0] in {
            '/morning', '/evening', '/change_time', '/edit_day'
        } or text in {'🌅 Утро', '🌙 Вечер'})
        survey = text.split('@')[0].split(' ')[0] in {'/morning','/evening'} or text in {'🌅 Утро','🌙 Вечер'}
        analytics_input = current and current.startswith('AnalyticsState:')
        can_pause = (survey and (current is None or current.startswith('WorkoutState:')
                                or current.startswith('DailySurveyState:'))) or analytics_input
        menu_texts = {'🌅 Утро','🌙 Вечер','🏋️ Тренировка','📊 Аналитика','Мои программы','🗂 Мои программы'}
        if (not callback and current and current.startswith('DailyEditState:')
                and (text.startswith('/') or text in menu_texts)):
            from handlers.daily import finish_day_edit
            closing = text.split()[0].split('@')[0] == '/cancel'
            await finish_day_edit(message, state, user['id'], closing=closing)
            if closing:
                return
            current = None
        if not callback and starts_dialog and (current or get_active_workout(user['id'])) and not can_pause:
            await message.answer('Сначала закончите текущий ввод. Для тренировки: /exit или /cancel.')
            return
        # Unknown commands and menu texts should never be parsed as numeric input.
        known_commands = {'/start', '/help', '/today', '/analytics', '/cancel', '/exit', '/resume', '/programs', '/metrics', '/instructions'}
        if current and not callback and text.startswith('/') and not starts_dialog:
            command = text.split()[0].split('@')[0]
            if command not in known_commands:
                await message.answer('Команда недоступна во время текущего ввода.')
                return
        import chat
        token = chat.activate(user['id'])
        if state and current:
            saved = await state.get_data()
            scope = None
            if current.startswith('WorkoutState:') and saved.get('workout_id'):
                workout_controls = ('postpone:','finish:','fix:','endfix:','deleteworkout:','keepworkout:')
                is_control = callback and (event.data or '').startswith(workout_controls)
                is_input = not callback and (text in {'/exit','/cancel'} or not text.startswith('/'))
                if is_control or (is_input and text not in menu_texts):
                    scope = f'workout:{saved["workout_id"]}'
            elif current == 'DailySurveyState:answer' and saved.get('metric_run'):
                if not callback and not text.startswith('/') and text not in {'🌅 Утро','🌙 Вечер','🏋️ Тренировка','📊 Аналитика'}:
                    scope = f'daily:{saved["metric_run"]}'
            if scope:
                chat.activate(user['id'], scope)
                if not callback:
                    chat.remember(user['id'], scope, message)
        try:
            return await handler(event, data)
        except WorkoutAccessError as error:
            # Identical error for nonexistent, foreign, and closed workouts.
            await event.answer(str(error))
        finally:
            chat.reset(token)
