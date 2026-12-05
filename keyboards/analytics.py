# Меню аналитики и выбор периода / дня / упражнения.
# В callback передаются короткие числовые ориентиры, а не длинные названия.
"""Small callbacks contain numeric anchors only, never exercise names."""
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from workouts.analytics_presentation import period_label


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows])


def menu():
    return keyboard([
        [('История тренировок', 'an:history')],
        [('Прогресс по тренировкам', 'an:days:d:0')],
        [('Прогресс по упражнениям', 'an:list:0')],
        [('Закрыть', 'an:close')]])


def periods(prefix, selected, *, expanded=False):
    kind, anchor = prefix.split(':')[1:]
    if not expanded:
        return [[('Период: ' + period_label(selected), f'an:periods:{kind}:{anchor}:{selected}')]]
    choices = [(('✓ ' if str(value) == str(selected) else '') + label, f'{prefix}:{value}')
               for value, label in ((3, '3 месяца'), (6, '6 месяцев'), (0, 'Вся история'))]
    choices.append(('Другой период', f'an:custom:{kind}:{anchor}:{selected}'))
    return [choices[:2], choices[2:]]


def day_choices(groups, mode, page=0):
    rows = [[(g['title'], f"an:{'report' if mode == 'r' else 'day'}:{g['records'][0]['id']}" + ('' if mode == 'r' else ':3'))]
            for g in groups[page * 8:(page + 1) * 8]]
    nav = []
    if page:
        nav.append(('←', f'an:days:{mode}:{page-1}'))
    if (page + 1) * 8 < len(groups):
        nav.append(('→', f'an:days:{mode}:{page+1}'))
    if nav:
        rows.append(nav)
    rows += [[('В аналитику', 'an:menu')], [('Закрыть', 'an:close')]]
    return keyboard(rows)


def report_controls(current):
    # Exactly two buttons on the detailed report.
    return keyboard([[(f"График тренировок {current['name'][:60]}", f"an:day:{current['id']}:3")],
                      [('Скрыть разбор', f"an:hide:{current['id']}")]])


def exercise_choices(items, page=0, *, filtered=False):
    rows = [[(item['name'], f"an:ex:{item['id']}:3")] for item in items[page * 8:(page + 1) * 8]]
    nav = []
    prefix = 'an:found' if filtered else 'an:list'
    if page:
        nav.append(('←', f'{prefix}:{page-1}'))
    if (page + 1) * 8 < len(items):
        nav.append(('→', f'{prefix}:{page+1}'))
    if nav:
        rows.append(nav)
    rows += [[('Найти упражнение', 'an:search')], [('В аналитику', 'an:menu')], [('Закрыть', 'an:close')]]
    return keyboard(rows)
