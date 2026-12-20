"""Личные вопросы и ответы. Один ответ относится к пользователю, дате и периоду."""
import json
import sqlite3
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from database import db

PERIODS = {'morning': 'Утро', 'evening': 'Вечер'}
KINDS = {'number': 'Число', 'scale': 'Шкала', 'boolean': 'Да/Нет',
         'text': 'Текст', 'time': 'Время суток', 'duration': 'Длительность',
         'nutrition': 'Питание'}
# Код остаётся постоянным: переименование не должно создавать новый столбец.
DEFAULTS = [
    ('sleep_start', 'Заснул', 'Во сколько ты уснул? Например: 23:40', 'time', '', None, None, 'morning', False),
    ('wake_time', 'Проснулся', 'Во сколько ты проснулся? Например: 08:10', 'time', '', None, None, 'morning', False),
    ('sleep_duration_minutes', 'Сон по часам', 'Сколько спал по часам? Например: 7:40', 'duration', '', None, None, 'morning', False),
    ('sleep_score', 'Показатель сна', 'Оценка сна от 0 до 100?', 'number', '', 0, 100, 'morning', False),
    ('productivity', 'Продуктивность', 'Как оценишь продуктивность?', 'scale', '', 1, 10, 'evening', True),
    ('stress', 'Стресс', 'Как оценишь стресс?', 'scale', '', 1, 10, 'evening', True),
    ('mood', 'Настроение', 'Как оценишь настроение?', 'scale', '', 1, 10, 'evening', True),
    ('steps', 'Шаги', 'Сколько шагов за день?', 'number', '', 0, None, 'evening', False),
    ('screen_time_minutes', 'Экранное время', 'Экранное время за день? Например: 5:12', 'duration', '', None, None, 'evening', False),
    ('weight_kg', 'Вес', 'Какой у тебя вес в кг? Например: 67,5', 'number', 'кг', 0, None, None, False),
    ('nutrition', 'Питание за день', 'Питание за день\nБЖУ в граммах: 120 60 400\nС калориями первым числом: 2620 120 60 400\nТолько калории: 2620',
     'nutrition', '', 0, None, None, False),
]
BASE_PERIOD = {item[0]: item[7] for item in DEFAULTS if item[7]}


def available():
    with db._connection() as c:
        return bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='metric_questions'").fetchone())


def rows(c, sql, args=()):
    c.row_factory = sqlite3.Row
    result = [dict(row) for row in c.execute(sql, args)]
    c.row_factory = None
    return result


def seed(c, user_id):
    """Вызывается при миграции и регистрации. Повторный вызов не возвращает убранные вопросы."""
    exists = c.execute('SELECT 1 FROM metric_questions WHERE user_id=? LIMIT 1', (user_id,)).fetchone()
    if exists:
        return
    db._user(c, user_id)
    positions = {'morning': 0, 'evening': 0}
    for code, name, prompt, kind, unit, low, high, period, required in DEFAULTS:
        qid = c.execute('''INSERT INTO metric_questions
            (user_id,code,name,prompt,kind,unit,minimum,maximum,builtin,required)
            VALUES (?,?,?,?,?,?,?,?,1,?)''',
            (user_id, code, name, prompt, kind, unit, low, high, int(required))).lastrowid
        if period:
            c.execute('INSERT INTO metric_lists VALUES (?,?,?,?)', (user_id, period, qid, positions[period]))
            positions[period] += 1


def ensure(user_id):
    with db._connection(True) as c:
        seed(c, user_id)


def question(user_id, question_id, c=None):
    if c is None:
        with db._connection() as connection:
            return question(user_id, question_id, connection)
    result = rows(c, 'SELECT * FROM metric_questions WHERE user_id=? AND id=?', (user_id, question_id))
    if not result:
        raise ValueError('Вопрос недоступен.')
    return result[0]


def questions(user_id, period=None):
    ensure(user_id)
    with db._connection() as c:
        if period is None:
            return rows(c, 'SELECT * FROM metric_questions WHERE user_id=? ORDER BY builtin DESC,id', (user_id,))
        if period not in PERIODS:
            raise ValueError('Неизвестный опрос.')
        return rows(c, '''SELECT q.* FROM metric_lists l JOIN metric_questions q
            ON q.id=l.question_id AND q.user_id=l.user_id WHERE l.user_id=? AND l.period=?
            ORDER BY l.position,q.id''', (user_id, period))


def configure(user_id, period, question_id, action):
    questions(user_id, period)
    with db._connection(True) as c:
        question(user_id, question_id, c)
        ids = [r[0] for r in c.execute('SELECT question_id FROM metric_lists WHERE user_id=? AND period=? ORDER BY position,question_id', (user_id, period))]
        if action == 'add' and question_id not in ids:
            ids.append(question_id)
        elif action == 'remove' and question_id in ids:
            ids.remove(question_id)
        elif action in ('up', 'down') and question_id in ids:
            i = ids.index(question_id)
            j = i + (-1 if action == 'up' else 1)
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
        c.execute('DELETE FROM metric_lists WHERE user_id=? AND period=?', (user_id, period))
        c.executemany('INSERT INTO metric_lists VALUES (?,?,?,?)',
                      [(user_id, period, qid, i) for i, qid in enumerate(ids)])


def create_question(user_id, name, prompt, kind, unit='', minimum=None, maximum=None):
    name, prompt, unit = name.strip(), prompt.strip(), unit.strip()
    if not name or len(name) > 60 or not prompt or len(prompt) > 500 or len(unit) > 20:
        raise ValueError('Название: до 60 символов; вопрос: до 500; единица: до 20.')
    if kind not in KINDS or kind == 'nutrition':
        raise ValueError('Выбери один из шести типов.')
    if kind == 'scale':
        if minimum is None or maximum is None or int(minimum) != minimum or int(maximum) != maximum or maximum <= minimum or abs(minimum)>10**12 or abs(maximum)>10**12:
            raise ValueError('Границы шкалы — два целых числа, от меньшего к большему.')
    ensure(user_id)
    with db._connection(True) as c:
        return c.execute('''INSERT INTO metric_questions
            (user_id,code,name,prompt,kind,unit,minimum,maximum,builtin,required)
            VALUES (?,?,?,?,?,?,?,?,0,0)''',
            (user_id, 'custom_' + uuid.uuid4().hex, name, prompt, kind, unit, minimum, maximum)).lastrowid


def edit_question(user_id, question_id, field, value):
    allowed = {'name', 'prompt', 'kind', 'unit', 'minimum', 'maximum', 'bounds'}
    if field not in allowed:
        raise ValueError('Недоступная настройка.')
    with db._connection(True) as c:
        q = question(user_id, question_id, c)
        if q['builtin']:
            raise ValueError('Готовый вопрос можно убрать или переместить; его формат фиксирован.')
        if field not in ('name', 'prompt'):
            if c.execute('SELECT 1 FROM metric_answers WHERE user_id=? AND question_id=? LIMIT 1', (user_id, question_id)).fetchone():
                raise ValueError('У вопроса уже есть ответы. Для другого формата создай новый вопрос.')
        if field in ('name', 'prompt', 'unit'):
            value = value.strip()
            limit = {'name': 60, 'prompt': 500, 'unit': 20}[field]
            if len(value) > limit or (field != 'unit' and not value):
                raise ValueError('Проверь длину текста.')
        if field == 'kind' and value not in set(KINDS) - {'nutrition'}:
            raise ValueError('Неизвестный тип.')
        if field == 'bounds':
            low, high = value
            if low >= high or int(low) != low or int(high) != high or abs(low)>10**12 or abs(high)>10**12:
                raise ValueError('Введи две целые границы от меньшей к большей.')
            c.execute('UPDATE metric_questions SET minimum=?,maximum=? WHERE user_id=? AND id=?', (low, high, user_id, question_id))
            return
        if field == 'kind':
            low, high = (1, 10) if value == 'scale' else (None, None)
            c.execute('UPDATE metric_questions SET kind=?,minimum=?,maximum=? WHERE user_id=? AND id=?', (value, low, high, user_id, question_id))
            return
        c.execute(f'UPDATE metric_questions SET {field}=? WHERE user_id=? AND id=?', (value, user_id, question_id))


def number(text):
    try:
        value = Decimal(text.strip().replace(',', '.'))
    except (InvalidOperation, AttributeError):
        raise ValueError('Введи число, например 67,5.') from None
    if not value.is_finite() or abs(value) > Decimal('1000000000000'):
        raise ValueError('Введи конечное число разумной величины.')
    return int(value) if value == int(value) else float(value)


def parse_answer(q, text):
    kind = q['kind']
    if kind == 'text':
        if not text.strip() or len(text) > 2000:
            raise ValueError('Введи текст до 2000 символов.')
        return text.strip()
    if kind == 'boolean':
        if text.casefold() not in ('да', 'нет', '1', '0'):
            raise ValueError('Выбери «Да» или «Нет».')
        return int(text.casefold() in ('да', '1'))
    if kind in ('time', 'duration'):
        try:
            parts = text.strip().split(':')
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ValueError
            h, m = map(int, parts)
            if h < 0 or not 0 <= m < 60 or (kind == 'time' and h > 23) or h > 1000000:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError('Введи ЧЧ:ММ, например 07:30.') from None
        return f'{h:02d}:{m:02d}' if kind == 'time' else h * 60 + m
    if kind == 'nutrition':
        values = [number(item) for item in text.split()]
        if len(values) not in (1, 3, 4) or any(v < 0 for v in values):
            raise ValueError('Введи одно число калорий, три числа БЖУ или четыре числа КБЖУ.')
        if len(values) == 1:
            return {'calories': values[0], 'protein': None, 'fat': None, 'carbs': None, 'estimated': False}
        if len(values) == 3:
            p, f, carbs = values
            return {'calories': round(4*p + 9*f + 4*carbs, 6), 'protein': p, 'fat': f, 'carbs': carbs, 'estimated': True}
        kcal, p, f, carbs = values
        return {'calories': kcal, 'protein': p, 'fat': f, 'carbs': carbs, 'estimated': False}
    value = number(text)
    if kind == 'scale' or q['code'] in ('steps', 'sleep_score'):
        if int(value) != value:
            raise ValueError('Введи целое число.')
    if q['minimum'] is not None and value < q['minimum'] or q['maximum'] is not None and value > q['maximum']:
        raise ValueError(f"Допустимые границы: {q['minimum']} — {q['maximum']}.")
    return value


def sync_legacy_values(c, user_id, day, values):
    """Старые функции записи остаются совместимыми с новыми личными ответами."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='metric_answers'").fetchone():
        return
    seed(c, user_id)
    for code, value in values.items():
        if code in BASE_PERIOD:
            qid = c.execute('SELECT id FROM metric_questions WHERE user_id=? AND code=?', (user_id, code)).fetchone()[0]
            c.execute('''INSERT INTO metric_answers VALUES (?,?,?,?,?,?)
                ON CONFLICT(user_id,date,period,question_id) DO UPDATE SET value=excluded.value,missing=excluded.missing''',
                (user_id, day, BASE_PERIOD[code], qid, json.dumps(value, ensure_ascii=False), int(value is None)))


def answers(user_id, day, period):
    date.fromisoformat(day)
    with db._connection() as c:
        return {r[0]: (None if r[2] else json.loads(r[1])) for r in c.execute(
            'SELECT question_id,value,missing FROM metric_answers WHERE user_id=? AND date=? AND period=?',
            (user_id, day, period))}


def run(user_id, day, period, *, extend=False, refresh=False):
    profile = questions(user_id, period)
    date.fromisoformat(day)
    with db._connection(True) as c:
        saved = rows(c, 'SELECT * FROM metric_runs WHERE user_id=? AND date=? AND period=?', (user_id, day, period))
        if not saved:
            c.execute('INSERT INTO metric_runs(user_id,date,period,questions,completed) VALUES (?,?,?,?,0)',
                      (user_id, day, period, json.dumps(profile, ensure_ascii=False)))
        elif extend and saved[0]['completed']:
            snapshot = json.loads(saved[0]['questions'])
            known = {q['id'] for q in snapshot}
            snapshot += [q for q in profile if q['id'] not in known]
            c.execute('UPDATE metric_runs SET questions=?,completed=0 WHERE id=?', (json.dumps(snapshot, ensure_ascii=False), saved[0]['id']))
        elif refresh and not saved[0]['completed']:
            # При новом открытии обновляем формат ещё не отвеченных вопросов.
            # Сам список остаётся прежним до завершения этого опроса.
            answered = {r[0] for r in c.execute('SELECT question_id FROM metric_answers WHERE user_id=? AND date=? AND period=?', (user_id,day,period))}
            snapshot = [q if q['id'] in answered else question(user_id,q['id'],c)
                        for q in json.loads(saved[0]['questions'])]
            c.execute('UPDATE metric_runs SET questions=? WHERE id=?', (json.dumps(snapshot,ensure_ascii=False),saved[0]['id']))
        result = rows(c, 'SELECT * FROM metric_runs WHERE user_id=? AND date=? AND period=?', (user_id, day, period))[0]
        result['questions'] = json.loads(result['questions'])
        return result


def unfinished(user_id, period):
    with db._connection() as c:
        latest = c.execute('SELECT date,completed FROM metric_runs WHERE user_id=? AND period=? ORDER BY date DESC LIMIT 1', (user_id, period)).fetchone()
        # Если пользователь выбрал новый день, не напоминаем бесконечно о старом.
        # Прежние ответы и снимок опроса при этом остаются в базе.
        return latest[0] if latest and not latest[1] else None


def save_answer(user_id, day, period, question_id, value, *, missing=False):
    with db._connection(True) as c:
        write_answer(c, user_id, day, period, question_id, value, missing=missing)


def write_answer(c, user_id, day, period, question_id, text, *, missing=False):
    date.fromisoformat(day)
    q = question(user_id, question_id, c)
    if period not in PERIODS or (missing and q['required']):
        raise ValueError('Этот вопрос нужно заполнить.')
    value = None if missing else parse_answer(q, text)
    c.execute("""INSERT INTO metric_answers VALUES (?,?,?,?,?,?)
        ON CONFLICT(user_id,date,period,question_id) DO UPDATE SET value=excluded.value,missing=excluded.missing""",
        (user_id, day, period, question_id, json.dumps(value, ensure_ascii=False), int(missing)))
    if BASE_PERIOD.get(q['code']) == period:
        field = q['code']
        now = db._now(c, user_id)
        c.execute(f"""INSERT INTO daily_metrics(user_id,date,{field},created_at,updated_at) VALUES (?,?,?,?,?)
            ON CONFLICT(user_id,date) DO UPDATE SET {field}=excluded.{field},updated_at=excluded.updated_at""",
            (user_id, day, value, now, now))


def close_answered_runs(c, user_id, day):
    # Не создаём опрос при просмотре даты. Закрываем только заполненный снимок.
    for run_id, period, raw in c.execute("""SELECT id,period,questions FROM metric_runs
            WHERE user_id=? AND date=? AND completed=0""", (user_id, day)).fetchall():
        ids = {r[0] for r in c.execute("""SELECT question_id FROM metric_answers
            WHERE user_id=? AND date=? AND period=?""", (user_id, day, period))}
        if all(q['id'] in ids for q in json.loads(raw)):
            c.execute('UPDATE metric_runs SET completed=1 WHERE id=?', (run_id,))


def edit_answers(user_id, day, changes):
    """Проверяем и сохраняем все строки одного сообщения в общей транзакции."""
    with db._connection(True) as c:
        for (period, qid), text in changes.items():
            write_answer(c, user_id, day, period, qid, text, missing=text is None)
        close_answered_runs(c, user_id, day)


def complete(user_id, day, period):
    with db._connection(True) as c:
        c.execute('UPDATE metric_runs SET completed=1 WHERE user_id=? AND date=? AND period=?', (user_id, day, period))


def is_complete(user_id, day, period):
    profile = questions(user_id, period)
    values = answers(user_id, day, period)
    return not profile or all(q['id'] in values for q in profile)


def format_value(q, value):
    if value is None:
        return 'нет данных'
    if q['kind'] == 'duration':
        return f'{value // 60} ч {value % 60} мин'
    if q['kind'] == 'boolean':
        return 'Да' if value else 'Нет'
    if q['kind'] == 'nutrition':
        prefix = '≈' if value['estimated'] else ''
        text = prefix + f"{value['calories']:g} ккал"
        if value['protein'] is not None:
            text += f" · Б {value['protein']:g} · Ж {value['fat']:g} · У {value['carbs']:g}"
        return text
    text = str(value).replace('.', ',') if isinstance(value, (int, float)) else str(value)
    if q['kind'] == 'scale' or q['code'] == 'sleep_score':
        text += '/' + str(int(q['maximum']))
    return text + (' ' + q['unit'] if q['unit'] else '')
