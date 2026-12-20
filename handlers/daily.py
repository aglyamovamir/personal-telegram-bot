# Диалоги утренних / вечерних метрик, смены времени и редактирования дневника.
# FSM хранит временный ввод; законченный ответ записывается в SQLite до экспорта.
import asyncio
import logging
from datetime import datetime, timedelta
from html import escape
from uuid import uuid4

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import chat
from database import metrics, recovery
from database.db import get_active_workout, save_user_settings, user_today
from google_sheets import export_enabled, safe_sync_daily_metrics, sync_restored
from scheduler import reminder_status, reschedule_notifications
from states.daily import DailyEditState, DailyScheduleState, DailySurveyState, MetricSettingsState

router = Router()


def parse_clock_time(value):
    # Время на часах: 24:00 уже недопустимо.
    hour, minute = map(int, value.split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError
    return hour, minute


def controls(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


def day_label(day):
    return datetime.fromisoformat(day).strftime('%d.%m.%Y')


async def survey_summary(message, state, user_id, day, period):
    saved = metrics.run(user_id, day, period)
    values = metrics.answers(user_id, day, period)
    icon = '☀️' if period == 'morning' else '🌙'
    lines = [f'<b>{icon} {metrics.PERIODS[period]} · {day_label(day)}</b>']
    for item in saved['questions']:
        q = metrics.question(user_id, item['id'])
        if q['id'] in values:
            lines.append(escape(q['name']) + ': ' + escape(metrics.format_value(q, values[q['id']])))
    buttons = [[('Исправить', f'mt:edit:{period}:{day}')]]
    if any(q['id'] not in values for q in metrics.questions(user_id, period)):
        buttons.append([('Заполнить новые вопросы', f'mt:extra:{period}:{day}')])
    if get_active_workout(user_id):
        buttons.append([('Продолжить тренировку', 'resumetraining')])
    metrics.complete(user_id, day, period)
    chat.activate(user_id)
    # Сначала доставляем итог. При ошибке доставки переписка остаётся.
    await chat.send_card(message, user_id, f'daily:{day}:{period}', '\n'.join(lines), controls(buttons))
    if (await state.get_data()).get('metric_edit'):
        await chat.hide_card(message.bot,user_id,'daily-editor')
    await state.clear()
    await chat.cleanup(message.bot, user_id, f'daily:{saved["id"]}')
    await asyncio.to_thread(safe_sync_daily_metrics,user_id,day)


async def ask_next(message, state, user_id):
    data = await state.get_data()
    saved = metrics.run(user_id, data['metric_date'], data['metric_period'])
    values = metrics.answers(user_id, saved['date'], saved['period'])
    editing = data.get('metric_edit')
    q = next((q for q in saved['questions'] if q['id'] == editing), None) if editing else next(
        (q for q in saved['questions'] if q['id'] not in values), None)
    if q is None:
        await survey_summary(message, state, user_id, saved['date'], saved['period'])
        return
    token = uuid4().hex[:8]
    await state.update_data(metric_question=q['id'], metric_run=saved['id'], metric_token=token)
    await state.set_state(DailySurveyState.answer)
    scope = f'daily:{saved["id"]}'
    chat.track(message, user_id, scope)
    prefix = f'mt:answer:{saved["id"]}:{q["id"]}:{token}:'
    prompt, rows = answer_controls(q, prefix)
    await message.answer(escape(prompt), parse_mode='HTML', reply_markup=controls(rows) if rows else None)


def answer_controls(q, prefix):
    rows = []
    hint = ''
    if q['kind'] == 'scale':
        low, high = int(q['minimum']), int(q['maximum'])
        if high - low < 10:
            choices = [(str(n), prefix + str(n)) for n in range(low, high + 1)]
            rows = [choices[i:i+5] for i in range(0, len(choices), 5)]
        hint = f'\nОт {low} до {high}.'
    elif q['kind'] == 'boolean':
        rows = [[('Да', prefix + '1'), ('Нет', prefix + '0')]]
    elif not q['builtin']:
        hint = '\n' + {'number': 'Введи число, например 67,5.',
                      'time': 'Время: ЧЧ:ММ, например 07:30.',
                      'duration': 'Длительность: ЧЧ:ММ, например 1:30.',
                      'text': 'Введи ответ текстом.'}.get(q['kind'], '')
    if not q['required']:
        rows.append([('Нет данных', prefix + 'skip')])
    return q['prompt'] + hint, rows


async def start_survey(message, state, user_id, period, day=None, *, extend=False):
    metrics.ensure(user_id)
    today = user_today(user_id)
    older = metrics.unfinished(user_id, period)
    if day is None and older and older != today:
        chat.activate(user_id)
        await message.answer(f'Остался незавершённый опрос за {day_label(older)}. Что заполним?',
            reply_markup=controls([[('Продолжить прежний', f'mt:resume:{period}:{older}')],
                                   [('Начать сегодняшний', f'mt:resume:{period}:{today}')]]))
        return
    day = day or today
    saved = metrics.run(user_id, day, period, extend=extend, refresh=True)
    if not saved['questions']:
        chat.activate(user_id)
        await message.answer('В этом опросе пока нет вопросов. Добавим?',
            reply_markup=controls([[('Добавить вопрос', f'mx:add:{period}')]]))
        return
    await state.clear()
    await state.update_data(metric_date=day, metric_period=period)
    if saved['completed'] and not extend:
        await survey_summary(message, state, user_id, day, period)
        return
    chat.track(message, user_id, f'daily:{saved["id"]}')
    await ask_next(message, state, user_id)


@router.message(Command('morning'))
async def morning_start(message: Message, state: FSMContext, user_id: int):
    await start_survey(message, state, user_id, 'morning')


@router.message(Command('evening'))
async def evening_start(message: Message, state: FSMContext, user_id: int):
    await start_survey(message, state, user_id, 'evening')


async def accept_answer(message, state, user_id, text, *, missing=False):
    data = await state.get_data()
    metrics.save_answer(user_id, data['metric_date'], data['metric_period'],
                        data['metric_question'], text, missing=missing)
    if data.get('metric_edit'):
        await survey_summary(message, state, user_id, data['metric_date'], data['metric_period'])
    else:
        await ask_next(message, state, user_id)


@router.message(DailySurveyState.answer, F.text, ~F.text.startswith('/'),
                ~F.text.in_({'🌅 Утро','🌙 Вечер','🏋️ Тренировка','📊 Аналитика','Мои программы','🗂 Мои программы'}))
async def survey_answer(message: Message, state: FSMContext, user_id: int):
    data = await state.get_data()
    chat.track(message, user_id, f'daily:{data["metric_run"]}')
    try:
        await accept_answer(message, state, user_id, message.text)
    except ValueError as error:
        await message.answer(str(error))


@router.callback_query(F.data.startswith('mt:'))
async def survey_callback(callback: CallbackQuery, state: FSMContext, user_id: int):
    parts = callback.data.split(':')
    action = parts[1]
    try:
        if action == 'answer':
            data = await state.get_data()
            if (len(parts) != 6 or await state.get_state() != DailySurveyState.answer.state
                    or str(data.get('metric_run')) != parts[2] or str(data.get('metric_question')) != parts[3]
                    or data.get('metric_token') != parts[4]):
                await callback.answer('Этот вопрос уже пройден. Открой опрос заново.', show_alert=True)
                return
            await callback.answer()
            chat.activate(user_id, f'daily:{data["metric_run"]}')
            await accept_answer(callback.message, state, user_id, parts[5], missing=parts[5] == 'skip')
            return
        await callback.answer()
        period, day = parts[2], parts[3]
        if action in ('resume','extra'):
            await start_survey(callback.message, state, user_id, period, day, extend=action == 'extra')
        elif action == 'edit':
            saved = metrics.run(user_id, day, period)
            buttons = [[(metrics.question(user_id, q['id'])['name'], f'mt:question:{period}:{day}:{q["id"]}')]
                       for q in saved['questions']]
            chat.activate(user_id)
            await chat.send_card(callback.message, user_id, 'daily-editor',
                                 'Какой показатель исправить?', controls(buttons))
        elif action == 'question':
            saved = metrics.run(user_id, day, period)
            qid = int(parts[4])
            if qid not in {q['id'] for q in saved['questions']}:
                raise ValueError('Вопрос недоступен в этом опросе.')
            await state.clear()
            await state.update_data(metric_date=day, metric_period=period, metric_edit=qid)
            await ask_next(callback.message, state, user_id)
    except (ValueError, KeyError, IndexError) as error:
        await callback.message.answer(str(error) if isinstance(error, ValueError) else 'Открой опрос заново.')


@router.message(Command('metrics'))
async def metrics_menu(message: Message, state: FSMContext, user_id: int):
    chat.activate(user_id)
    await state.clear()
    metrics.ensure(user_id)
    await chat.send_card(message, user_id, 'metric-settings',
        '<b>Мои показатели</b>\nВыбери опрос. В нём можно добавить вопросы, убрать лишние и изменить порядок.',
        controls([[('☀️ Утро','mx:list:morning'),('🌙 Вечер','mx:list:evening')]]))


async def settings_list(message, user_id, period):
    rows = [[(f'{i}. {q["name"]}', f'mx:item:{period}:{q["id"]}')]
            for i, q in enumerate(metrics.questions(user_id, period), 1)]
    rows += [[('Добавить вопрос', f'mx:add:{period}')],
             [('Утро / вечер', 'mx:menu')]]
    await chat.send_card(message, user_id, 'metric-settings',
        f'<b>{metrics.PERIODS[period]} — мои вопросы</b>\nНажми вопрос, чтобы изменить порядок или убрать его.',
        controls(rows))


async def settings_item(message, user_id, period, qid):
    q = metrics.question(user_id, qid)
    text = f'<b>{escape(q["name"])}</b>\n{escape(q["prompt"])}\nТип: {metrics.KINDS[q["kind"]]}'
    if q['unit']:
        text += '\nЕдиница: ' + escape(q['unit'])
    if q['kind'] == 'scale':
        text += f'\nШкала: {int(q["minimum"])}–{int(q["maximum"])}'
    rows = [[('↑ Выше', f'mx:up:{period}:{qid}'), ('↓ Ниже', f'mx:down:{period}:{qid}')],
            [('Убрать из опроса', f'mx:remove:{period}:{qid}')]]
    if not q['builtin']:
        rows += [[('Название', f'mx:edit:{period}:{qid}:name'), ('Текст вопроса', f'mx:edit:{period}:{qid}:prompt')],
                 [('Тип', f'mx:edit:{period}:{qid}:kind'), ('Единица', f'mx:edit:{period}:{qid}:unit')]]
        if q['kind'] == 'scale':
            rows.append([('Границы шкалы', f'mx:edit:{period}:{qid}:bounds')])
    else:
        text += '\nГотовый вопрос: формулировка и формат закреплены.'
    rows.append([('К списку', f'mx:list:{period}')])
    await chat.send_card(message, user_id, 'metric-settings', text, controls(rows))


def type_buttons(period, prefix='mx:kind'):
    return [[(label, f'{prefix}:{period}:{kind}')] for kind, label in metrics.KINDS.items() if kind != 'nutrition']


async def finish_creation(message, state, user_id, draft):
    qid = metrics.create_question(user_id, draft['name'], draft['prompt'], draft['kind'],
                                 draft.get('unit',''), draft.get('minimum'), draft.get('maximum'))
    metrics.configure(user_id, draft['period'], qid, 'add')
    await state.clear()
    await settings_item(message, user_id, draft['period'], qid)


@router.callback_query(F.data.startswith('mx:'))
async def settings_callback(callback: CallbackQuery, state: FSMContext, user_id: int):
    await callback.answer()
    chat.activate(user_id)
    parts = callback.data.split(':')
    action = parts[1]
    try:
        if action == 'menu':
            await metrics_menu(callback.message, state, user_id)
            return
        period = parts[2]
        if period not in metrics.PERIODS:
            raise ValueError('Неизвестный опрос.')
        if action == 'list':
            await settings_list(callback.message, user_id, period)
        elif action == 'item':
            await settings_item(callback.message, user_id, period, int(parts[3]))
        elif action in ('up','down','remove','use'):
            qid = int(parts[3])
            metrics.configure(user_id, period, qid, 'add' if action == 'use' else action)
            await settings_list(callback.message, user_id, period)
        elif action == 'add':
            await chat.send_card(callback.message, user_id, 'metric-settings', 'Откуда добавить вопрос?',
                controls([[('Готовые вопросы', f'mx:catalog:{period}:ready:0')],
                          [('Мои вопросы', f'mx:catalog:{period}:mine:0')],
                          [('Создать свой', f'mx:new:{period}')], [('Назад', f'mx:list:{period}')]]))
        elif action == 'catalog':
            used = {q['id'] for q in metrics.questions(user_id, period)}
            choices = [q for q in metrics.questions(user_id) if bool(q['builtin']) == (parts[3] == 'ready') and q['id'] not in used]
            page = max(0, int(parts[4]))
            rows = [[(q['name'], f'mx:use:{period}:{q["id"]}')] for q in choices[page*8:page*8+8]]
            nav = []
            if page:
                nav.append(('←', f'mx:catalog:{period}:{parts[3]}:{page-1}'))
            if len(choices) > (page+1)*8:
                nav.append(('→', f'mx:catalog:{period}:{parts[3]}:{page+1}'))
            if nav:
                rows.append(nav)
            rows.append([('Назад', f'mx:add:{period}')])
            await chat.send_card(callback.message, user_id, 'metric-settings',
                                 'Выбери вопрос.' if choices else 'Доступных вопросов пока нет.', controls(rows))
        elif action == 'new':
            await state.set_state(MetricSettingsState.value)
            await state.set_data({'metric_draft': {'period': period}, 'metric_field': 'name'})
            await callback.message.answer('Короткое название показателя? Например: Энергия.')
        elif action == 'kind':
            data = await state.get_data()
            draft = data.get('metric_draft')
            if not draft or draft['period'] != period or data.get('metric_field') != 'kind':
                raise ValueError('Создай вопрос заново.')
            kind = parts[3]
            if kind not in metrics.KINDS or kind == 'nutrition':
                raise ValueError('Неизвестный тип.')
            draft['kind'] = kind
            if kind in ('number','scale'):
                field = 'bounds' if kind == 'scale' else 'unit'
                await state.update_data(metric_draft=draft, metric_field=field)
                text = ('Введи границы шкалы двумя целыми числами, например: 1 5.'
                        if field == 'bounds' else 'Единица измерения? Например: кг. Или отправь «-», если она не нужна.')
                await callback.message.answer(text)
            else:
                await finish_creation(callback.message, state, user_id, draft)
        elif action == 'edit':
            qid, field = int(parts[3]), parts[4]
            metrics.question(user_id, qid)
            await state.set_state(MetricSettingsState.value)
            await state.set_data({'metric_edit_setting': {'period': period,'qid': qid,'field': field}})
            if field == 'kind':
                await callback.message.answer('Выбери тип. После первых ответов формат менять нельзя.',
                    reply_markup=controls(type_buttons(period, prefix='mx:setkind')))
            else:
                hint = {'name':'Новое название?', 'prompt':'Новая формулировка вопроса?',
                        'unit':'Единица? Отправь «-», чтобы оставить без единицы.',
                        'bounds':'Две целые границы шкалы, например: 1 5.'}[field]
                await callback.message.answer(hint)
        elif action == 'setkind':
            data = await state.get_data()
            editing = data.get('metric_edit_setting')
            if not editing or editing['period'] != period or editing['field'] != 'kind':
                raise ValueError('Открой настройку типа заново.')
            metrics.edit_question(user_id, editing['qid'], 'kind', parts[3])
            await state.clear()
            await settings_item(callback.message, user_id, period, editing['qid'])
    except (ValueError, KeyError, IndexError) as error:
        await callback.message.answer(str(error) if isinstance(error, ValueError) else 'Открой «Мои показатели» заново.')


@router.message(MetricSettingsState.value, F.text, ~F.text.startswith('/'))
async def settings_value(message: Message, state: FSMContext, user_id: int):
    data = await state.get_data()
    text = message.text.strip()
    try:
        editing = data.get('metric_edit_setting')
        if editing:
            value = text
            if editing['field'] == 'bounds':
                value = tuple(map(int, text.split()))
                if len(value) != 2:
                    raise ValueError('Нужны две границы.')
            elif editing['field'] == 'unit' and text == '-':
                value = ''
            elif editing['field'] == 'kind':
                raise ValueError('Выбери тип кнопкой.')
            metrics.edit_question(user_id, editing['qid'], editing['field'], value)
            await state.clear()
            await settings_item(message, user_id, editing['period'], editing['qid'])
            await asyncio.to_thread(safe_sync_daily_metrics,user_id,user_today(user_id))
            return
        draft, field = data['metric_draft'], data['metric_field']
        if field == 'name':
            if not text or len(text) > 60:
                raise ValueError('Название — от 1 до 60 символов.')
            draft['name'] = text
            await state.update_data(metric_draft=draft, metric_field='prompt')
            await message.answer('Как сформулировать вопрос? Например: Как оценишь свою энергию?')
        elif field == 'prompt':
            if not text or len(text) > 500:
                raise ValueError('Вопрос — от 1 до 500 символов.')
            draft['prompt'] = text
            await state.update_data(metric_draft=draft, metric_field='kind')
            await message.answer('Какой ответ нужен?', reply_markup=controls(type_buttons(draft['period'])))
        elif field == 'bounds':
            parts = text.split()
            if len(parts) != 2:
                raise ValueError('Введи две целые границы, например: 1 5.')
            low, high = map(int, parts)
            if low >= high:
                raise ValueError('Вторая граница должна быть больше первой.')
            draft.update(minimum=low, maximum=high)
            await state.update_data(metric_draft=draft, metric_field='unit')
            await message.answer('Единица измерения? Или отправь «-», если она не нужна.')
        elif field == 'unit':
            draft['unit'] = '' if text == '-' else text
            await finish_creation(message, state, user_id, draft)
    except (ValueError, KeyError) as error:
        await message.answer(str(error) if isinstance(error, ValueError) else 'Открой «Мои показатели» заново.')

@router.message(Command("change_time"))
async def change_time_start(message: Message, state: FSMContext, user_id: int):
    await state.set_state(DailyScheduleState.morning_time)
    await message.answer(reminder_status(user_id) + "\n\nВо сколько присылать утренний опрос? Например, 07:30.",
                         reply_markup=controls([[('Оставить как есть', 'schedule:keep')]]))


@router.callback_query(DailyScheduleState.morning_time, F.data == 'schedule:keep')
async def keep_schedule(callback: CallbackQuery, state: FSMContext, user_id: int):
    await state.clear()
    await callback.answer()
    await callback.message.edit_text(reminder_status(user_id))


@router.message(DailyScheduleState.morning_time)
async def schedule_morning_time(message: Message, state: FSMContext):
    value = (message.text or "").strip()

    try:
        parse_clock_time(value)
    except (ValueError, AttributeError):
        await message.answer(
            "Не понял время.\n"
            "Введи в формате ЧЧ:ММ, например: 07:30"
        )
        return

    await state.update_data(morning_time=value)
    await state.set_state(DailyScheduleState.evening_time)

    await message.answer(
        "Во сколько присылать вечерний опрос?\n"
        "Например: 22:00"
    )


@router.message(DailyScheduleState.evening_time)
async def schedule_evening_time(message: Message, state: FSMContext, user_id: int):
    value = (message.text or "").strip()

    try:
        parse_clock_time(value)
    except (ValueError, AttributeError):
        await message.answer(
            "Не понял время.\n"
            "Введи в формате ЧЧ:ММ, например: 22:00"
        )
        return

    data = await state.get_data()

    save_user_settings(
        user_id=user_id,
        morning_time=data["morning_time"],
        evening_time=value,
    )
    reschedule_notifications(message.bot, user_id)
    await state.clear()
    await message.answer("✅ Расписание сохранено!\n\n" + reminder_status(user_id))


@router.message(Command('edit_day'))
async def edit_day_start(message: Message, state: FSMContext, user_id: int):
    scope = 'edit:' + uuid4().hex
    await state.set_data({'edit_scope': scope, 'changes': set()})
    await state.set_state(DailyEditState.date)
    chat.track(message, user_id, scope)
    arg = message.text.split(maxsplit=1)
    if len(arg) == 2:
        await open_day(message, state, user_id, arg[1])
        return
    await date_prompt(message, state, user_id)


async def editor_panel(message, state, user_id, text, rows):
    token = uuid4().hex[:10]
    await state.update_data(edit_token=token)
    buttons = [[(label, f'ed:{token}:{action}') for label, action in row] for row in rows]
    await chat.send_card(message, user_id, 'day-editor', text, controls(buttons))


async def date_prompt(message, state, user_id, error=''):
    await editor_panel(message, state, user_id,
        error + '<b>✏️ Исправить или заполнить день</b>\nВыбери день или пришли дату в формате ДД.ММ.ГГГГ.',
        [[('Сегодня', 'today'), ('Вчера', 'yesterday')], [('Закрыть', 'done')]])


def day_answers(user_id, day):
    return {period: metrics.answers(user_id, day, period) for period in metrics.PERIODS}


def day_fields(user_id, answers):
    # Сохраняем номера 1–9. Дополнительно показываем личные и архивные ответы.
    catalog = metrics.questions(user_id)
    fields = [(metrics.BASE_PERIOD[q['code']], q) for q in catalog if q['code'] in metrics.BASE_PERIOD]
    for period in metrics.PERIODS:
        ids = {q['id'] for q in metrics.questions(user_id, period)}
        ids.update(answers[period])
        fields.extend((period, q) for q in catalog
                      if q['id'] in ids and metrics.BASE_PERIOD.get(q['code']) != period)
    return fields


def field_name(period, q):
    if metrics.BASE_PERIOD.get(q['code']) == period:
        return q['name']
    return q['name'] + (' · утро' if period == 'morning' else ' · вечер')


def short_value(q, values):
    if q['id'] not in values:
        return '—'
    text = ' '.join(metrics.format_value(q, values[q['id']]).split())
    return text if len(text) <= 52 else text[:51] + '…'


async def open_day(message, state, user_id, text):
    try:
        day = datetime.strptime(text.strip(), '%d.%m.%Y').date().isoformat()
    except ValueError:
        await date_prompt(message, state, user_id, 'Не понял дату. Например, 05.12.2026.\n')
        return
    if day > user_today(user_id):
        await date_prompt(message, state, user_id, 'Выбери сегодняшний или прошедший день.\n')
        return
    initial = day_answers(user_id, day)
    fields = day_fields(user_id, initial)
    await state.update_data(selected_date=day, fields=fields, initial=initial, page=0)
    await edit_menu(message, state, user_id)


async def edit_menu(message, state, user_id, error=''):
    data = await state.get_data()
    day, fields, page = data['selected_date'], data['fields'], data['page']
    await state.set_state(DailyEditState.field)
    values = day_answers(user_id, day)
    rows = []
    for i, (period, q) in enumerate(fields[page:page+10], page+1):
        label = f'{i}. {field_name(period, q)} · {short_value(q, values[period])}'
        rows.append([(label, f'pick:{i}')])
    nav = []
    if page:
        nav.append(('←', 'prev'))
    if page+10 < len(fields):
        nav.append(('→', 'next'))
    if nav:
        rows.append(nav)
    if any(q['id'] not in values[period] for period, q in fields):
        rows.append([('Заполнить пропуски', 'fill')])
    rows.append([('✅ Готово' if data['changes'] else 'Закрыть', 'done')])
    text = (f'<b>✏️ {day_label(day)}</b>\nВыбери показатель. Ответы сохраняются сразу.\n'
            'Можно прислать несколько строк одним сообщением, например\n<code>4 85\n8 6500</code>')
    await editor_panel(message, state, user_id, text + error, rows)


async def edit_question(message, state, user_id, queue, error=''):
    if not queue:
        await edit_menu(message, state, user_id)
        return
    data = await state.get_data()
    period, q = data['fields'][queue[0]-1]
    prompt, rows = answer_controls(q, 'set:')
    if len(queue) > 1:
        rows.append([('Оставить как есть', 'pass')])
    rows.append([('К показателям', 'back'), ('Готово', 'done')])
    await state.update_data(queue=queue)
    await state.set_state(DailyEditState.value)
    await editor_panel(message, state, user_id,
        f'<b>{day_label(data["selected_date"])} · {escape(field_name(period, q))}</b>\n'
        + escape(prompt) + error, rows)


async def apply_edits(message, state, user_id, entries):
    data = await state.get_data()
    changes = data['changes'].copy()
    updates = {}
    for index, text in entries:
        if not 1 <= index <= len(data['fields']):
            raise ValueError('Выбери номер из списка.')
        period, q = data['fields'][index-1]
        key = (period, q['id'])
        if key in updates:
            raise ValueError('Укажи каждый показатель один раз.')
        updates[key] = text
        changes.add(index)
    metrics.edit_answers(user_id, data['selected_date'], updates)
    await state.update_data(changes=changes)
    if await state.get_state() == DailyEditState.value.state:
        await edit_question(message, state, user_id, data['queue'][1:])
    else:
        await edit_menu(message, state, user_id)


async def finish_day_edit(message, state, user_id, *, closing=False):
    data = await state.get_data()
    if closing:
        chat.remember(user_id, data['edit_scope'], message)
    day = data.get('selected_date')
    if data['changes']:
        lines = [f'<b>✅ Показатели за {day_label(day)}</b>']
        values = day_answers(user_id, day)
        for index in sorted(data['changes']):
            period, q = data['fields'][index-1]
            before = short_value(q, data['initial'][period])
            after = short_value(q, values[period])
            if data['initial'][period].get(q['id'], ...) != values[period].get(q['id'], ...):
                lines.append(escape(f'{field_name(period, q)} · {before} → {after}'))
        if len(lines) == 1:
            lines.append('Значения не изменились.')
        if export_enabled(user_id) and not await asyncio.to_thread(safe_sync_daily_metrics, user_id, day):
            lines.append('Бот сохранил ответы. Google Таблицы не обновились.')
        await chat.send_card(message, user_id, f'edit-result:{day}', '\n'.join(lines))
    await state.clear()
    await chat.hide_card(message.bot, user_id, 'day-editor')
    await chat.cleanup(message.bot, user_id, data['edit_scope'])


@router.message(DailyEditState.date, F.text, ~F.text.startswith('/'))
@router.message(DailyEditState.field, F.text, ~F.text.startswith('/'))
@router.message(DailyEditState.value, F.text, ~F.text.startswith('/'))
async def edit_day_input(message: Message, state: FSMContext, user_id: int):
    data = await state.get_data()
    chat.track(message, user_id, data['edit_scope'])
    current = await state.get_state()
    text = message.text.strip()
    if current == DailyEditState.date.state:
        await open_day(message, state, user_id, text)
        return
    try:
        if current == DailyEditState.value.state:
            await apply_edits(message, state, user_id, [(data['queue'][0], text)])
        elif text.isdecimal() and 1 <= int(text) <= len(data['fields']):
            await edit_question(message, state, user_id, [int(text)])
        else:
            entries = []
            for line in text.splitlines():
                parts = line.split(maxsplit=1)
                if len(parts) != 2 or not parts[0].isdecimal():
                    raise ValueError('Пришли номер и значение в каждой строке.')
                entries.append((int(parts[0]), parts[1]))
            if not entries:
                raise ValueError('Выбери показатель.')
            await apply_edits(message, state, user_id, entries)
    except ValueError as exc:
        error = '\n\n⚠️ ' + escape(str(exc))
        if current == DailyEditState.value.state:
            await edit_question(message, state, user_id, data['queue'], error)
        else:
            await edit_menu(message, state, user_id, error)


@router.callback_query(F.data.startswith('ed:'))
async def edit_day_button(callback: CallbackQuery, state: FSMContext, user_id: int):
    data = await state.get_data()
    parts = callback.data.split(':')
    current = await state.get_state()
    if len(parts) < 3 or parts[1] != data.get('edit_token') or not current or not current.startswith('DailyEditState:'):
        await callback.answer('Открой /edit_day заново.')
        return
    await callback.answer()
    action, message = parts[2], callback.message
    if action == 'done':
        await finish_day_edit(message, state, user_id)
    elif current == DailyEditState.date.state and action in ('today', 'yesterday'):
        date = datetime.fromisoformat(user_today(user_id)) - timedelta(days=int(action == 'yesterday'))
        await open_day(message, state, user_id, date.strftime('%d.%m.%Y'))
    elif current == DailyEditState.field.state:
        if action == 'pick' and len(parts) == 4 and parts[3].isdecimal() and 1 <= int(parts[3]) <= len(data['fields']):
            await edit_question(message, state, user_id, [int(parts[3])])
        elif action == 'fill':
            values = day_answers(user_id, data['selected_date'])
            queue = [i for i, (period, q) in enumerate(data['fields'], 1) if q['id'] not in values[period]]
            await edit_question(message, state, user_id, queue)
        elif action in ('next', 'prev'):
            page = data['page'] + (10 if action == 'next' else -10)
            if 0 <= page < len(data['fields']):
                await state.update_data(page=page)
                await edit_menu(message, state, user_id)
    elif current == DailyEditState.value.state:
        if action == 'back':
            await edit_menu(message, state, user_id)
        elif action == 'pass':
            await edit_question(message, state, user_id, data['queue'][1:])
        elif action == 'set' and len(parts) == 4:
            try:
                await apply_edits(message, state, user_id, [(data['queue'][0], None if parts[3] == 'skip' else parts[3])])
            except ValueError as exc:
                await edit_question(message, state, user_id, data['queue'], '\n\n⚠️ ' + escape(str(exc)))


@router.message(Command('restore'))
async def restore_preview(message: Message, state: FSMContext, user_id: int):
    if await state.get_state():
        await message.answer('Сначала закончи текущий ввод.')
        return
    if not export_enabled(user_id):
        await message.answer('Восстановление доступно только владельцу с настроенной выгрузкой в Google Таблицы.')
        return
    text = message.text.partition('\n')[2]
    try:
        fingerprint, preview = recovery.restore(user_id, text)
    except (ValueError, KeyError) as error:
        await message.answer(f'Данные не изменены. {error}')
        return
    token = uuid4().hex[:12]
    await state.update_data(restore_token=token, restore_text=text, restore_fingerprint=fingerprint)
    await message.answer(preview, reply_markup=controls([
        [('Восстановить', f'restore:{token}:yes'), ('Отмена', f'restore:{token}:no')]]))


@router.callback_query(F.data.startswith('restore:'))
async def restore_confirm(callback: CallbackQuery, state: FSMContext, user_id: int):
    data = await state.get_data()
    parts = callback.data.split(':')
    if (len(parts) != 3 or parts[1] != data.get('restore_token') or await state.get_state()
            or not export_enabled(user_id)):
        await callback.answer('Подтверждение недоступно.')
        return
    await callback.answer()
    await state.clear()
    if parts[2] != 'yes':
        await callback.message.edit_text('Восстановление отменено.')
        return
    try:
        days, wid = await asyncio.to_thread(recovery.restore, user_id, data['restore_text'],
                                            confirm=data['restore_fingerprint'])
    except ValueError as error:
        await callback.message.edit_text(f'Данные не изменены. {error}')
        return
    except Exception as error:
        logging.warning('Recovery failed before export: %s', type(error).__name__)
        await callback.message.edit_text('Ошибка сохранения. Проверь базу и резервную копию.')
        return
    try:
        await asyncio.to_thread(sync_restored, user_id, days, wid)
    except Exception as error:
        logging.warning('Recovery export failed: %s', type(error).__name__)
        result = ('SQLite сохранена. Не удалось подтвердить все записи в Google Таблицах. '
                  'Повтори исходную команду для сверки без дублирования подходов.')
    else:
        result = f'✅ Дней проверено {len(days)}. Тренировка и показатели сверены с Google Таблицами.'
    await callback.message.edit_text(result)
