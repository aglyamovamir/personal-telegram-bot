# Экспорт сохранённых фактов в Google Sheets доступен только владельцу.
# SQLite остаётся источником данных даже при ошибке сети или Google.
import os
import json
import base64
import logging
from math import isclose
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal, InvalidOperation
from database.analytics import assisted
from threading import Lock
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials

from database.db import get_daily_metrics, has_workout_on_date, get_user, get_initial_owner_telegram_id, get_workout, get_workout_sets
from database import db
from workouts.presentation import local_datetime

SPREADSHEET_ID = "1zqO0E-zAHgr8pAB0Lqcb-txqEnSbbRNq_x69MATF2dM"
_workout_sync_lock = Lock()


def get_sheet(user_id, sheet_name=None):
    if not export_enabled(user_id):
        raise PermissionError("Google Sheets export is disabled for this user")
    credentials_b64 = os.getenv("GOOGLE_CREDENTIALS_B64")

    if credentials_b64:
        credentials_json = base64.b64decode(credentials_b64).decode("utf-8")

        creds = Credentials.from_service_account_info(
            json.loads(credentials_json),
            scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
    else:
        creds = Credentials.from_service_account_file(
            "credentials/life-bot-510311-28f4df3ef878.json",
            scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )

    client = gspread.authorize(creds)
    client.set_timeout(15)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)

    if sheet_name is None:
        return spreadsheet.sheet1

    return spreadsheet.worksheet(sheet_name)


def minutes_to_time(minutes):
    if minutes is None:
        return ""

    hours = minutes // 60
    remaining_minutes = minutes % 60

    return f"{hours}:{remaining_minutes:02d}"


def format_daily_row(user_id, metrics):
    (
        date,
        sleep_start,
        wake_time,
        sleep_duration_minutes,
        sleep_score,
        productivity,
        stress,
        mood,
        steps,
        screen_time_minutes
    ) = metrics

    date_formatted = ".".join(reversed(date.split("-")))
    workout = "Да" if has_workout_on_date(user_id, date) else "Нет"

    return [
        date_formatted,
        minutes_to_time(sleep_duration_minutes),
        sleep_score if sleep_score is not None else "",
        sleep_start or "",
        wake_time or "",
        steps if steps is not None else "",
        minutes_to_time(screen_time_minutes),
        workout,
        productivity if productivity is not None else "",
        stress if stress is not None else "",
        mood if mood is not None else "",
    ]



_daily_sync_lock = Lock()


def _daily_number(value):
    if value is None or value == '':
        return ''
    result = Decimal(str(value).replace(',', '.'))
    if not result.is_finite():
        raise ValueError('Некорректное число в дневных показателях.')
    return int(result) if result == result.to_integral_value() else float(result)


def _daily_date(value):
    if isinstance(value, (int,float)):
        return int(value)
    if isinstance(value, str):
        for pattern in ('%d.%m.%Y','%Y-%m-%d'):
            try:
                return to_sheets_date(datetime.strptime(value, pattern).date().isoformat())
            except ValueError:
                pass
    return None


def _daily_value(question, value, component=''):
    if value is None:
        return ''
    if question['kind'] == 'nutrition':
        return _daily_number(value.get(component))
    if question['kind'] == 'time':
        h, m = map(int, value.split(':'))
        return (h*60+m)/1440
    if question['kind'] == 'duration':
        return value/1440
    if question['kind'] in ('number','scale','boolean'):
        return _daily_number(value)
    return str(value)


def _daily_columns(user_id, sheet, raw):
    """Связь со столбцом хранится по ID вопроса: переименование сохраняет ответы."""
    from database import db, metrics
    from gspread.utils import rowcol_to_a1
    if not metrics.available():
        return []
    headers = list(raw[0]) if raw else []
    width = max(11, max((len(row) for row in raw), default=0))
    with db._connection() as c:
        definitions = metrics.rows(c, '''SELECT DISTINCT a.period,q.* FROM metric_answers a
            JOIN metric_questions q ON q.id=a.question_id AND q.user_id=a.user_id WHERE a.user_id=? ORDER BY q.id,a.period''', (user_id,))
        stored = metrics.rows(c, 'SELECT * FROM sheet_columns WHERE user_id=?', (user_id,))
    width = max([width] + [r['column_index'] for r in stored])
    columns = []
    header_updates = []
    mapping_updates = []
    for q in definitions:
        if metrics.BASE_PERIOD.get(q['code']) == q['period']:
            continue  # Эти базовые ответы уже находятся в прежних A:K.
        parts = ['calories','protein','fat','carbs'] if q['kind'] == 'nutrition' else ['']
        for component in parts:
            label = {'calories':'Калории','protein':'Белки','fat':'Жиры','carbs':'Углеводы'}.get(component,q['name'])
            label += ' утром' if q['period'] == 'morning' else ' вечером'
            source_label = label
            saved = next((r for r in stored if r['period']==q['period'] and r['question_id']==q['id'] and r['component']==component),None)
            if saved:
                if saved['label'] == source_label:
                    label = saved['header']  # Суффикс не меняем из-за переименования другого вопроса.
                column = saved['column_index']
                present = headers[column-1] if column <= len(headers) else ''
                if present not in (saved['header'],label):
                    matches = [i+1 for i,h in enumerate(headers) if h in (saved['header'],label)]
                    if len(matches) == 1:
                        column = matches[0]
                    elif present or any(len(row)>=column and row[column-1] != '' for row in raw[1:]):
                        raise ValueError('Столбцы Google Sheets изменены вручную; проверь заголовки перед экспортом.')
            else:
                width += 1
                column = width
            # Одинаковые названия собственных вопросов получают понятный суффикс.
            base, suffix = label, 2
            while any(h == label and i+1 != column for i,h in enumerate(headers)):
                label = f'{base} ({suffix})'
                suffix += 1
            if not saved:
                with db._connection(True) as c:
                    c.execute('INSERT INTO sheet_columns VALUES (?,?,?,?,?,?,?)',
                              (user_id,q['period'],q['id'],component,column,label,source_label))
            old_header = headers[column-1] if column <= len(headers) else ''
            if old_header != label:
                header_updates.append({'range':rowcol_to_a1(1,column),'values':[[label]]})
            while len(headers)<column:
                headers.append('')
            headers[column-1] = label
            mapping_updates.append((column,label,source_label,user_id,q['period'],q['id'],component))
            columns.append((q,component,column))
    if len({col for _,_,col in columns}) != len(columns):
        raise ValueError('Неоднозначное соответствие столбцов; экспорт остановлен.')
    needed = max([11]+[col for _,_,col in columns])
    if needed > sheet.col_count:
        sheet.add_cols(needed-sheet.col_count)
    if header_updates:
        sheet.batch_update(header_updates,value_input_option='RAW')
    with db._connection(True) as c:
        c.executemany('''UPDATE sheet_columns SET column_index=?,header=?,label=?
            WHERE user_id=? AND period=? AND question_id=? AND component=?''',mapping_updates)
    return columns


def sync_daily_metrics(user_id, date):
    if not export_enabled(user_id):
        return False
    # Один процесс не должен одновременно выделить два столбца одному вопросу.
    with _daily_sync_lock:
        return _sync_daily_metrics(user_id, date)


def _sync_daily_metrics(user_id, date, *, verify=False):
    from database import metrics
    from gspread.utils import rowcol_to_a1
    legacy = get_daily_metrics(user_id, date)
    values = {period: metrics.answers(user_id,date,period) for period in metrics.PERIODS} if metrics.available() else {}
    sheet = get_sheet(user_id)
    # Форматированное "67,50" нельзя отправлять обратно как RAW-строку.
    raw = sheet.get_all_values(value_render_option='UNFORMATTED_VALUE')
    columns = _daily_columns(user_id,sheet,raw)
    if legacy is None and not any(values.values()):
        return False  # Заголовки переименованы; строки без данных не создаём.
    legacy = legacy or (date,)+(None,)*9
    row = format_daily_row(user_id,legacy)
    row[0] = to_sheets_date(date)
    for i in (1,6):
        if row[i] != '':
            h,m = map(int,row[i].split(':'))
            row[i] = (h*60+m)/1440
    for i in (3,4):
        if row[i] != '':
            h,m = map(int,row[i].split(':'))
            row[i] = (h*60+m)/1440
    for i in (2,5,8,9,10):
        row[i] = _daily_number(row[i])
    matches = [i for i,r in enumerate(raw[1:],2) if r and _daily_date(r[0]) == row[0]]
    if verify and (len(matches) > 1 or (matches and not _same_row(raw[matches[0]-1], row, allow_blanks=True))):
        raise ValueError('Несовпадение показателей в Google Таблицах.')
    target = matches[0] if matches else max(2,len(raw)+1)
    if target > sheet.row_count:
        sheet.add_rows(target-sheet.row_count)
    # Обновляем только этот день и свои столбцы. Другие строки и формулы остаются.
    updates = [{'range':f'A{target}:K{target}','values':[row]}]
    formats = [
        {'range':f'A{target}', 'format':{'numberFormat':{'type':'DATE','pattern':'dd.mm.yyyy'}}},
        {'range':f'B{target}', 'format':{'numberFormat':{'type':'TIME','pattern':'[h]:mm'}}},
        {'range':f'C{target}', 'format':{'numberFormat':{'type':'NUMBER','pattern':'0'}}},
        {'range':f'D{target}:E{target}', 'format':{'numberFormat':{'type':'TIME','pattern':'hh:mm'}}},
        {'range':f'F{target}', 'format':{'numberFormat':{'type':'NUMBER','pattern':'0'}}},
        {'range':f'G{target}', 'format':{'numberFormat':{'type':'TIME','pattern':'[h]:mm'}}},
        {'range':f'I{target}:K{target}', 'format':{'numberFormat':{'type':'NUMBER','pattern':'0'}}},
    ]
    for q,component,column in columns:
        answers = values[q['period']]
        if q['id'] not in answers:
            continue
        cell = rowcol_to_a1(target,column)
        value = _daily_value(q,answers[q['id']],component)
        updates.append({'range':cell,'values':[[value]]})
        kind = q['kind']
        if kind == 'text':
            form = {'type':'TEXT'}
        elif kind in ('time','duration'):
            form = {'type':'TIME','pattern':'hh:mm' if kind=='time' else '[h]:mm'}
        else:
            form = {'type':'NUMBER','pattern':'0' if kind in ('boolean','scale') else '0.00'}
        formats.append({'range':cell,'format':{'numberFormat':form}})
    # Один пакет данных вместо отдельного сетевого запроса для каждого показателя.
    sheet.batch_update(updates,value_input_option='RAW')
    sheet.batch_format(formats)
    if verify:
        saved = sheet.get_all_values(value_render_option='UNFORMATTED_VALUE')
        if len(saved) < target or not _same_row(saved[target-1], row):
            raise ValueError('Проверка строки дня в Google Таблицах не пройдена.')
    return True



def sync_workout(user_id, workout_id):
    # Lock защищает чтение и добавление только внутри одного процесса (singleton).
    with _workout_sync_lock:
        return _sync_workout(user_id, workout_id)


def _sync_workout(user_id, workout_id, *, verify=False):
    if not export_enabled(user_id):
        return False

    # Проверка принадлежности тренировки пользователю
    workout_id, workout_type, started_at, finished_at = get_workout(
        user_id, workout_id
    )
    sets = get_workout_sets(user_id, workout_id, export=True)

    if finished_at is None:
        print(f"Workout {workout_id} is not finished")
        return False

    started = datetime.fromisoformat(started_at)
    finished = datetime.fromisoformat(finished_at)

    # Поддержка старых и новых форматов времени
    zone = ZoneInfo(get_user(user_id)["timezone"])

    if started.tzinfo is None:
        started = started.replace(tzinfo=zone)

    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=zone)

    started = started.astimezone(zone)
    finished = finished.astimezone(zone)
    if finished.timestamp() < started.timestamp():
        raise ValueError("Workout finishes before it starts")

    duration_min = round(
        (finished.timestamp() - started.timestamp()) / 60
    )

    total_sets = len(sets)
    working_sets = sum(
        1 for row in sets if row[4] == 0
    )
    total_volume = sum(
        row[5] * row[6]
        for row in sets
        if row[4] == 0 and not assisted(row[1])
    )

    # ==========================================
    # WORKOUTS
    # ==========================================

    workout_row = [
        int(workout_id),
        to_sheets_date(started.isoformat()),
        workout_type,
        "completed",
        to_sheets_datetime(started.isoformat()),
        int(duration_min),
        int(total_sets),
        int(working_sets),
        float(total_volume)
    ]

    workouts_sheet = get_sheet(user_id, "Workouts")
    sets_sheet = get_sheet(user_id, "Sets")
    all_values = workouts_sheet.get_all_values(value_render_option="UNFORMATTED_VALUE")
    existing_sets = sets_sheet.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if verify:
        recorded = [r for r in all_values[1:] if r and _sheet_id(r[0]) == workout_id]
        if len(recorded) > 1 or (recorded and not _same_row(recorded[0], workout_row[:5])):
            raise ValueError('Проверь существующую тренировку в Google Таблицах.')
        own = [r for r in existing_sets[1:] if r and _sheet_id(r[0]) == workout_id]
        ids = {_sheet_id(r[5]) for r in own if len(r) > 5}
        if len(ids) != len(own) or not ids.issubset({s[0] for s in sets}):
            raise ValueError('Проверь идентификаторы подходов в Google Таблицах.')

    # Форматирование числовых полей и дат
    workouts_sheet.batch_format([
        {
            "range": "A2:A",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0"
                }
            }
        },
        {
            "range": "B2:B",
            "format": {
                "numberFormat": {
                    "type": "DATE",
                    "pattern": "yyyy-mm-dd"
                }
            }
        },
        {
            "range": "E2:E",
            "format": {
                "numberFormat": {
                    "type": "DATE_TIME",
                    "pattern": "dd.MM.yyyy hh:mm:ss"
                }
            }
        },
        {
            "range": "F2:H",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0"
                }
            }
        },
        {
            "range": "I2:I",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0.00"
                }
            }
        }
    ])

    target_row = None

    for row_number, sheet_row in enumerate(
        all_values[1:], start=2
    ):
        if sheet_row and _sheet_id(sheet_row[0]) == workout_id:
            target_row = row_number
            break

    if target_row is None:
        workouts_sheet.append_row(
            workout_row,
            value_input_option="RAW"
        )
        print(f"Workout added: {workout_id}")
    else:
        workouts_sheet.update(
            range_name=f"A{target_row}:I{target_row}",
            values=[workout_row],
            value_input_option="RAW"
        )
        print(f"Workout updated: {workout_id}")

    # ==========================================
    # SETS
    # ==========================================

    # Форматирование числовых полей и дат
    sets_sheet.batch_format([
        {
            "range": "A2:A",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0"
                }
            }
        },
        {
            "range": "B2:B",
            "format": {
                "numberFormat": {
                    "type": "DATE",
                    "pattern": "yyyy-mm-dd"
                }
            }
        },
        {
            "range": "F2:H",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0"
                }
            }
        },
        {
            "range": "I2:I",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0.00"
                }
            }
        },
        {
            "range": "J2:J",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0"
                }
            }
        },
        {
            "range": "K2:K",
            "format": {
                "numberFormat": {
                    "type": "NUMBER",
                    "pattern": "0.00"
                }
            }
        }
    ])

    existing_by_id = {}
    legacy_rows = defaultdict(deque)
    for row_number, row in enumerate(existing_sets[1:], start=2):
        if not row or _sheet_id(row[0]) != workout_id:
            continue
        set_id = _sheet_id(row[5]) if len(row) > 5 else None
        if set_id is not None:
            existing_by_id.setdefault(set_id, row_number)
        elif len(row) >= 8:
            # Consume each legacy row once, including repeated exercise blocks.
            exercise_key = str(row[3]).strip() or str(row[4]).strip()
            legacy_rows[(exercise_key, _sheet_id(row[6]))].append(row_number)

    rows_to_update = []
    rows_to_add = []
    expected = []

    for set_row in sets:
        (
            _set_id,
            exercise_id,
            exercise_name,
            set_number,
            is_warmup,
            weight,
            reps
        ) = set_row

        volume = 0 if assisted(exercise_id) else weight * reps

        canonical_exercise_name = exercise_name

        row = [
            int(workout_id),
            to_sheets_date(started.isoformat()),
            workout_type,
            exercise_id or "",
            canonical_exercise_name,
            int(_set_id),
            int(set_number),
            int(is_warmup),
            float(weight),
            int(reps),
            float(volume)
        ]

        if verify:
            expected.append(row)
        target_row = existing_by_id.get(_set_id)
        if target_row is None:
            legacy_key = (str(exercise_id or canonical_exercise_name).strip(), int(set_number))
            if legacy_rows[legacy_key]:
                target_row = legacy_rows[legacy_key].popleft()
        if target_row is None:
            rows_to_add.append(row)
        else:
            # RAW + int/float задают тип значения; один формат ячейки этого не делает.
            rows_to_update.append({"range": f"A{target_row}:K{target_row}", "values": [row]})

    if rows_to_update:
        sets_sheet.batch_update(rows_to_update, value_input_option="RAW")

    if rows_to_add:
        sets_sheet.append_rows(
            rows_to_add,
            value_input_option="RAW"
        )

    if verify:
        for sheet, wanted in ((workouts_sheet, [workout_row]), (sets_sheet, expected)):
            actual = [r for r in sheet.get_all_values(value_render_option="UNFORMATTED_VALUE")[1:]
                      if r and _sheet_id(r[0]) == workout_id]
            if sheet is sets_sheet:
                actual.sort(key=lambda r: (_sheet_id(r[5]) or 0) if len(r) > 5 else 0)
            if len(actual) != len(wanted) or any(not _same_row(r, w) for r, w in zip(actual, wanted)):
                raise ValueError('Не удалось сверить тренировку в Google Таблицах.')

    print(
        f"Sets synced for workout {workout_id}: "
        f"{len(rows_to_add)} new sets"
    )

    return True


def _same_row(actual, expected, *, allow_blanks=False):
    for i, wanted in enumerate(expected):
        value = actual[i] if i < len(actual) else ''
        if allow_blanks and (value in (None, '') or i == 7):
            continue  # Флаг тренировки рассчитывается заново.
        if isinstance(wanted, (float, int)) and isinstance(value, (float, int)):
            if not isclose(wanted, value, rel_tol=1e-12, abs_tol=1e-10):
                return False
        elif value != wanted:
            return False
    return True


def sync_restored(user_id, days, workout_id):
    if not export_enabled(user_id):
        raise PermissionError('Экспорт владельца не настроен.')
    with _workout_sync_lock, _daily_sync_lock:
        if not _sync_workout(user_id, workout_id, verify=True):
            raise ValueError('Не удалось выгрузить тренировку.')
        for day in days:
            if not _sync_daily_metrics(user_id, day, verify=True):
                raise ValueError('Не удалось выгрузить показатели.')


def export_enabled(user_id):
    configured = os.getenv('GOOGLE_SHEETS_OWNER_TELEGRAM_ID', '')
    if not configured.isdecimal() or int(configured) <= 0:
        return False
    owner = int(configured)
    return owner == get_initial_owner_telegram_id() and get_user(user_id)['telegram_user_id'] == owner


def delete_workout(user_id, workout_id, expected_fingerprint):
    """Экспорт не может вернуть строки между удалением в Sheets и SQLite."""
    with _workout_sync_lock, _daily_sync_lock:
        history, _ = db.backup_history_workout(user_id, workout_id, expected_fingerprint)
        if export_enabled(user_id):
            _delete_workout_rows(user_id, history)
        # При сетевой ошибке факты остаются в SQLite. Повторная попытка заново
        # ищет ID, поэтому безопасна и при потерянном ответе Google.
        db.delete_history_workout(user_id, workout_id, expected_fingerprint)


def _delete_workout_rows(user_id, history):
    requests = []
    workouts = get_sheet(user_id, 'Workouts')
    for sheet in (workouts, get_sheet(user_id, 'Sets')):
        rows = sheet.get_all_values(value_render_option='UNFORMATTED_VALUE')
        if not rows:
            continue
        headers = [str(value).strip().lower() for value in rows[0]]
        if headers.count('workout_id') != 1:
            raise ValueError(f'В листе {sheet.title} нужен единственный столбец workout_id. Удаление остановлено.')
        column = headers.index('workout_id')
        for index in range(len(rows) - 1, 0, -1):
            row = rows[index]
            if len(row) > column and _sheet_id(row[column]) == history['workout_id']:
                requests.append({'deleteDimension': {'range': {
                    'sheetId': sheet.id, 'dimension': 'ROWS', 'startIndex': index, 'endIndex': index + 1}}})
    local, _ = local_datetime(history['started_at'], history['timezone'])
    if local and get_daily_metrics(user_id, local.date().isoformat()):
        day = local.date().isoformat()
        daily = get_sheet(user_id)
        value = 'Да' if has_workout_on_date(user_id, day, exclude_workout_id=history['workout_id']) else 'Нет'
        for index, row in enumerate(daily.get_all_values(value_render_option='UNFORMATTED_VALUE')[1:], 1):
            if row and _daily_date(row[0]) == to_sheets_date(day):
                requests.append({'updateCells': {
                    'start': {'sheetId': daily.id, 'rowIndex': index, 'columnIndex': 7},
                    'rows': [{'values': [{'userEnteredValue': {'stringValue': value}}]}],
                    'fields': 'userEnteredValue'}})
    if requests:
        workouts.client.batch_update(workouts.spreadsheet_id, {'requests': requests})


def safe_sync_daily_metrics(user_id, date):
    """Export failure must not lose a saved response or leave FSM unfinished."""
    try:
        return sync_daily_metrics(user_id, date)
    except Exception:
        logging.getLogger(__name__).warning('Daily export failed; SQLite data is saved (internal user %s)', user_id)
        return False


def safe_sync_workout(user_id, workout_id):
    try:
        result = sync_workout(user_id, workout_id)
        if result:
            workout = get_workout(user_id, workout_id)
            # Refresh the day flag as well, if metrics already exist.
            started = datetime.fromisoformat(workout[2])
            zone = ZoneInfo(get_user(user_id)['timezone'])
            if started.tzinfo is None:
                started = started.replace(tzinfo=zone)
            sync_daily_metrics(user_id, started.astimezone(zone).date().isoformat())
        return result
    except Exception:
        logging.getLogger(__name__).warning('Workout export failed; SQLite data is saved (internal user %s)', user_id)
        return False

def to_sheets_datetime(iso_datetime):
    dt = datetime.fromisoformat(iso_datetime)

    # Сохраняем местное время тренировки, не переводя в UTC
    dt = dt.replace(tzinfo=None)

    sheets_epoch = datetime(1899, 12, 30)

    return (dt - sheets_epoch).total_seconds() / 86400

def to_sheets_date(iso_datetime):
    dt = datetime.fromisoformat(iso_datetime[:10])
    epoch = datetime(1899, 12, 30)
    return (dt - epoch).days


def _sheet_id(value):
    """Read integer IDs from numeric cells or legacy text, independent of locale."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip().replace(",", "."))
        if number.is_finite() and number == number.to_integral_value():
            return int(number)
    except InvalidOperation:
        pass
    return None
