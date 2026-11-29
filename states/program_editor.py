# Состояние редактора; конкретный экран и черновик лежат в данных FSM.
# Сохранённая личная программа хранится в SQLite.
from aiogram.fsm.state import State, StatesGroup


class WeeklyGoalState(StatesGroup):
    target = State()


class ProgramEditor(StatesGroup):
    screen = State()
    text = State()
