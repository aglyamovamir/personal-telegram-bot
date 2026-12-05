# Имена шагов опроса: по ним aiogram выбирает следующий обработчик.
# Временное состояние диалога, не таблица сохранённых метрик.
from aiogram.fsm.state import State, StatesGroup


class DailySurveyState(StatesGroup):
    answer = State()


class MetricSettingsState(StatesGroup):
    value = State()


class DailyScheduleState(StatesGroup):
    morning_time = State()
    evening_time = State()


class DailyEditState(StatesGroup):
    date = State()
    field = State()
    value = State()
