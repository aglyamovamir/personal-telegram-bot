# Тексты по готовым расчётам: что изменилось и какие данные неполны.
# Сравнение объёма не доказывает причинность или рост физической силы.
"""Deterministic descriptions; no AI or claims about strength/causation."""
from html import escape
from database.analytics import composition, occurrence_map, measures, weight_label, parse_period, working_sets
from workouts.presentation import format_number as n, format_date, local_datetime, grouped_set_lines


def delta(before, after):
    if before == 0:
        return 'без изменений' if after == 0 else 'сравнение в процентах недоступно: раньше было 0'
    percent = (after - before) * 100 / before
    return f'{percent:+.1f}%'


def elapsed(record):
    start, _ = local_datetime(record['started_at'], record['timezone'])
    end, _ = local_datetime(record['finished_at'], record['timezone'])
    if start is None or end is None:
        return None
    # UTC subtraction is necessary across daylight saving changes.
    from datetime import timezone
    minutes = int((end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds() // 60)
    return f'{minutes // 60} ч {minutes % 60} мин' if 0 <= minutes <= 24 * 60 else None


def summary(current, previous, *, completed=False):
    m = current['metrics']
    title = 'Тренировка завершена 💪' if completed else 'Разбор тренировки ' + current['name']
    lines = [f'<b>{escape(title)}</b>', escape(current['name']) + ' · ' + format_date(current['started_at'], current['timezone'])]
    duration = elapsed(current)
    if duration:
        lines.append('Время между началом и завершением: ' + duration)
    lines += [f"Рабочих подходов: {m['sets']}", f"Повторений: {n(m['reps'])}",
              f"Объём по записанному весу: {n(m['volume'])} кг·повт."]
    if previous:
        old = previous['metrics']
        lines += ['', 'Сравнение с ' + escape(previous['name']) + ' от ' + format_date(previous['started_at'], previous['timezone']),
                  f"Рабочих подходов: {old['sets']} → {m['sets']}",
                  f"Объём: {n(old['volume'])} → {n(m['volume'])} ({delta(old['volume'], m['volume'])})"]
        if composition(current) != composition(previous):
            lines.append('Состав тренировки изменился. Объём учитывает добавленные и убранные упражнения.')
    else:
        lines += ['', 'Предыдущей записи этого дня с достоверной датой нет. Эта запись станет начальной точкой для сравнения.']
    if m['invalid'] or (previous and previous['metrics']['invalid']):
        lines.append('Некорректные числовые значения исключены из расчётов; исходные записи сохранены.')
    return '\n'.join(lines)


def comparison(current, previous, *, short=False):
    old = occurrence_map(previous) if previous else {}
    new = occurrence_map(current)
    lines = []
    keys = list(new) + [key for key in old if key not in new]
    for key in keys:
        after, before = new.get(key), old.get(key)
        name = (after or before)['name']
        title = escape(name) + (f' · включение {key[-1]}' if key[-1] > 1 else '')
        lines.append('\n<b>' + title + '</b>')
        if after is None:
            lines.append('В этой тренировке не записано.')
            continue
        a = measures([after])
        if before is None:
            lines.append('Новая запись в сравнении.' if previous else 'Записанные рабочие подходы:')
        b = measures([before]) if before else None
        if not a['sets']:
            lines.append('Рабочие подходы не записаны.')
            continue
        weight_title = 'Помощь тренажёра: ' if after.get('assistance') else 'Максимальный записанный рабочий вес: '
        reps_title = 'Повторения при этой помощи' if after.get('assistance') else 'Повторения на максимальном весе'
        lines.append(weight_title +
                     (n(b['maximum']) + ' → ' if b else '') + n(a['maximum']) + ' кг')
        if b and not short:
            lines.append(reps_title + ' — было: ' + ' / '.join(map(n, b['maximum_reps'])))
        lines.append(reps_title + (' — стало: ' if b else ': ') + ' / '.join(map(n, a['maximum_reps'])))
        if not short:
            lines += [f"Рабочих подходов: " + (f"{b['sets']} → " if b else '') + str(a['sets']),
                      'Объём: ' + (n(b['volume']) + ' → ' if b else '') + n(a['volume']) + ' кг·повт.']
    return '\n'.join(lines)


def period_label(period):
    parsed = parse_period(period)
    if isinstance(parsed, tuple):
        return ' — '.join(day.strftime('%d.%m.%Y') for day in parsed)
    return {0: 'вся история', 3: '3 месяца', 6: '6 месяцев'}[parsed]


def day_summary(title, records):
    lines = [f'<b>{escape(title)}</b>', f'Тренировок: {len(records)}']
    dated = [r for r in records if r['date']]
    if dated:
        first, last = dated[-1], dated[0]
        field = 'volume' if any(r['metrics']['volume'] for r in dated) else 'reps'
        label, unit = ('Объём', 'кг·повт.') if field == 'volume' else ('Повторения', 'повт.')
        a, b = first['metrics'][field], last['metrics'][field]
        lines += ['', f"{format_date(first['started_at'], first['timezone'])} → {format_date(last['started_at'], last['timezone'])}",
                  f'{label}: <b>{n(a)} → {n(b)}</b> {unit}', delta(a, b)]
        if any(composition(r) != composition(last) for r in dated):
            lines.append('Состав упражнений менялся — объём не равнозначен росту силы.')
    elif not records:
        lines.append('За выбранный период записей нет.')
    lines += ['', 'Только рабочие подходы.']
    if len(dated) != len(records):
        lines.append('Записи без достоверных дат не нанесены на график.')
    return '\n'.join(lines)


def exercise_summary(exercise, records):
    lines = [f"<b>{escape(exercise['name'])}</b>", weight_label(exercise)]
    if not records:
        return '\n'.join(lines + ['За выбранный период записей нет.'])
    dated = [r for r in records if r['date']]
    last = dated[0] if dated else records[0]
    assistance = weight_label(exercise) == 'Помощь тренажёра'
    # Дата разрешает ничью по объёму; ID нужен только при совпадении времени.
    def recent(record):
        return record['date'].timestamp() if record['date'] else float('-inf'), record['id']
    all_sets = [(w, r, record) for record in records for w, r in working_sets(record['occurrences'])]
    best_weight, best_reps, weight_day = max(all_sets, key=lambda item: (
        -item[0] if assistance else item[0], item[1], recent(item[2])))
    field = 'volume' if any(r['metrics']['volume'] for r in records) else 'reps'
    best_day = max(records, key=lambda r: (r['metrics'][field], recent(r)))
    lines += [f'Тренировок: {len(records)}',
              f"Последняя: {format_date(last['started_at'], last['timezone'])}",
              f"{n(last['metrics']['maximum'])} кг · повторения: " + ' / '.join(map(n, last['metrics']['maximum_reps']))]
    if assistance:
        lines += ['', '<b>Наименьшая помощь</b>', f'{n(best_weight)} кг × {n(best_reps)} повт.',
                  format_date(weight_day['started_at'], weight_day['timezone'])]
    else:
        lines += ['', '<b>Лучший день по объёму</b>' if field == 'volume' else '<b>Лучший день по повторениям</b>',
                  format_date(best_day['started_at'], best_day['timezone'])]
        for occurrence in best_day['occurrences']:
            valid = [item for item in occurrence['sets']
                     if working_sets([dict(sets=[item])])]
            lines += [escape(line) for line in grouped_set_lines(valid)]
        unit = 'кг·повт.' if field == 'volume' else 'повт.'
        lines.append(f"Итого: <b>{n(best_day['metrics'][field])}</b> {unit}")
        if best_weight:
            lines += ['', f'<b>Максимальный рабочий вес:</b> {n(best_weight)} кг × {n(best_reps)} повт.',
                      format_date(weight_day['started_at'], weight_day['timezone'])]
    lines += ['', 'Только рабочие подходы. Вес — как записан; без удвоения гантелей и массы тела.']
    if len(dated) != len(records):
        lines.append('Записи без достоверной даты не нанесены на график.')
    return '\n'.join(lines)


def achievement_line(item):
    weight, reps = n(item['weight']), n(item['reps'])
    name = escape(item['name'])
    if item['kind'] == 'assistance':
        value = f'помощь {weight} кг × {reps}'
    elif item['weight'] == 0:
        value = f'{reps} повт.'
    else:
        value = f'{weight} кг × {reps}'
    if item['kind'] == 'reps':
        value += f' (+{n(item["reps"] - item["before"])} повт.)'
    return f'🏆 {name} — <b>{value}</b>'


def completion(current, previous, records, weekly):
    """Текст строится по фактам; здесь нет Telegram, SQL и генерации ИИ."""
    m = current['metrics']
    if not m['sets']:
        return 'Тренировка сохранена. Рабочие подходы не записаны.'
    field = 'volume' if m['volume'] > 0 else 'reps'
    before = previous['metrics'][field] if previous else None
    change = (m[field] - before) * 100 / before if before else None
    kinds = {item['kind'] for item in records}
    reached = weekly and weekly['reached']
    if kinds & {'weight','assistance'}:
        opening = 'Братка, поздравляю с новым весом! 🔥'
    elif 'reps' in kinds:
        opening = 'Братка, побил свой рекорд повторений! 🔥'
    elif reached:
        opening = 'Братка, план на неделю закрыт! 🔥'
    elif change is None:
        opening = 'Братка, начало положено! 💪'
    elif change > 1:
        opening = 'Братка, сегодня сделал больше! 💪'
    elif change < -1:
        opening = 'Братка, сегодня меньше — бывает. Одна тренировка не определяет твой прогресс, продолжаем 🤝'
    else:
        opening = 'Братка, стабильность — залог успеха, продолжай!'
    lines = ['<b>' + opening + '</b>']
    lines += [achievement_line(item) for item in records]
    label = 'Объём' if field == 'volume' else 'Повторения'
    if change is None:
        unit = 'кг·повт.' if field == 'volume' else 'повт.'
        lines.append(f'📊 {label} {n(m[field])} {unit} — пока без сравнения')
    else:
        sign = '📈' if change > 0 else '📉' if change < 0 else '➖'
        percentage = f'{change:+.1f}%'.replace('.', ',') if change else '0%'
        line = f'{sign} {label} <b>{percentage}</b>'
        if change < -1 and reached and not records:
            line += ' — одна тренировка не определяет прогресс 🤝'
        lines.append(line)
    if weekly:
        count, target, streak = weekly['count'], weekly['target'], weekly['streak']
        text = f'🎯 <b>{count}/{target}'
        if count > target:
            text += ' — уже сверх плана!'
        elif count >= target:
            if streak == 3:
                text += ' — план закрыт третью неделю подряд!'
            elif streak == 2:
                text += ' — план закрыт вторую неделю подряд!'
            elif streak > 3:
                ending = 'неделя' if streak % 10 == 1 and streak % 100 != 11 else 'недели' if streak % 10 in (2,3,4) and streak % 100 not in (12,13,14) else 'недель'
                text += f' — план закрыт. Уже {streak} {ending} подряд!'
            else:
                text += ' — план закрыт!'
        else:
            text += ' за неделю'
        lines.append(text + '</b>')
    return '\n'.join(lines)
