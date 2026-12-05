# Расчёты только по завершённым тренировкам выбранного владельца.
# Вес учитывается как записан: без удвоения гантелей и добавления массы тела.
"""Аналитика завершённых фактов и личные настройки достижений."""
from calendar import monthrange
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from database import db, catalog
from workouts.presentation import local_datetime, workout_zone


def number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def measures(occurrences):
    sets, invalid = [], 0
    for occurrence in occurrences:
        for item in occurrence['sets']:
            if item['is_warmup']:
                continue
            weight, reps = number(item['weight']), number(item['reps'])
            if weight is None or reps is None or weight < 0 or reps <= 0:
                invalid += 1
                continue
            sets.append((weight, reps, bool(occurrence.get('assistance'))))
    choose = min if sets and all(a for _, _, a in sets) else max
    maximum = choose((w for w, _, _ in sets), default=None)
    return dict(sets=len(sets), reps=sum((r for _, r, _ in sets), Decimal(0)),
                volume=sum((w * r for w, r, assistance in sets if not assistance), Decimal(0)), maximum=maximum,
                maximum_reps=[r for w, r, _ in sets if w == maximum], invalid=invalid)


def load(user_id):
    """Only owned completed rows can enter the dataset, including legacy facts."""
    groups = db.get_history_days(user_id)
    with db._connection() as c:
        c.execute('BEGIN')
        zone = db._user(c, user_id)['timezone']
        metadata = {}
        for eid, external, en, ru, equipment, bodyweight in c.execute(
                'SELECT id,external_id,name_en,name_ru,equipment,is_bodyweight FROM exercises'):
            metadata[external] = dict(id=eid, name=catalog.names(external, ru, en)[0],
                                      equipment=equipment, bodyweight=bool(bodyweight))
        records = {}
        for wid, label, started, finished in c.execute(
                'SELECT id,workout_type,started_at,finished_at FROM workouts WHERE user_id=? AND finished_at IS NOT NULL',
                (user_id,)).fetchall():
            occurrences = db._history_occurrences(c, wid)
            for occurrence in occurrences:
                occurrence['assistance'] = assisted(occurrence['exercise_id'])
            local, _ = local_datetime(started, zone)
            record = dict(id=wid, name=label, started_at=started, finished_at=finished,
                          date=local, timezone=zone, occurrences=occurrences,
                          metrics=measures(occurrences))
            records[wid] = record
    for group in groups:
        group['records'] = [records[row[0]] for row in group['workouts'] if row[0] in records]
        for record in group['records']:
            record['group_key'] = group['key']
            record['group_title'] = group['title']
    return dict(groups=groups, records=records, catalog=metadata, timezone=zone)


def group_for(data, workout_id):
    if workout_id not in data['records']:
        raise db.WorkoutAccessError('Тренировка недоступна или ещё не завершена.')
    group = next((g for g in data['groups'] if any(r['id'] == workout_id for r in g['records'])), None)
    if group is None:
        raise db.WorkoutAccessError('История этого дня больше недоступна.')
    return group


def breakdown(data, workout_id):
    group = group_for(data, workout_id)
    records = group['records']  # same date ordering and day identity as History
    index = next(i for i, r in enumerate(records) if r['id'] == workout_id)
    current = records[index]
    previous = next((r for r in records[index + 1:] if r['date'] is not None), None) if current['date'] else None
    return current, previous


def occurrence_map(record):
    counts, result = Counter(), {}
    for occurrence in record['occurrences']:
        identity = ('catalog', occurrence['exercise_id']) if occurrence['exercise_id'] else ('legacy', occurrence['name'])
        counts[identity] += 1
        result[(*identity, counts[identity])] = occurrence
    return result


def composition(record):
    return Counter((o['exercise_id'] or ('legacy', o['name'])) for o in record['occurrences'])


def available_exercises(data, query=''):
    ids = {o['exercise_id'] for record in data['records'].values()
           for o in record['occurrences'] if measures([o])['sets']}
    query = catalog.normalize(query)
    return sorted([dict(external=external, **meta) for external, meta in data['catalog'].items()
                   if external in ids and (not query or query in catalog.normalize(meta['name'])
                                           or query in catalog.normalize(external))], key=lambda row: row['name'])


def exercise_for(data, catalog_id):
    row = next((item for item in available_exercises(data) if item['id'] == catalog_id), None)
    if row is None:
        raise db.WorkoutAccessError('У вас нет записанных рабочих подходов этого упражнения.')
    return row


def weight_label(exercise):
    if assisted(exercise.get('external')):
        return 'Помощь тренажёра'
    if exercise['equipment'] == 'dumbbell':
        return 'Вес одной гантели'
    external = exercise['external']
    if (external.startswith('weighted-') or exercise['bodyweight']) and not any(
            word in external for word in ('assisted', 'machine', 'band')):
        return 'Дополнительный вес'
    return 'Максимальный рабочий вес'


def parse_period(value):
    """Короткое значение помещается в Telegram-кнопку, в том числе две даты."""
    if str(value) in ('0', '3', '6'):
        return int(value)
    try:
        parts = str(value).split('_')
        if len(parts) != 2 or any(len(p) != 8 or not p.isdigit() for p in parts):
            raise ValueError
        start, end = [datetime.strptime(p, '%Y%m%d').date() for p in parts]
        if start > end:
            raise ValueError
        return start, end
    except ValueError:
        raise ValueError('Неверный период.') from None


def period_records(records, months=0, *, now=None, timezone_name='UTC'):
    months = parse_period(months)
    if isinstance(months, tuple):
        start, end = months
        return [r for r in records if r['date'] and start <= r['date'].date() <= end]
    if months == 0:
        return list(records)
    now = (now or datetime.now(timezone.utc)).astimezone(workout_zone(timezone_name))
    month = now.year * 12 + now.month - 1 - months
    year, m = divmod(month, 12)
    cutoff = now.date().replace(year=year, month=m + 1,
                              day=min(now.day, monthrange(year, m + 1)[1]))
    return [r for r in records if r['date'] and cutoff <= r['date'].date() <= now.date()]


def exercise_records(data, exercise):
    result = []
    for record in data['records'].values():
        occurrences = [o for o in record['occurrences'] if o['exercise_id'] == exercise['external']]
        metrics = measures(occurrences)
        if metrics['sets']:
            result.append({**record, 'occurrences': occurrences, 'metrics': metrics})
    return sorted(result, key=lambda row: db._workout_order(
        (row['id'], row['name'], row['started_at'], row['finished_at']), data['timezone']), reverse=True)


def assisted(external_id):
    """В assisted-упражнениях записанный вес обозначает помощь тренажёра."""
    return 'assisted' in (external_id or '').lower() or 'gravitron' in (external_id or '').lower()


def exercise_key(occurrence):
    return occurrence['exercise_id'] or ('legacy', occurrence['name'])


def comparable(data, workout_id):
    group = group_for(data, workout_id)
    current, _ = breakdown(data, workout_id)
    wanted = {exercise_key(o) for o in current['occurrences'] if measures([o])['sets']}
    if not wanted:
        return current, None, []
    position = next(i for i, r in enumerate(group['records']) if r['id'] == workout_id)
    result = []
    for record in group['records'][position:]:
        present = {exercise_key(o) for o in record['occurrences'] if measures([o])['sets']}
        if wanted and not wanted <= present:
            continue
        selected = [o for o in record['occurrences'] if exercise_key(o) in wanted]
        result.append(dict(record, occurrences=selected, metrics=measures(selected)))
    selected_current = next(r for r in result if r['id'] == workout_id)
    previous = next((r for r in result if r['id'] != workout_id and r['date']), None)
    return selected_current, previous, result


def working_sets(occurrences):
    result = []
    for occurrence in occurrences:
        for item in occurrence['sets']:
            w, r = number(item['weight']), number(item['reps'])
            if not item['is_warmup'] and w is not None and r is not None and w >= 0 and r > 0:
                result.append((w, r))
    return result


def achievements(data, workout_id):
    current = data['records'][workout_id]
    if not current['date']:
        return []
    older = [r for r in data['records'].values() if r['id'] != workout_id and
             (r['date'] is None or (r['date'], r['id']) < (current['date'], current['id']))]
    ids = list(dict.fromkeys(o['exercise_id'] for o in current['occurrences'] if o['exercise_id']))
    result = []
    for external in ids:
        now = working_sets([o for o in current['occurrences'] if o['exercise_id'] == external])
        before = working_sets([o for r in older for o in r['occurrences'] if o['exercise_id'] == external])
        if not now or not before:
            continue  # Первая запись упражнения ещё не рекорд.
        name = next(o['name'] for o in current['occurrences'] if o['exercise_id'] == external)
        choose = min if assisted(external) else max
        old_weight, new_weight = choose(w for w, _ in before), choose(w for w, _ in now)
        improved = new_weight < old_weight if assisted(external) else new_weight > old_weight
        if improved:
            result.append(dict(exercise_id=external, name=name,
                kind='assistance' if assisted(external) else 'weight', weight=new_weight,
                reps=max(r for w, r in now if w == new_weight), before=old_weight))
        for weight in sorted({w for w, _ in now}, reverse=not assisted(external)):
            old_reps = [r for w, r in before if w == weight]
            reps = max(r for w, r in now if w == weight)
            # Не хвалим 50×10 как рекорд, если уже было 60×10.
            dominates = any((w <= weight if assisted(external) else w >= weight) and r >= reps for w, r in before)
            if old_reps and reps > max(old_reps) and not dominates:
                result.append(dict(exercise_id=external, name=name, kind='reps',
                                   weight=weight, reps=reps, before=max(old_reps)))
    return result


def priority_ids(user_id):
    from database.metrics import available
    if not available():
        return set()
    with db._connection() as c:
        return {r[0] for r in c.execute('SELECT exercise_id FROM exercise_priorities WHERE user_id=?', (user_id,))}


def toggle_priority(user_id, external):
    catalog.get_exercise(external)
    with db._connection(True) as c:
        db._user(c, user_id)
        found = c.execute('SELECT 1 FROM exercise_priorities WHERE user_id=? AND exercise_id=?', (user_id, external)).fetchone()
        if found:
            c.execute('DELETE FROM exercise_priorities WHERE user_id=? AND exercise_id=?', (user_id, external))
        else:
            c.execute('INSERT INTO exercise_priorities VALUES (?,?)', (user_id, external))
    return not bool(found)


def short_achievements(user_id, items):
    preferred = priority_ids(user_id)
    selected = []
    seen = set()
    # Сортировка стабильна: внутри важности остаётся порядок упражнений.
    for item in sorted(items, key=lambda item: item['exercise_id'] not in preferred):
        if item['exercise_id'] not in seen:
            selected.append(item)
            seen.add(item['exercise_id'])
        if len(selected) == 2:
            break
    return selected


def set_weekly_goal(user_id, target, *, day=None):
    from datetime import date, timedelta
    if type(target) is not int or target <= 0 or target > 999:
        raise ValueError('Введи целое число тренировок от 1 до 999.')
    today = date.fromisoformat(day or db.user_today(user_id))
    monday = today - timedelta(days=today.weekday())
    with db._connection(True) as c:
        db._user(c, user_id)
        exists = c.execute('SELECT 1 FROM weekly_goals WHERE user_id=? LIMIT 1', (user_id,)).fetchone()
        if exists:
            monday += timedelta(days=7)
        c.execute('''INSERT INTO weekly_goals VALUES (?,?,?)
            ON CONFLICT(user_id,week) DO UPDATE SET target=excluded.target''',
                  (user_id, monday.isoformat(), target))
    return monday.isoformat()


def weekly_progress(user_id, data=None, current=None):
    from datetime import date, timedelta
    from database.metrics import available
    if not available() or (current and not current['date']):
        return None
    with db._connection() as c:
        goals = c.execute('SELECT week,target FROM weekly_goals WHERE user_id=? ORDER BY week', (user_id,)).fetchall()
    if not goals:
        return None
    day = current['date'].date() if current and current['date'] else date.fromisoformat(db.user_today(user_id))
    monday = day - timedelta(days=day.weekday())
    def target_for(week):
        candidates = [n for start, n in goals if start <= week.isoformat()]
        return candidates[-1] if candidates else None
    target = target_for(monday)
    if target is None:
        return None
    data = data or load(user_id)
    counts = Counter()
    for record in data['records'].values():
        if not record['date'] or not record['metrics']['sets']:
            continue
        if current and (record['date'], record['id']) > (current['date'], current['id']):
            continue
        d = record['date'].date()
        week = d - timedelta(days=d.weekday())
        counts[week] += 1
    count = counts[monday]
    week = monday if count >= target else monday - timedelta(days=7)
    streak = 0
    while target_for(week) is not None and counts[week] >= target_for(week):
        streak += 1
        week -= timedelta(days=7)
    return dict(count=count, target=target, streak=streak,
                reached=count == target and bool(current and current['metrics']['sets']))
