"""Явная миграция v4 → v5. Работает с указанной базой, сначала создаёт резервную копию."""
import argparse
import hashlib
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from database.metrics import seed, sync_legacy_values

TABLES = [
    """CREATE TABLE metric_questions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
        code TEXT NOT NULL, name TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL,
        unit TEXT NOT NULL DEFAULT '', minimum REAL, maximum REAL,
        builtin INTEGER NOT NULL DEFAULT 0, required INTEGER NOT NULL DEFAULT 0,
        UNIQUE(user_id,code), UNIQUE(user_id,id))""",
    """CREATE TABLE metric_lists (
        user_id INTEGER NOT NULL, period TEXT NOT NULL CHECK(period IN ('morning','evening')),
        question_id INTEGER NOT NULL, position INTEGER NOT NULL,
        PRIMARY KEY(user_id,period,question_id),
        FOREIGN KEY(user_id,question_id) REFERENCES metric_questions(user_id,id))""",
    """CREATE TABLE metric_answers (
        user_id INTEGER NOT NULL, date TEXT NOT NULL, period TEXT NOT NULL,
        question_id INTEGER NOT NULL, value TEXT NOT NULL, missing INTEGER NOT NULL,
        PRIMARY KEY(user_id,date,period,question_id),
        FOREIGN KEY(user_id,question_id) REFERENCES metric_questions(user_id,id))""",
    """CREATE TABLE metric_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
        date TEXT NOT NULL, period TEXT NOT NULL, questions TEXT NOT NULL,
        completed INTEGER NOT NULL DEFAULT 0, UNIQUE(user_id,date,period))""",
    """CREATE TABLE weekly_goals (
        user_id INTEGER NOT NULL REFERENCES users(id), week TEXT NOT NULL,
        target INTEGER NOT NULL CHECK(target>0), PRIMARY KEY(user_id,week))""",
    """CREATE TABLE exercise_priorities (
        user_id INTEGER NOT NULL REFERENCES users(id), exercise_id TEXT NOT NULL,
        PRIMARY KEY(user_id,exercise_id))""",
    """CREATE TABLE chat_messages (
        user_id INTEGER NOT NULL REFERENCES users(id), scope TEXT NOT NULL,
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, sent_at TEXT NOT NULL,
        PRIMARY KEY(user_id,chat_id,message_id))""",
    """CREATE TABLE ui_cards (
        user_id INTEGER NOT NULL REFERENCES users(id), name TEXT NOT NULL,
        chat_id INTEGER NOT NULL, message_ids TEXT NOT NULL,
        complete INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(user_id,name))""",
    """CREATE TABLE sheet_columns (
        user_id INTEGER NOT NULL, period TEXT NOT NULL, question_id INTEGER NOT NULL,
        component TEXT NOT NULL, column_index INTEGER NOT NULL, header TEXT NOT NULL, label TEXT NOT NULL,
        PRIMARY KEY(user_id,period,question_id,component),
        FOREIGN KEY(user_id,question_id) REFERENCES metric_questions(user_id,id))""",
]


def legacy_fingerprints(connection, tables=None):
    """Сверяем прежние записи, не выводя личные данные в логи."""
    if tables is None:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name<>'schema_migrations'")]
    result = {}
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        rows = connection.execute('SELECT * FROM ' + quoted).fetchall()
        digest = hashlib.sha256()
        for row in sorted(rows, key=repr):
            digest.update(repr(row).encode('utf-8') + b'\0')
        result[table] = (len(rows), digest.hexdigest())
    return result


def migrate_v5(database_path):
    path = Path(database_path).resolve(strict=True)
    c = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=10)
    try:
        c.execute('PRAGMA foreign_keys=ON')
        versions = c.execute('SELECT version,owner_telegram_id FROM schema_migrations ORDER BY version').fetchall()
        numbers = [row[0] for row in versions]
        if numbers not in ([1, 2, 3, 4], [1, 2, 3, 4, 5]) or len({row[1] for row in versions}) != 1:
            raise ValueError('Для миграции нужна подготовленная схема v4 или v5.')
        if not c.execute('SELECT 1 FROM users WHERE telegram_user_id=?', (versions[0][1],)).fetchone():
            raise ValueError('Первоначальный владелец не найден. Миграция остановлена.')
        if c.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or c.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Исходная база не прошла проверку целостности.')
        if [r[0] for r in versions] == [1, 2, 3, 4, 5]:
            for sql in TABLES:
                name = sql.split()[2]
                if not c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone():
                    raise ValueError('Неполная схема v5.')
            return False
        before = legacy_fingerprints(c)
        # backup() корректно переносит также данные из SQLite WAL.
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
        backup_path = path.with_name(path.name + '.before-v5-' + stamp + '.backup')
        backup = sqlite3.connect(backup_path)
        try:
            c.backup(backup)
        finally:
            backup.close()
        c.execute('BEGIN IMMEDIATE')
        for sql in TABLES:
            c.execute(sql)
        for (uid,) in c.execute('SELECT id FROM users').fetchall():
            seed(c, uid)
        fields = ('sleep_start','wake_time','sleep_duration_minutes','sleep_score',
                  'productivity','stress','mood','steps','screen_time_minutes')
        for row in c.execute('SELECT user_id,date,' + ','.join(fields) + ' FROM daily_metrics').fetchall():
            values = {key: value for key, value in zip(fields, row[2:]) if value is not None}
            sync_legacy_values(c, row[0], row[1], values)
        c.execute('INSERT INTO schema_migrations VALUES (5,?,?)',
                  (versions[0][1], datetime.now(timezone.utc).isoformat(timespec='seconds')))
        if c.execute('PRAGMA foreign_key_check').fetchall() or c.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Проверка целостности после переноса не пройдена.')
        if legacy_fingerprints(c, before) != before:
            raise ValueError('Прежние записи изменились. Миграция отменена.')
        c.commit()
        return True
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def prepare_for_deployment(database_path):
    """Явный режим релиза: репетиция на копии, затем переход выбранной базы.

    На Amvera singleton останавливает прежнего бота до запуска этой функции.
    Обычный запуск main.py эту функцию не вызывает.
    """
    path = Path(database_path).resolve(strict=True)
    source = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)
    try:
        versions = [row[0] for row in source.execute('SELECT version FROM schema_migrations ORDER BY version')]
        if versions == [1, 2, 3, 4, 5]:
            return migrate_v5(path)  # Проверка без новой копии и повторного переноса.
        if versions != [1, 2, 3, 4]:
            raise ValueError('Неизвестная схема базы. Автоматический переход остановлен.')
        before = legacy_fingerprints(source)
        # Временная копия остаётся на том же сервере, личные данные никуда не отправляются.
        with tempfile.TemporaryDirectory(prefix='.prepare-v5-', dir=path.parent) as directory:
            trial = Path(directory) / 'trial.sqlite3'
            copy = sqlite3.connect(trial)
            try:
                source.backup(copy)
            finally:
                copy.close()
            migrate_v5(trial)
        if legacy_fingerprints(source, before) != before:
            raise ValueError('База менялась во время проверки. Остановите другие экземпляры бота.')
    finally:
        source.close()
    changed = migrate_v5(path)  # Создаёт постоянную резервную копию перед записью.
    print('База обновлена до v5; резервная копия сохранена рядом с ней.', flush=True)
    return changed


def main():
    parser = argparse.ArgumentParser(description='Подготовка v5 на остановленной базе после проверки копии')
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--confirm-offline-copy', action='store_true', required=True)
    args = parser.parse_args()
    print('Миграция v5 применена.' if migrate_v5(args.database) else 'Схема v5 уже подготовлена.')


if __name__ == '__main__':
    main()
