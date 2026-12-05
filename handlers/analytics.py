# Просмотр аналитики обновляет карточки; данные тренировки здесь не меняются.
import asyncio
import logging
import sqlite3
from datetime import datetime
from html import escape

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile

import chat
from database import analytics as facts, db
from keyboards import analytics as buttons
from workouts import analytics_presentation as view, presentation
from workouts.charts import render_chart

router = Router()
logger = logging.getLogger(__name__)
MENU_TEXTS = {'🏋️ Тренировка', '📚 История', '📊 Аналитика', '📊 Сегодня',
              '🌅 Утро', '🌙 Вечер', 'Мои программы', '🗂 Мои программы'}


class AnalyticsState(StatesGroup):
    search = State()
    period = State()


async def clear_input(state):
    # Не сбрасываем ввод подходов или дневного опроса при просмотре аналитики.
    if state and await state.get_state() in (AnalyticsState.search.state, AnalyticsState.period.state):
        await state.set_state(None)
        data = await state.get_data()
        data.pop('analytics_target', None)
        await state.set_data(data)


async def close_analytics(bot, user_id):
    from database.metrics import available
    if not available():
        return
    with db._connection() as c:
        names = [name for (name,) in c.execute('''SELECT name FROM ui_cards
            WHERE user_id=? AND (name LIKE 'analytics-%' OR name='history-browser' OR name LIKE 'report:%')''', (user_id,))]
    for name in names:
        await chat.hide_card(bot, user_id, name)
    await chat.cleanup(bot, user_id, 'analytics')
    await chat.cleanup(bot, user_id, 'analytics-input')


async def show_menu(message, user_id, state=None, *, fresh=True):
    await clear_input(state)
    if fresh:
        # При новом входе карточка появляется внизу, а не меняется далеко выше.
        await close_analytics(message.bot, user_id)
    else:
        await chat.hide_card(message.bot, user_id, 'analytics-chart')
        await chat.hide_card(message.bot, user_id, 'analytics-prompt')
        await chat.cleanup(message.bot, user_id, 'analytics-input')
    await send_text(message, '📊 Аналитика\nВыбери, что посмотреть.', buttons.menu(), user_id=user_id)


async def send_text(message, text, markup=None, *, user_id=None):
    if user_id is not None:
        return await chat.send_card(message, user_id, 'analytics-browser', text, markup, scope='analytics')
    chunks = presentation.html_chunks(text)
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, parse_mode='HTML', reply_markup=markup if i == len(chunks) - 1 else None)


async def send_chart(message, records, title, *, exercise_label=None, selected_id=None, caption=None, markup=None, metric=None):
    """Итог занятия остаётся в переписке и не относится к временному просмотру."""
    try:
        picture = await asyncio.to_thread(render_chart, records, title, exercise_label=exercise_label,
                                          selected_id=selected_id, metric=metric)
        if picture:
            if caption and len(caption.encode('utf-16-le')) // 2 <= 1000:
                await message.answer_photo(BufferedInputFile(picture, filename='analytics.png'),
                                          caption=caption, parse_mode='HTML', reply_markup=markup)
                return True
            await message.answer_photo(BufferedInputFile(picture, filename='analytics.png'))
        elif not caption:
            await message.answer('Нет записей с достоверными датами для графика.')
    except Exception:
        logger.exception('Analytics chart could not be delivered')
        if not caption:
            await message.answer('График сейчас недоступен.')
    if caption:
        await send_text(message, caption, markup)
    return bool(caption)


async def send_completion_report(message, user_id, workout_id):
    try:
        data = facts.load(user_id)
        current, previous, records = facts.comparable(data, workout_id)
        group = facts.group_for(data, workout_id)
        achievements = facts.short_achievements(user_id, facts.achievements(data, workout_id))
        weekly = facts.weekly_progress(user_id, data, current)
        text = view.completion(current, previous, achievements, weekly)
        controls = buttons.keyboard([[('Подробный разбор', f'an:report:{workout_id}')]])
        chat.activate(user_id)
        metric = 'volume' if current['metrics']['volume'] > 0 else 'reps'
        return await send_chart(message, records[:10], group['title'], metric=metric,
                                selected_id=workout_id, caption=text, markup=controls)
    except Exception:
        logger.exception('Post-workout report unavailable (workout %s)', workout_id)
        await message.answer('Тренировка завершена, подходы сохранены. Аналитика сейчас недоступна — открой её позже.')
        return True  # Текст доставлен: промежуточную переписку можно убрать.


def page_number(value, count):
    page = int(value)
    if page < 0:
        raise ValueError('Неверная страница.')
    return min(page, max(0, (count - 1) // 8))


async def show_exercises(message, state, user_id, page=0, *, filtered=False):
    await chat.hide_card(message.bot, user_id, 'analytics-chart')
    query = (await state.get_data()).get('analytics_query', '') if filtered else ''
    data = facts.load(user_id)
    items = facts.available_exercises(data, query)
    page = page_number(page, len(items))
    text = 'Выбери упражнение из своей истории.' if items else 'Подходящих упражнений с записанными рабочими подходами нет.'
    if filtered:
        text += '\nПоиск: ' + escape(query)
    await send_text(message, text, buttons.exercise_choices(items, page, filtered=filtered), user_id=user_id)


async def show_progress(message, user_id, kind, anchor, period, *, expanded=False, redraw=True):
    data = facts.load(user_id)
    if kind == 'day':
        group = facts.group_for(data, anchor)
        source, title, label = group['records'], group['title'], None
        records = facts.period_records(source, period, timezone_name=data['timezone'])
        text = view.day_summary(title, records)
        back = ('Типы тренировок', 'an:days:d:0')
    elif kind == 'ex':
        exercise = facts.exercise_for(data, anchor)
        title, label = exercise['name'], facts.weight_label(exercise)
        records = facts.period_records(facts.exercise_records(data, exercise), period, timezone_name=data['timezone'])
        text = view.exercise_summary(exercise, records)
        back = ('Упражнения', 'an:list:0')
    else:
        raise ValueError('Неверный раздел.')
    rows = buttons.periods(f'an:{kind}:{anchor}', period, expanded=expanded)
    if kind == 'ex' and records:
        rows.append([('Все подходы', f'an:sets:{anchor}:{period}:0')])
    rows += [[back], [('Закрыть', 'an:close')]]
    controls = buttons.keyboard(rows)
    # Текст доступен сразу, даже если построение или отправка PNG задерживается.
    await send_text(message, text, controls, user_id=user_id)
    if redraw:
        try:
            picture = await asyncio.wait_for(
                asyncio.to_thread(render_chart, records, title, exercise_label=label), timeout=15)
            if picture:
                await chat.send_picture_card(message, user_id, 'analytics-chart', picture)
            else:
                await chat.hide_card(message.bot, user_id, 'analytics-chart')
        except Exception:
            logger.exception('Analytics preview unavailable (user %s)', user_id)
            await chat.hide_card(message.bot, user_id, 'analytics-chart')
            text += '\nГрафик сейчас недоступен.'
            await send_text(message, text, controls, user_id=user_id)


@router.callback_query(F.data.startswith('an:'))
async def analytics_callback(callback, state, user_id: int):
    await callback.answer()
    chat.activate(user_id)
    parts = callback.data.split(':')
    try:
        action = parts[1]
        if action not in ('search', 'custom'):
            await clear_input(state)
            await chat.hide_card(callback.bot, user_id, 'analytics-prompt')
            await chat.cleanup(callback.bot, user_id, 'analytics-input')
        if action == 'history':
            from handlers.start import show_history_days
            await chat.hide_card(callback.bot, user_id, 'analytics-chart')
            await show_history_days(callback.message, user_id)
        elif action == 'hide':
            await chat.hide_card(callback.bot, user_id, f'report:{int(parts[2])}')
        elif action == 'menu':
            await show_menu(callback.message, user_id, state, fresh=False)
        elif action in ('home', 'close'):
            await close_analytics(callback.bot, user_id)
        elif action in ('list', 'found'):
            await show_exercises(callback.message, state, user_id, parts[2], filtered=action == 'found')
        elif action == 'search':
            if await state.get_state() not in (None, AnalyticsState.search.state):
                await callback.message.answer('Сейчас идёт другой ввод. Выбери упражнение кнопкой или закончи текущий ввод.')
                return
            await state.set_state(AnalyticsState.search)
            await chat.send_card(callback.message, user_id, 'analytics-prompt', 'Введи название упражнения.',
                                 buttons.keyboard([[('Отменить поиск', 'an:list:0')]]), scope='analytics-input')
        elif action == 'days':
            mode = parts[2]
            if mode not in ('r', 'd'):
                raise ValueError('Неверный раздел.')
            groups = [g for g in facts.load(user_id)['groups'] if g['records']]
            page = page_number(parts[3], len(groups))
            await chat.hide_card(callback.bot, user_id, 'analytics-chart')
            await send_text(callback.message, 'Выбери тип тренировки.' if groups else 'Завершённых тренировок пока нет.',
                            buttons.day_choices(groups, mode, page), user_id=user_id)
        elif action == 'report':
            wid = int(parts[2])
            opened = chat.card(user_id, f'report:{wid}')
            if opened and opened[2]:
                return
            data = facts.load(user_id)
            current, previous, _ = facts.comparable(data, wid)
            text = view.summary(current, previous) + '\n' + view.comparison(current, previous)
            achievements = facts.achievements(data, wid)
            if achievements:
                text += '\n\n<b>Личные рекорды</b>\n' + '\n'.join(view.achievement_line(item) for item in achievements)
            history = db.get_history_workout(user_id, wid)
            text += '\n\n' + '\n'.join(presentation.completed_history_chunks(history))
            await chat.send_card(callback.message, user_id, f'report:{wid}', text,
                                 buttons.report_controls(current), scope='analytics')
        elif action in ('day', 'ex'):
            await show_progress(callback.message, user_id, action, int(parts[2]), parts[3])
        elif action == 'periods':
            await show_progress(callback.message, user_id, parts[2], int(parts[3]), parts[4], expanded=True, redraw=False)
        elif action == 'custom':
            if await state.get_state() not in (None, AnalyticsState.period.state):
                await callback.message.answer('Сейчас идёт другой ввод. Свои даты можно ввести после его завершения.')
                return
            kind, anchor, old = parts[2], int(parts[3]), parts[4]
            await show_progress(callback.message, user_id, kind, anchor, old, redraw=False)
            await state.update_data(analytics_target=(kind, anchor, old))
            await state.set_state(AnalyticsState.period)
            await chat.send_card(callback.message, user_id, 'analytics-prompt',
                'Введи даты начала и конца периода.\nНапример: <code>01.09.2026 05.12.2026</code>',
                buttons.keyboard([[('Отменить выбор периода', f'an:{kind}:{anchor}:{old}')]]), scope='analytics-input')
        elif action == 'sets':
            data = facts.load(user_id)
            exercise = facts.exercise_for(data, int(parts[2]))
            period, page = parts[3], int(parts[4])
            records = facts.period_records(facts.exercise_records(data, exercise), period, timezone_name=data['timezone'])
            if page < 0 or page >= len(records):
                raise ValueError('Запись недоступна. Открой упражнение заново.')
            record = records[page]
            text = f"<b>{escape(exercise['name'])}</b> · {escape(record['name'])} · {presentation.format_datetime(record['started_at'], record['timezone'])}"
            for i, occurrence in enumerate(record['occurrences'], 1):
                if len(record['occurrences']) > 1:
                    text += f'\n\nВключение {i}'
                text += '\n' + '\n'.join(escape(line) for line in presentation.grouped_set_lines(occurrence['sets']))
            nav = []
            if page:
                nav.append(('Предыдущая', f'an:sets:{exercise["id"]}:{period}:{page-1}'))
            if page + 1 < len(records):
                nav.append(('Следующая', f'an:sets:{exercise["id"]}:{period}:{page+1}'))
            rows = ([nav] if nav else []) + [[('К упражнению', f'an:ex:{exercise["id"]}:{period}')], [('Закрыть', 'an:close')]]
            await send_text(callback.message, text, buttons.keyboard(rows), user_id=user_id)
        else:
            raise ValueError('Кнопка устарела. Открой аналитику заново.')
    except (ValueError, IndexError, KeyError, sqlite3.Error) as error:
        if not isinstance(error, ValueError):
            logger.exception('Analytics data unavailable (action %s, user %s)', parts[1:2], user_id)
        text = str(error) if isinstance(error, ValueError) else 'Данные сейчас недоступны. Открой аналитику заново.'
        await send_text(callback.message, escape(text), buttons.keyboard([[('В аналитику', 'an:menu')]]), user_id=user_id)
    except Exception:
        logger.exception('Analytics callback failed (action %s, user %s)', parts[1:2], user_id)
        await callback.message.answer('Не удалось открыть аналитику. Попробуй ещё раз.',
                                     reply_markup=buttons.keyboard([[('В аналитику', 'an:menu')]]))


@router.message(AnalyticsState.search, F.text.in_(MENU_TEXTS))
@router.message(AnalyticsState.period, F.text.in_(MENU_TEXTS))
@router.message(AnalyticsState.search, Command('morning', 'evening', 'change_time', 'edit_day', 'programs', 'metrics', 'start', 'cancel', 'exit', 'resume'))
@router.message(AnalyticsState.period, Command('morning', 'evening', 'change_time', 'edit_day', 'programs', 'metrics', 'start', 'cancel', 'exit', 'resume'))
async def leave_analytics_search(message, state, user_id: int):
    await clear_input(state)
    await close_analytics(message.bot, user_id)
    return UNHANDLED


@router.message(AnalyticsState.search, F.text, ~F.text.startswith('/'), ~F.text.in_(MENU_TEXTS))
async def analytics_search(message, state, user_id: int):
    chat.track(message, user_id, 'analytics-input')
    query = message.text.strip()
    if not 2 <= len(query) <= 100:
        await chat.send_card(message, user_id, 'analytics-prompt', 'Введи от 2 до 100 символов названия.',
                             buttons.keyboard([[('Отменить поиск', 'an:list:0')]]), scope='analytics-input')
        return
    await state.update_data(analytics_query=query)
    await clear_input(state)
    await chat.hide_card(message.bot, user_id, 'analytics-prompt')
    await chat.cleanup(message.bot, user_id, 'analytics-input')
    await show_exercises(message, state, user_id, filtered=True)


@router.message(AnalyticsState.period, F.text, ~F.text.startswith('/'), ~F.text.in_(MENU_TEXTS))
async def analytics_period(message, state, user_id: int):
    chat.track(message, user_id, 'analytics-input')
    target = (await state.get_data()).get('analytics_target')
    if not target:
        await show_menu(message, user_id, state)
        return
    kind, anchor, old = target
    try:
        parts = message.text.split()
        if len(parts) != 2:
            raise ValueError('Введи две даты через пробел: 01.09.2026 05.12.2026')
        start, end = [datetime.strptime(p, '%d.%m.%Y').date() for p in parts]
        if start > end:
            raise ValueError('Дата начала должна быть не позже даты конца.')
        period = start.strftime('%Y%m%d') + '_' + end.strftime('%Y%m%d')
        await show_progress(message, user_id, kind, anchor, period)
    except (ValueError, KeyError) as error:
        text = str(error) if isinstance(error, ValueError) and str(error).startswith(('Введи', 'Дата')) else 'Проверь даты. Например: 01.09.2026 05.12.2026'
        await chat.send_card(message, user_id, 'analytics-prompt', text,
            buttons.keyboard([[('Отменить выбор периода', f'an:{kind}:{anchor}:{old}')]]), scope='analytics-input')
        return
    await clear_input(state)
    await chat.hide_card(message.bot, user_id, 'analytics-prompt')
    await chat.cleanup(message.bot, user_id, 'analytics-input')
