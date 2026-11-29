# Главное меню: reply-кнопка отправляет обычный текст от пользователя.
# Реакция на текст определяется обработчиками в handlers/.
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


main_menu = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🌅 Утро"),
            KeyboardButton(text="🌙 Вечер")
        ],
        [
            KeyboardButton(text="🏋️ Тренировка"),
            KeyboardButton(text="📊 Аналитика")
        ],
        [
            KeyboardButton(text="📚 История")
        ]
    ],
    resize_keyboard=True,
    is_persistent=True
)
