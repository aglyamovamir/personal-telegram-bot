"""Явное восстановление пропусков владельца. Данные передаются только в личном чате."""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from database import db, metrics, sessions
from workouts.parser import parse_exercise_input
from workouts.presentation import local_datetime


def parse_request(text):
    days, exercises = {}, {}
    finish = None
    for line in text.strip().splitlines():
        if not line.strip():
            continue
        key, _, data = line.strip().partition(' ')
        if key == 'workout' and finish is None:
            finish = datetime.strptime(data.strip(), '%d.%m.%Y %H:%M')
        elif finish is None:
            day = datetime.strptime(key, '%d.%m.%Y').date().isoformat()
            if day in days or len(data.split()) != len(db.METRIC_FIELDS):
                raise ValueError('Нужна одна строка из девяти показателей на дату.')
            days[day] = dict(zip(db.METRIC_FIELDS, data.split()))
        else:
            if key in exercises or not re.fullmatch(r'[0-9., |;]+', data) or re.search(r'\d{4}', data):
                raise ValueError('Проверь упражнения и подходы.')
            sets = parse_exercise_input(data.replace('|', '\n\n').replace(';', '\n'))
            if len(sets) > 50 or any(s['weight'] < 0 or s['reps'] < 1 or not s['reps'].is_integer() for s in sets):
                raise ValueError('Проверь веса и повторения.')
            exercises[key] = sets
    if not days or not exercises or finish.date().isoformat() not in days:
        raise ValueError('Нужны показатели и тренировка за один из этих дней.')
    return days, finish, exercises


def missing_answers(c, user_id, days):
    catalog = {q['code']: q for q in metrics.rows(c,
        'SELECT * FROM metric_questions WHERE user_id=? AND builtin=1', (user_id,))}
    changes = []
    for day, values in days.items():
        old = c.execute(f"SELECT {','.join(db.METRIC_FIELDS)} FROM daily_metrics WHERE user_id=? AND date=?",
                        (user_id, day)).fetchone() or (None,) * len(db.METRIC_FIELDS)
        for (code, text), legacy in zip(values.items(), old):
            q = catalog[code]
            period = metrics.BASE_PERIOD[code]
            value = metrics.parse_answer(q, text)
            row = c.execute("""SELECT value FROM metric_answers WHERE user_id=? AND date=?
                AND period=? AND question_id=? AND missing=0""", (user_id, day, period, q['id'])).fetchone()
            if (legacy is not None and legacy != value) or (row and json.loads(row[0]) != value):
                raise ValueError(f'Уже есть другое значение за {day} для «{q["name"]}». Проверь /edit_day.')
            if legacy is None or not row:
                changes.append((day, period, q['id'], text))
    return changes


def find_workout(c, user_id, finish):
    zone = db._user(c, user_id)['timezone']
    end = finish.replace(tzinfo=ZoneInfo(zone))
    matches = []
    for wid, started, finished in c.execute('SELECT id,started_at,finished_at FROM workouts WHERE user_id=?', (user_id,)):
        start, _ = local_datetime(started, zone)
        if start and start.date() == end.date():
            matches.append((wid, start, finished))
    if len(matches) != 1:
        raise ValueError('На выбранную дату нужна ровно одна тренировка.')
    wid, start, finished = matches[0]
    if end <= start or end > datetime.now(end.tzinfo):
        raise ValueError('Проверь время окончания тренировки.')
    session = c.execute('SELECT snapshot,progress FROM workout_sessions WHERE workout_id=?', (wid,)).fetchone()
    if not session:
        raise ValueError('Нет сохранённого состава тренировки. Запись остановлена.')
    return wid, start, finished, end.isoformat(), json.loads(session[0])['exercises'], json.loads(session[1])


def missing_sets(c, wid, snapshot, exercises):
    additions = []
    for external_id, sets in exercises.items():
        positions = [i for i, q in enumerate(snapshot) if q['exercise_id'] == external_id]
        if len(positions) != 1:
            raise ValueError(f'Не удалось однозначно выбрать упражнение {external_id} в этой тренировке.')
        pos = positions[0]
        name = snapshot[pos]['name']
        existing = c.execute("""SELECT o.exercise_position,s.exercise_id,s.set_number,s.weight,s.reps,s.is_warmup
            FROM workout_sets s LEFT JOIN workout_set_occurrences o ON o.set_id=s.id AND o.workout_id=s.workout_id
            WHERE s.workout_id=? AND (s.exercise_id=? OR o.exercise_position=? OR s.exercise=?)
            ORDER BY s.id""", (wid, external_id, pos, name)).fetchall()
        expected = [(pos, external_id, i, s['weight'], int(s['reps']), int(s['is_warmup']))
                    for i, s in enumerate(sets, 1)]
        if existing != expected[:len(existing)]:
            raise ValueError(f'У «{name}» уже есть отличающиеся подходы. Запись остановлена.')
        additions.extend(expected[len(existing):])
    return additions


def restore(user_id, text, *, confirm=None):
    days, finish, exercises = parse_request(text)
    with db._connection(True) as c:
        if not c.execute("""SELECT 1 FROM users u JOIN schema_migrations m ON m.owner_telegram_id=u.telegram_user_id
                WHERE m.version=1 AND u.id=? AND u.private_chat_id=u.telegram_user_id""", (user_id,)).fetchone():
            raise ValueError('Недоступно.')
        changes = missing_answers(c, user_id, days)
        wid, start, old_end, end, snapshot, progress = find_workout(c, user_id, finish)
        additions = missing_sets(c, wid, snapshot, exercises)
        fingerprint = db.history_fingerprint([wid, start.isoformat(), old_end, end, snapshot, progress,
                                               db._history_occurrences(c, wid), changes, additions])
        if confirm is None:
            preview = (f'Дней для сверки {len(days)}, пропущенных показателей {len(changes)}.\n'
                       f'Тренировка {start:%d.%m.%Y с %H:%M} до {finish:%H:%M}. '
                       f'Новых подходов {len(additions)}.\nСоздать копию, сохранить и сверить с Google Таблицами?')
            return fingerprint, preview
        if fingerprint != confirm:
            raise ValueError('Записи изменились. Отправь запрос заново.')
        if not changes and not additions and old_end == end:
            return list(days), wid
        db.backup_locked('restore')
        for day, period, qid, value in changes:
            metrics.write_answer(c, user_id, day, period, qid, value)
        for day in days:
            metrics.close_answered_runs(c, user_id, day)
        for pos, eid, number, weight, reps, warmup in additions:
            db._insert_set(c, wid, snapshot[pos]['name'], number, weight, reps, warmup, eid, end)
            c.execute('INSERT INTO workout_set_occurrences VALUES (last_insert_rowid(),?,?)', (wid, pos))
            if pos not in progress['completed']:
                progress['completed'].append(pos)
        if additions:
            done = set(progress['completed'])
            for queue in ('remaining', 'postponed'):
                progress[queue] = [i for i in progress[queue] if i not in done]
            if progress['current'] in done:
                progress['current'] = None
            c.execute('UPDATE workout_sessions SET progress=?,revision=revision+1 WHERE workout_id=?',
                      (json.dumps(progress), wid))
        if old_end is None:
            sessions.advance_cycle(c, user_id, wid)
        c.execute('UPDATE workouts SET finished_at=? WHERE id=? AND user_id=?', (end, wid, user_id))
        if missing_answers(c, user_id, days) or missing_sets(c, wid, snapshot, exercises):
            raise ValueError('Проверка записи не пройдена, изменения отменены.')
    return list(days), wid
