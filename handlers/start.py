# Telegram-сценарии тренировки и истории: команды, кнопки, ввод и показ результата.
# Сохранение и правила переходов — в database/sessions.py и database/db.py.
from uuid import uuid4
from html import escape
import sqlite3
import asyncio
import logging
import chat

from aiogram import Router, F
from aiogram.filters import CommandStart, Command
from aiogram.types import CallbackQuery, Message

from database import db, programs, sessions
from keyboards.main_menu import main_menu
from keyboards.workout_menu import workout_menu, workout_controls, correction_controls, cancel_workout_controls
from states.workout import WorkoutState
from workouts.parser import parse_exercise_input
from workouts import presentation
from handlers.daily import morning_start, evening_start
from handlers.analytics import show_menu as show_analytics, send_completion_report
from google_sheets import safe_sync_workout, delete_workout as delete_workout_everywhere, export_enabled
from scheduler import reschedule_notifications
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from handlers import unfinished_workout_views as unfinished_views
from handlers.workout_navigation import park_workout_state, clear_workout_state

router = Router()
logger = logging.getLogger(__name__)
_exports = set()


async def export_finished_workout(user_id, workout_id, previous=()):
    try:
        # Одновременные завершения не должны параллельно менять одну Google-таблицу.
        if previous:
            await asyncio.gather(*previous, return_exceptions=True)
        await asyncio.to_thread(safe_sync_workout, user_id, workout_id)
    except Exception:
        logger.exception('Workout export failed (workout %s)', workout_id)


async def finish_exports():
    """При штатном выключении даём уже начатым выгрузкам закончиться."""
    if _exports:
        await asyncio.gather(*_exports, return_exceptions=True)

# Согласованный текст инструкции, отдельно от логики тренировки.
INSTRUCTIONS = """<b>Братка, привет! 👋</b>

Я — телеграм-бот, который поможет тебе отслеживать сон, повседневные показатели и прогресс в тренировках. Я очень люблю цифры, а ещё сильнее — их историю, поэтому помогаю сохранять показатели и следить за тем, как они меняются. Согласись, приятно было бы увидеть после месяца стабильных тренировок красивый график своего прогресса? А для этого нужна программа тренировок, которой ты будешь следовать на протяжении месяца. Ну что ж, разберёмся в кнопках. В основном меню их четыре.

<b>🌅 Утро</b> — здесь ты записываешь время, продолжительность и оценку сна. Вопросы можно подстроить под себя: добавить готовые или придумать свои, убрать ненужные и поменять порядок. Например, добавить утренний вес. Настроить вопросы: <b>меню команд → Мои показатели</b>.

<b>🌙 Вечер</b> — здесь ты записываешь продуктивность, стресс, настроение, шаги и экранное время. Вечерние вопросы тоже можно настроить через <b>«Мои показатели»</b>, например добавить питание за день. Для необязательных вопросов утром и вечером есть кнопка <b>«Нет данных»</b> — воспользуйся ей, если сегодня не удалось записать показатель.

<b>🏋️ Тренировка</b> позволяет создавать программу и записывать занятия в соответствии с ней. Это основной инструмент для проведения тренировок.

<b>📊 Аналитика</b> — здесь ты можешь посмотреть всю историю тренировок, открыть подробный разбор занятия и проанализировать прогресс по каждому упражнению или типу тренировок.

Исправить несколько показателей или заполнить пропущенный день можно через /edit_day. Менять время напоминаний можно через /change_time.

Открыть эту подсказку снова: /instructions"""


@router.message(Command("instructions"))
async def instructions_command(message: Message, user_id: int):
    chat.activate(user_id)
    sent = await message.answer(INSTRUCTIONS, parse_mode="HTML")
    from database.metrics import available
    if available():
        chat.save_card(user_id, "welcome", message.chat.id, [sent.message_id])



@router.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "<b>Формат ввода подходов</b>\n\n"
        "Каждая строка — вес и количество повторений.\n\n"
        "<code>20 10\n"
        "50 10\n"
        "\n"
        "60 10 3</code>\n\n"
        "Первые две строки — разминочные подходы. "
        "Пустая строка отделяет разминку от рабочих подходов.\n\n"
        "<code>60 10 3</code> — 3 рабочих подхода "
        "по 60 кг на 10 повторений.\n\n"
        "Если не оставить пустую строку, все подходы "
        "будут записаны как рабочие.",
        parse_mode="HTML"
    )

def format_exercise_sets(sets):
    groups = []

    for is_warmup, weight, reps in sets:
        if groups and tuple(groups[-1][:3]) == (is_warmup, weight, reps):
            groups[-1][3] += 1
        else:
            groups.append([is_warmup, weight, reps, 1])

    text = ""

    for is_warmup, weight, reps, count in groups:
        label = "Разминка" if is_warmup else "Рабочий"
        count_text = f" × {count}" if count > 1 else ""
        text += f"{label}: {presentation.format_number(weight)} кг × {presentation.format_number(reps)}{count_text}\n"

    return text


async def after_workout_finished(message, state, user_id, workout_id):
    # Факты уже сохранены. Сеть Google не должна задерживать итог в Telegram.
    await clear_workout_state(state, workout_id)
    chat.activate(user_id)
    try:
        db.get_workout(user_id, workout_id)
    except db.WorkoutAccessError:
        await message.answer('Пустая тренировка удалена.', reply_markup=main_menu)
        await chat.cleanup(message.bot, user_id, f'workout:{workout_id}')
        return
    try:
        delivered = await send_completion_report(message, user_id, workout_id)
    finally:
        task = asyncio.create_task(export_finished_workout(user_id, workout_id, tuple(_exports)))
        _exports.add(task)
        task.add_done_callback(_exports.discard)
    if delivered:
        await chat.cleanup(message.bot, user_id, f'workout:{workout_id}')


async def show_session(message, state, user_id, session, *, initial=False):
    chat.track(message, user_id, f'workout:{session["workout_id"]}')
    progress = session['progress']
    index = progress['current']
    exercise = session['snapshot']['exercises'][index]
    data = await state.get_data()
    data.update(workout_id=session['workout_id'], exercise_index=index,
                revision=session['revision'])
    data.pop('unfinished', None)
    data.pop('parked_workout', None)
    await state.set_data(data)
    await state.set_state(WorkoutState.waiting_for_exercise_input)
    previous = db.get_previous_exercise_result(user_id, exercise['exercise_id'])
    text = presentation.current_exercise_card(
        exercise['name'], len(progress['completed']), len(session['snapshot']['exercises']),
        len(progress['postponed']), previous=previous, initial=initial)
    chunks = presentation.html_chunks(text)
    controls = workout_controls(session['workout_id'], index, session['revision'],
                                can_correct=bool(progress['completed']))
    for number, chunk in enumerate(chunks):
        await message.answer(chunk, parse_mode='HTML',
                             reply_markup=controls if number == len(chunks) - 1 else None)


async def show_training(message, state, user_id, *, show_unfinished=True):
    current = await state.get_state()
    if current and current.startswith('ProgramEditor:'):
        await state.set_state(None)
        current = None
    workout_states = {WorkoutState.waiting_for_exercise_input.state, WorkoutState.correcting_previous.state, WorkoutState.confirming_cancel.state}
    if current and current not in workout_states:
        await message.answer('Сначала завершите текущий опрос или отмените его через /cancel.')
        return
    active = db.get_active_workout(user_id)
    if active and show_unfinished:
        await show_unfinished_workout(message, state, user_id, active[0])
        return
    if active:
        await park_workout_state(state)
    elif await state.get_state() in workout_states:
        data = await state.get_data()
        await clear_workout_state(state, data.get('workout_id'))
    data = await state.get_data()
    data.pop('unfinished', None)
    await state.set_data(data)
    choices = programs.list_programs(user_id)
    program = programs.get_active_program(user_id)
    if not choices:
        text = 'Создайте программу: добавьте тренировочные дни и упражнения.'
    elif program:
        text = f"Программа: {program['name']}\nВыберите тренировочный день."
    else:
        text = 'Выберите активную программу в списке программ или создайте новую.'
    if active:
        text += '\nНезавершённая тренировка сохранена. К ней можно вернуться через /resume.'
    await message.answer(text, reply_markup=workout_menu(choices, program))


async def show_unfinished_workout(message, state, user_id, workout_id, *, page=None):
    details = sessions.get_unfinished_workout(user_id, workout_id)
    await park_workout_state(state)
    token = uuid4().hex[:12]
    await state.update_data(unfinished=dict(workout_id=workout_id, token=token,
                                            fingerprint=details['fingerprint']))
    button = lambda title, action, value='': InlineKeyboardButton(
        text=title, callback_data=f'uf:{token}:{action}:{value}')
    if page is None:
        text, omitted = unfinished_views.compact_card(details)
        rows = [[button('Посмотреть все подходы', 'sets', 0)]] if omitted or details['set_count'] > 12 else []
    else:
        pages = unfinished_views.all_sets_pages(details)
        page = max(0, min(page, len(pages) - 1))
        text = pages[page] + f'\n\nСтраница {page + 1} из {len(pages)}'
        navigation = []
        if page:
            navigation.append(button('← Подходы', 'sets', page - 1))
        if page + 1 < len(pages):
            navigation.append(button('Подходы →', 'sets', page + 1))
        rows = [navigation] if navigation else []
        rows.append([button('К карточке', 'card')])
    if details['can_resume']:
        rows.append([button('Продолжить тренировку', 'resume')])
    rows += [[button('Завершить с сохранением', 'finish')],
             [button('Удалить тренировку', 'delete')], [button('Назад', 'back')]]
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def resume_training(message, state, user_id, *, workout_id=None):
    current = await state.get_state()
    if current and not current.startswith(('WorkoutState:', 'ProgramEditor:')):
        await message.answer('Сначала завершите текущий опрос или отмените его через /cancel.')
        return
    if current == WorkoutState.correcting_previous.state:
        await park_workout_state(state)
    active = db.get_active_workout(user_id)
    if workout_id is not None and (not active or active[0] != workout_id):
        await show_current_unfinished(message, state, user_id, workout_id)
        return
    if not active:
        await show_training(message, state, user_id)
        return
    details = sessions.get_unfinished_workout(user_id, active[0])
    if not details['can_resume']:
        await show_unfinished_workout(message, state, user_id, active[0])
        return
    session = sessions.get_resume_session(user_id, active[0])
    data = await state.get_data()
    parked = data.get('parked_workout', {})
    saved = parked.get('data', {})
    changed_step = saved.get('workout_id') == active[0] and saved.get('revision') != session['revision']
    if saved.get('workout_id') == active[0] and saved.get('revision') == session['revision']:
        data.update(saved)
        data.pop('parked_workout', None)
        data.pop('unfinished', None)
        await state.set_data(data)
        if parked.get('state') == WorkoutState.correcting_previous.state:
            token = uuid4().hex[:12]
            await state.update_data(correction_token=token)
            await state.set_state(WorkoutState.correcting_previous)
            text = 'Возвращаемся к исправлению предыдущего упражнения. Сохранённые подходы не изменены.'
            if saved.get('correction_input'):
                text += '\nВаш предыдущий ввод:\n' + saved['correction_input']
            for offset in range(0, max(0, len(text) - 3900), 3900):
                await message.answer(text[offset:offset + 3900])
            await message.answer(text[((len(text) - 1) // 3900) * 3900:], reply_markup=correction_controls(token))
            return
    await show_session(message, state, user_id, session)
    if changed_step:
        correcting = parked.get('state') == WorkoutState.correcting_previous.state
        prior_input = saved.get('correction_input' if correcting else 'exercise_input')
        if prior_input:
            prior_position = saved.get('correction_position' if correcting else 'exercise_index')
            label = f' упражнения №{prior_position + 1}' if type(prior_position) is int else ' прежнего шага'
            warning = ('Тренировка изменилась. Предыдущий ввод' + label
                       + ' сохранён и не применён к текущему упражнению:\n' + prior_input)
            for offset in range(0, len(warning), 3900):
                await message.answer(warning[offset:offset + 3900])
        return
    cached_input = (await state.get_data()).get('exercise_input')
    if cached_input:
        text = 'Ваш предыдущий ввод ещё не записан в подходы:\n' + cached_input
        for offset in range(0, len(text), 3900):
            await message.answer(text[offset:offset + 3900])


@router.callback_query(F.data.startswith('uf:'))
async def unfinished_workout_action(callback, state, user_id: int):
    data = await state.get_data()
    card = data.get('unfinished', {})
    try:
        _, token, action, value = callback.data.split(':')
        if token != card.get('token'):
            raise ValueError
        workout_id = card['workout_id']
    except (ValueError, KeyError):
        await callback.answer('Карточка устарела. Откройте раздел «Тренировка» заново.', show_alert=True)
        return
    await state.update_data(unfinished={**card, 'token': None})
    try:
        if action == 'sets':
            await show_unfinished_workout(callback.message, state, user_id, workout_id, page=int(value))
        elif action == 'card':
            await show_unfinished_workout(callback.message, state, user_id, workout_id)
        elif action == 'back':
            await show_training(callback.message, state, user_id, show_unfinished=False)
        elif action == 'resume':
            await resume_training(callback.message, state, user_id, workout_id=workout_id)
        elif action == 'delete':
            await ask_delete_workout(callback.message, state, user_id, workout_id, origin='card')
        elif action == 'finish':
            sessions.finish_unfinished_workout(user_id, workout_id, card['fingerprint'])
            await after_workout_finished(callback.message, state, user_id, workout_id)
    except db.WorkoutAccessError as error:
        await callback.message.answer(str(error))
        await show_current_unfinished(callback.message, state, user_id, workout_id)
    except (ValueError, sqlite3.Error):
        await callback.message.answer('Не удалось выполнить действие. Подходы сохранены. Откройте карточку заново.')
    await callback.answer()


async def show_current_unfinished(message, state, user_id, workout_id):
    active = db.get_active_workout(user_id)
    if active and active[0] == workout_id:
        await show_unfinished_workout(message, state, user_id, workout_id)
    else:
        await clear_workout_state(state, workout_id)
        await message.answer('Эта тренировка уже завершена, удалена или недоступна.')
        await show_training(message, state, user_id)


@router.callback_query(F.data == 'legacyprograms')
async def legacy_programs(callback, state, user_id: int):
    from handlers.program_editor import editor_start
    await editor_start(callback.message, state, user_id)
    await callback.answer()


@router.callback_query(F.data.startswith('legacyfinish:'))
async def finish_legacy_workout(callback, state, user_id: int):
    try:
        wid = int(callback.data.split(':')[1])
    except ValueError:
        await callback.answer('Кнопка устарела.')
        return
    db.finish_legacy_workout(user_id, wid)
    await after_workout_finished(callback.message, state, user_id, wid)
    await callback.answer()


@router.message(CommandStart())
async def start_command(message: Message, user_id: int, state=None):
    if state and (await state.get_state() or '').startswith('AnalyticsState:'):
        from handlers.analytics import clear_input, close_analytics
        await clear_input(state)
        await close_analytics(message.bot, user_id)
    reschedule_notifications(message.bot, user_id)
    from database.metrics import available
    if available() and not chat.card(user_id, 'welcome'):
        await instructions_command(message, user_id)
    text = 'Выбери раздел.'
    if db.get_active_workout(user_id):
        text += '\nПродолжить незавершённую тренировку: /resume'
    await message.answer(text, reply_markup=main_menu)


@router.message(F.text == '🌅 Утро')
async def morning_menu_button(message: Message, state, user_id: int):
    await morning_start(message, state, user_id)


@router.message(F.text == '🌙 Вечер')
async def evening_menu_button(message: Message, state, user_id: int):
    await evening_start(message, state, user_id)


@router.message(F.text.in_({'📊 Сегодня', '📊 Аналитика'}))
@router.message(Command('analytics', 'today'))
async def today_menu_button(message: Message, state, user_id: int):
    await show_analytics(message, user_id, state)


@router.message(F.text == '🏋️ Тренировка')
async def training_menu_button(message: Message, state, user_id: int):
    await show_training(message, state, user_id)


@router.message(Command('resume'))
async def resume_command(message: Message, state, user_id: int):
    await resume_training(message, state, user_id)


@router.callback_query(F.data == 'training')
async def training_button(callback: CallbackQuery, state, user_id: int):
    await show_training(callback.message, state, user_id)
    await callback.answer()


@router.callback_query(F.data == 'resumetraining')
async def resume_after_survey(callback, state, user_id: int):
    await resume_training(callback.message, state, user_id)
    await callback.answer()


@router.callback_query(F.data.in_({'trainingprograms', 'trainingnew', 'editactive'}))
async def training_program_controls(callback: CallbackQuery, state, user_id: int):
    from handlers import program_editor
    if callback.data == 'editactive':
        await program_editor.open_active_editor(callback.message, state, user_id)
    elif callback.data == 'trainingnew':
        if await program_editor.guard(callback.message, state, user_id):
            await program_editor.dispatch_action(callback.message, state, user_id,
                                                  program_editor.clean_editor(), 'new', [])
    else:
        await program_editor.editor_start(callback.message, state, user_id)
    await callback.answer()


@router.callback_query(F.data.startswith('trainingpage:'))
async def training_page(callback: CallbackQuery, user_id: int):
    try:
        _, program_page, day_page = callback.data.split(':')
        program_page, day_page = int(program_page), int(day_page)
    except ValueError:
        await callback.answer('Неверная страница.')
        return
    program = programs.get_active_program(user_id)
    title = f"Программа: {program['name']}\nВыберите тренировочный день." if program else 'Выберите активную программу.'
    await callback.message.answer(title, reply_markup=workout_menu(
        programs.list_programs(user_id), program, program_page, day_page))
    await callback.answer()


@router.callback_query(F.data.startswith('program:'))
async def program_selected(callback: CallbackQuery, user_id: int):
    try:
        program_id = int(callback.data.split(':')[1])
    except ValueError:
        await callback.answer('Неверная кнопка.')
        return
    programs.activate_program(user_id, program_id)
    program = programs.get_active_program(user_id)
    await callback.message.answer(f"Программа: {program['name']}\nВыберите тренировочный день.",
                                  reply_markup=workout_menu(programs.list_programs(user_id), program))
    await callback.answer()


@router.callback_query(F.data.startswith('day:') | (F.data == 'nextday')
                       | F.data.startswith('previewday:') | (F.data == 'previewnext'))
async def workout_selected(callback: CallbackQuery, state, user_id: int):
    active = db.get_active_workout(user_id)
    if active:
        await show_unfinished_workout(callback.message, state, user_id, active[0])
        await callback.answer()
        return
    if await state.get_state():
        await callback.answer('Сначала закончите текущий ввод или продолжите тренировку через /resume.', show_alert=True)
        return
    try:
        day_id = None if callback.data in {'nextday', 'previewnext'} else int(callback.data.split(':')[1])
    except ValueError:
        await callback.answer('Неверный день.')
        return
    session = sessions.start_day(user_id, day_id)
    await show_session(callback.message, state, user_id, session, initial=True)
    await callback.answer()


async def valid_control(callback, state, user_id):
    data = await state.get_data()
    if 'workout_id' not in data:
        await callback.answer('Продолжите тренировку через /resume.', show_alert=True)
        return None
    session = sessions.get_session(user_id, data['workout_id'])
    suffix = f"{session['workout_id']}:{session['progress']['current']}:{session['revision']}"
    if callback.data.split(':', 1)[-1] != suffix:
        await callback.answer('Эта кнопка устарела. Откройте /resume.', show_alert=True)
        return None
    return session


@router.callback_query(WorkoutState.waiting_for_exercise_input, F.data.startswith('postpone:'))
async def postpone_exercise(callback: CallbackQuery, state, user_id: int):
    session = await valid_control(callback, state, user_id)
    if session is not None:
        session = sessions.postpone_exercise(user_id, session['workout_id'], session['revision'])
        await callback.message.answer('Упражнение отложено.\n\nИдём дальше по программе.')
        await show_session(callback.message, state, user_id, session)
        await callback.answer()


@router.callback_query(WorkoutState.waiting_for_exercise_input, F.data.startswith('finish:'))
async def finish_workout_button(callback: CallbackQuery, state, user_id: int):
    session = await valid_control(callback, state, user_id)
    if session is not None:
        details = sessions.get_unfinished_workout(user_id, session['workout_id'])
        if details['revision'] != session['revision']:
            await callback.answer('Тренировка изменилась. Откройте /resume.', show_alert=True)
            return
        sessions.finish_unfinished_workout(user_id, session['workout_id'], details['fingerprint'])
        await after_workout_finished(callback.message, state, user_id, session['workout_id'])
        await callback.answer()


@router.message(Command('cancel'))
async def cancel_current_workout(message: Message, state, user_id: int):
    data = await state.get_data()
    current = await state.get_state()
    if current == WorkoutState.correcting_previous.state:
        await message.answer('Исправление отменено. Прежние подходы сохранены.')
        await return_to_workout(message, state, user_id, data['workout_id'])
        return
    if current and not current.startswith('WorkoutState:'):
        if current.startswith('ProgramEditor:'):
            from handlers.program_editor import close_editor
            await close_editor(message, state, user_id, data.get('editor', {}))
            return
        await state.clear()
        await message.answer('Текущий ввод отменён.', reply_markup=main_menu)
        return
    active = db.get_active_workout(user_id)
    if active:
        await ask_delete_workout(message, state, user_id, active[0], origin='command')
        return
    await state.clear()
    await message.answer('Текущий ввод отменён. Активной тренировки нет.', reply_markup=main_menu)


async def ask_delete_workout(message, state, user_id, workout_id, *, origin):
    details = sessions.get_unfinished_workout(user_id, workout_id)
    chat.track(message, user_id, f'workout:{workout_id}')
    token = uuid4().hex[:12]
    await state.update_data(workout_id=workout_id, delete_revision=details['revision'],
                            delete_fingerprint=details['fingerprint'], delete_token=token,
                            delete_origin=origin)
    await state.set_state(WorkoutState.confirming_cancel)
    await message.answer(unfinished_views.deletion_warning(details), reply_markup=cancel_workout_controls(token))


@router.message(Command('exit'))
async def exit_current_workout(message: Message, state, user_id: int):
    active = db.get_active_workout(user_id)
    if not active:
        await message.answer('Нет активной тренировки.')
        return
    details = sessions.get_unfinished_workout(user_id, active[0])
    sessions.finish_unfinished_workout(user_id, active[0], details['fingerprint'])
    await after_workout_finished(message, state, user_id, active[0])


@router.message(F.text == '📚 История')
async def history_menu_button(message: Message, user_id: int):
    from handlers.analytics import close_analytics
    await close_analytics(message.bot, user_id)
    await show_history_days(message, user_id)


async def show_history_days(message, user_id):
    await chat.hide_card(message.bot, user_id, 'analytics-chart')
    groups = [g for g in db.get_history_days(user_id) if g['workouts']]
    rows = [[InlineKeyboardButton(text=g['title'], callback_data='hday:' + g['key'])] for g in groups]
    rows += [[InlineKeyboardButton(text='В аналитику', callback_data='an:menu')],
             [InlineKeyboardButton(text='Закрыть', callback_data='an:close')]]
    await chat.send_card(message, user_id, 'analytics-browser',
        'Какую тренировку посмотреть?' if groups else 'Завершённых тренировок пока нет.',
        InlineKeyboardMarkup(inline_keyboard=rows), scope='analytics')


@router.callback_query(F.data == 'historydays')
async def history_days_back(callback, user_id: int):
    await show_history_days(callback.message, user_id)
    await callback.answer()


@router.callback_query(F.data.startswith('hday:'))
async def history_day_selected(callback, user_id: int):
    parts = callback.data.split(':')
    key = ':'.join(parts[1:3])
    try:
        page = int(parts[3]) if len(parts) == 4 else 0
        if page < 0:
            raise ValueError
    except ValueError:
        await callback.answer('Неверная страница.')
        return
    group = next((g for g in db.get_history_days(user_id) if g['key'] == key), None)
    if group is None:
        await callback.answer('День недоступен. Откройте историю заново.')
        return
    if not group['workouts']:
        await callback.message.answer('Завершённых тренировок этого дня пока нет.')
        await callback.answer()
        return
    if page >= len(group['workouts']):
        await callback.answer('Больше тренировок нет.')
        return
    await show_history_workout(callback, user_id, group['workouts'][page])


@router.callback_query(F.data.startswith('history:') | F.data.startswith('history_'))
async def history_selected(callback: CallbackQuery, user_id: int):
    if callback.data.startswith('history_'):  # Preserve old A/B/C history buttons.
        label = callback.data.removeprefix('history_')
        groups = [group for group in db.get_history_days(user_id) if group['name'] == label]
        if len(groups) > 1:
            # Old buttons carry only a label, so they cannot distinguish owned
            # days with the same name. Ask for the actual day identity.
            await show_history_days(callback.message, user_id)
            await callback.answer()
            return
        if not groups or not groups[0]['workouts']:
            await callback.message.answer('Завершённых тренировок этого дня пока нет.')
            await callback.answer()
            return
        workout = groups[0]['workouts'][0]
    else:
        try:
            workout = db.get_workout(user_id, int(callback.data.split(':')[1]))
        except ValueError as error:
            if isinstance(error, db.WorkoutAccessError):
                raise
            await callback.answer('Неверная кнопка.')
            return
    await show_history_workout(callback, user_id, workout)


async def show_history_workout(callback, user_id, workout):
    if workout[3] is None:
        await callback.answer('Тренировка ещё не завершена.')
        return
    history = db.get_history_workout(user_id, workout[0])
    group = next(g for g in db.get_history_days(user_id) if any(w[0] == workout[0] for w in g['workouts']))
    index = next(i for i, w in enumerate(group['workouts']) if w[0] == workout[0])
    older = f'history:{group["workouts"][index+1][0]}' if index+1 < len(group['workouts']) else 'hbound:first'
    newer = f'history:{group["workouts"][index-1][0]}' if index else 'hbound:last'
    rows = [[InlineKeyboardButton(text='Предыдущая', callback_data=older), InlineKeyboardButton(text='Следующая', callback_data=newer)],
            [InlineKeyboardButton(text='Другая дата', callback_data=f'hmonths:{group["key"]}:0')],
            [InlineKeyboardButton(text='Подробный разбор', callback_data=f'an:report:{workout[0]}')],
            [InlineKeyboardButton(text='Удалить тренировку', callback_data=f'hdelete:{workout[0]}')],
            [InlineKeyboardButton(text='Типы тренировок', callback_data='historydays')],
            [InlineKeyboardButton(text='Закрыть', callback_data='an:close')]]
    await chat.hide_card(callback.bot, user_id, 'analytics-chart')
    await chat.send_card(callback.message, user_id, 'analytics-browser',
                         '\n\n'.join(presentation.completed_history_chunks(history)),
                         InlineKeyboardMarkup(inline_keyboard=rows), scope='analytics')
    await callback.answer()


@router.callback_query(F.data.startswith('hdelete:'))
async def history_delete_prompt(callback, state, user_id: int):
    try:
        history = db.get_history_workout(user_id, int(callback.data.split(':')[1]))
    except (ValueError, IndexError) as error:
        text = str(error) if isinstance(error, db.WorkoutAccessError) else 'Открой историю заново.'
        await callback.answer(text, show_alert=True)
        return
    token = uuid4().hex[:12]
    await state.update_data(history_delete=dict(token=token, workout_id=history['workout_id'],
                                              fingerprint=db.history_fingerprint(history)))
    count = sum(len(item['sets']) for item in history['occurrences'])
    text = (f"Удалить тренировку <b>{escape(history['day_name'])}</b> от "
            f"{presentation.format_datetime(history['started_at'], history['timezone'])}?\n"
            f"Упражнений: {len(history['occurrences'])} · подходов: {count}.\n\n"
            'Она исчезнет из истории и расчётов прогресса. Отменить удаление в боте нельзя.')
    if export_enabled(user_id):
        text += '\nЕё строки в Google Sheets тоже будут удалены.'
    controls = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='Да, удалить', callback_data=f'hconfirm:{token}')],
        [InlineKeyboardButton(text='Оставить', callback_data=f'hkeep:{token}')]])
    await chat.send_card(callback.message, user_id, 'analytics-browser', text, controls, scope='analytics')
    await callback.answer()


@router.callback_query(F.data.startswith('hconfirm:') | F.data.startswith('hkeep:'))
async def history_delete_confirm(callback, state, user_id: int):
    data = await state.get_data()
    pending = data.get('history_delete', {})
    if callback.data.split(':')[1] != pending.get('token'):
        await callback.answer('Подтверждение устарело. Открой тренировку заново.', show_alert=True)
        return
    wid = pending['workout_id']
    if callback.data.startswith('hkeep:'):
        data.pop('history_delete', None)
        await state.set_data(data)
        await show_history_workout(callback, user_id, db.get_workout(user_id, wid))
        return
    await callback.answer('Удаляю тренировку…')
    try:
        await asyncio.to_thread(delete_workout_everywhere, user_id, wid, pending['fingerprint'])
    except db.WorkoutAccessError as error:
        data.pop('history_delete', None)
        await state.set_data(data)
        await callback.message.answer(str(error))
        return
    except Exception:
        logger.exception('History deletion failed (workout %s)', wid)
        await callback.message.answer('Не удалось завершить удаление. Тренировка остаётся в боте. '
                                      'Проверь подключение Google Sheets и попробуй ещё раз.')
        return
    data.pop('history_delete', None)
    await state.set_data(data)
    await chat.hide_card(callback.bot, user_id, f'report:{wid}')
    await show_history_days(callback.message, user_id)
    await callback.message.answer('Тренировка удалена.')


@router.callback_query(F.data.startswith('hbound:'))
async def history_boundary(callback):
    await callback.answer('Это последняя тренировка.' if callback.data.endswith('last') else 'Это первая тренировка.')


@router.callback_query(F.data.startswith('hmonths:') | F.data.startswith('hdates:'))
async def history_date_choice(callback, user_id: int):
    parts = callback.data.split(':')
    try:
        key = ':'.join(parts[1:3])
        group = next((g for g in db.get_history_days(user_id) if g['key'] == key), None)
        if group is None:
            raise ValueError('История недоступна.')
        dated = []
        for item in group['workouts']:
            local, _ = presentation.local_datetime(item[2], db.get_user(user_id)['timezone'])
            if local:
                dated.append((item, local))
        rows = []
        if parts[0] == 'hmonths':
            page = max(0, int(parts[3]))
            months = sorted({d.strftime('%Y-%m') for _, d in dated}, reverse=True)
            names = ['Январь','Февраль','Март','Апрель','Май','Июнь','Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь']
            for month in months[page*8:page*8+8]:
                label = names[int(month[-2:])-1] + ' ' + month[:4]
                rows.append([InlineKeyboardButton(text=label, callback_data=f'hdates:{key}:{month}:0')])
            count, prefix = len(months), f'hmonths:{key}'
            text = 'Выбери месяц.'
        else:
            month, page = parts[3], max(0, int(parts[4]))
            choices = [(w,d) for w,d in dated if d.strftime('%Y-%m') == month]
            for item, local in choices[page*8:page*8+8]:
                rows.append([InlineKeyboardButton(text=local.strftime('%d.%m.%Y · %H:%M'), callback_data=f'history:{item[0]}')])
            count, prefix = len(choices), f'hdates:{key}:{month}'
            text = 'Выбери тренировку.'
        nav = []
        if page:
            nav.append(InlineKeyboardButton(text='←', callback_data=f'{prefix}:{page-1}'))
        if (page+1)*8 < count:
            nav.append(InlineKeyboardButton(text='→', callback_data=f'{prefix}:{page+1}'))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton(text='К последней', callback_data=f'hday:{key}')])
        rows.append([InlineKeyboardButton(text='Закрыть', callback_data='an:close')])
        await chat.send_card(callback.message, user_id, 'analytics-browser', text,
                             InlineKeyboardMarkup(inline_keyboard=rows), scope='analytics')
        await callback.answer()
    except (ValueError, IndexError):
        await callback.answer('Открой историю заново.', show_alert=True)


@router.message(WorkoutState.waiting_for_exercise_input, F.text, ~F.text.startswith('/'), ~F.text.in_({'Мои программы', '🗂 Мои программы', '📊 Аналитика'}))
async def process_exercise_input(message: Message, state, user_id: int):
    await state.update_data(exercise_input=message.text)
    try:
        sets = parse_exercise_input(message.text)
    except ValueError as error:
        await message.answer(f'Не удалось распознать подходы: {error}')
        return
    data = await state.get_data()
    try:
        session = sessions.get_session(user_id, data['workout_id'])
        exercise = session['snapshot']['exercises'][session['progress']['current']]
        result = sessions.complete_exercise(user_id, data['workout_id'], data['revision'], sets)
    except db.WorkoutAccessError as error:
        await message.answer(f'Подходы не сохранены: {error}')
        await return_to_workout(message, state, user_id, data['workout_id'])
        return
    except (sqlite3.Error, ValueError, OverflowError):
        await message.answer('Не удалось сохранить подходы. Прежние данные не изменены. Повторите ввод или откройте /resume.')
        return
    await state.update_data(exercise_input=None)
    confirmation = presentation.saved_sets_confirmation(exercise['name'], sets)
    for chunk in presentation.html_chunks(confirmation):
        await message.answer(chunk, parse_mode='HTML')
    if result is None:
        await after_workout_finished(message, state, user_id, data['workout_id'])
    else:
        await show_session(message, state, user_id, result)


async def return_to_workout(message, state, user_id, workout_id):
    """Rebuild only the cache; the persisted progress is the source of truth."""
    try:
        session = sessions.get_session(user_id, workout_id)
    except db.WorkoutAccessError:
        await show_current_unfinished(message, state, user_id, workout_id)
        return
    except sqlite3.Error:
        await message.answer('Не удалось прочитать текущую тренировку. Эта операция ничего не удаляет. Повторите /resume позже.')
        return
    await show_session(message, state, user_id, session)


@router.callback_query(WorkoutState.waiting_for_exercise_input, F.data.startswith('fix:'))
async def correct_previous(callback: CallbackQuery, state, user_id: int):
    try:
        session = await valid_control(callback, state, user_id)
        if session is None:
            return
        previous = sessions.previous_exercise(user_id, session['workout_id'], session['revision'])
    except db.WorkoutAccessError as error:
        await callback.message.answer(str(error))
        await callback.answer()
        return
    except (sqlite3.Error, ValueError, KeyError, IndexError):
        await callback.message.answer('Не удалось безопасно открыть исправление. Подходы не изменены. Повторите позже или откройте /resume.')
        await callback.answer()
        return
    token = uuid4().hex[:12]
    await state.update_data(workout_id=session['workout_id'], revision=session['revision'],
                            correction_position=previous['position'], correction_token=token)
    await state.set_state(WorkoutState.correcting_previous)
    text = (f"Исправление: {previous['exercise']['name']} (включение №{previous['position'] + 1})\n"
            f"Сейчас сохранено:\n{format_exercise_sets(previous['sets'])}\n"
            'Отправьте ВСЕ исправленные подходы одним сообщением в обычном формате. '
            'Они заменят прежние подходы только этого включения. '
            'Разминку отделите от рабочих пустой строкой; /help — примеры. '
            'После записи вернёмся к текущему упражнению.')
    for offset in range(0, max(0, len(text) - 3900), 3900):
        await callback.message.answer(text[offset:offset + 3900])
    await callback.message.answer(text[((len(text) - 1) // 3900) * 3900:], reply_markup=correction_controls(token))
    await callback.answer()


@router.callback_query(WorkoutState.correcting_previous, F.data.startswith('endfix:'))
async def cancel_correction(callback: CallbackQuery, state, user_id: int):
    data = await state.get_data()
    if callback.data.split(':', 1)[-1] != data.get('correction_token'):
        await callback.answer('Кнопка устарела. Откройте /resume.', show_alert=True)
        return
    await state.update_data(correction_token=None)
    await return_to_workout(callback.message, state, user_id, data['workout_id'])
    await callback.answer('Исправление отменено. Данные не изменились.')


@router.message(WorkoutState.correcting_previous, F.text, ~F.text.startswith('/'), ~F.text.in_({'Мои программы', '🗂 Мои программы'}))
async def process_correction(message: Message, state, user_id: int):
    await state.update_data(correction_input=message.text)
    try:
        sets = parse_exercise_input(message.text)
    except ValueError as error:
        await message.answer(f'Не удалось распознать подходы: {error}. Прежние данные сохранены. Повторите ввод или нажмите «Отмена исправления».')
        return
    data = await state.get_data()
    try:
        result = sessions.replace_previous_sets(user_id, data['workout_id'], data['correction_position'], data['revision'], sets)
    except db.WorkoutAccessError as error:
        await message.answer(f'Исправление не выполнено: {error}')
        await return_to_workout(message, state, user_id, data['workout_id'])
        return
    except (ValueError, sqlite3.Error, OverflowError):
        await message.answer('Не удалось сохранить исправление. Прежние подходы не изменились. Проверьте ввод и повторите или нажмите «Отмена исправления».')
        return
    await message.answer('Предыдущие подходы заменены. Возвращаемся к текущему упражнению.')
    await state.update_data(correction_input=None)
    await show_session(message, state, user_id, result)


@router.callback_query(WorkoutState.confirming_cancel, F.data.startswith('deleteworkout:') | F.data.startswith('keepworkout:'))
async def confirm_workout_cancel(callback: CallbackQuery, state, user_id: int):
    data = await state.get_data()
    if callback.data.split(':', 1)[-1] != data.get('delete_token'):
        await callback.answer('Подтверждение устарело. Откройте карточку тренировки заново.', show_alert=True)
        return
    await state.update_data(delete_token=None)  # Consume before any write.
    if callback.data.startswith('keepworkout:'):
        if data.get('delete_origin') == 'card':
            await state.set_state(None)
            await show_current_unfinished(callback.message, state, user_id, data['workout_id'])
        else:
            await return_to_workout(callback.message, state, user_id, data['workout_id'])
        await callback.answer('Удаление отменено.')
        return
    try:
        sessions.delete_unfinished_workout(user_id, data['workout_id'], data['delete_fingerprint'])
    except db.WorkoutAccessError as error:
        await callback.message.answer(f'Тренировка не удалена: {error}')
        if data.get('delete_origin') == 'card':
            await state.set_state(None)
            await show_current_unfinished(callback.message, state, user_id, data['workout_id'])
        else:
            await return_to_workout(callback.message, state, user_id, data['workout_id'])
    except sqlite3.Error:
        await callback.message.answer('Удаление не выполнено. Данные сохранены; откройте /resume и при необходимости повторите /cancel.')
    else:
        await clear_workout_state(state, data['workout_id'])
        chat.activate(user_id)
        await callback.message.answer('Тренировка и все её подходы удалены.', reply_markup=main_menu)
        await chat.cleanup(callback.bot, user_id, f'workout:{data["workout_id"]}')
    await callback.answer()


@router.message(WorkoutState.confirming_cancel, ~F.text.startswith('/'), ~F.text.in_({'Мои программы', '🗂 Мои программы'}))
async def deletion_confirmation_text(message: Message):
    await message.answer('Удаление ещё не подтверждено. Нажмите «Да, удалить» или «Назад»; /resume возвращает к записи.')


@router.callback_query(F.data.startswith('postpone:') | F.data.startswith('finish:')
                       | F.data.startswith('fix:') | F.data.startswith('endfix:')
                       | F.data.startswith('deleteworkout:') | F.data.startswith('keepworkout:')
                       | F.data.startswith('correct:') | F.data.startswith('cancelcorrect:')
                       | F.data.startswith('workout_') | F.data.in_({'postpone_exercise', 'finish_workout'}))
async def expired_workout_button(callback: CallbackQuery):
    await callback.answer('Эта кнопка устарела. Откройте тренировку заново или вызовите /resume.', show_alert=True)
