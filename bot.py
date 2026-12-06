import sys
import time
import logging
import threading
import telebot
from telebot import types

from data_manager import staff_mgr, load_config
from webapp_server import start_webapp_server_in_thread

# Logging configuration
logging.basicConfig(
    format="%(asctime)s (%(filename)s:%(lineno)d %(threadName)s) %(levelname)s - %(name)s: \"%(message)s\"",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
logger = logging.getLogger("AQUA_ADMIN_BOT")

cfg = load_config()
BOT_TOKEN = cfg.get("bot_token")
if not BOT_TOKEN:
    logger.error("Критическая ошибка: bot_token не указан в config.json или .env!")
    sys.exit(1)

CACHE_TTL = cfg.get("cache_ttl_minutes", 5) * 60
WEBAPP_URL = (cfg.get("webapp_url") or "").strip()
WEBAPP_PORT = int(cfg.get("webapp_port", 8080))

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")


def _safe_send_message(chat_id, text, reply_markup=None, disable_preview=True):
    try:
        return bot.send_message(
            chat_id,
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_preview,
        )
    except Exception as e:
        logger.warning(f"Ошибка отправки HTML сообщения ({chat_id}): {e}. Пробуем без HTML...")
        try:
            import re
            clean_text = re.sub(r"<[^>]+>", "", text)
            return bot.send_message(
                chat_id,
                clean_text,
                parse_mode=None,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_preview,
            )
        except Exception as e2:
            logger.error(f"Не удалось отправить сообщение ({chat_id}): {e2}")
            return None


def get_app_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    if WEBAPP_URL:
        markup.add(
            types.InlineKeyboardButton(
                "📱 Открыть AQUA Admin Panel",
                web_app=types.WebAppInfo(url=WEBAPP_URL),
            )
        )
    return markup


def _clear_old_reply_keyboard(chat_id):
    """Удаляет старую ReplyKeyboard у пользователей, которые раньше пользовались кнопками."""
    try:
        tmp = bot.send_message(chat_id, "⏳", reply_markup=types.ReplyKeyboardRemove())
        bot.delete_message(chat_id, tmp.message_id)
    except Exception:
        pass


def _deny_access(user_id):
    """Отказ в доступе и удаление клавиатуры, если Telegram ID не найден в таблице."""
    text = (
        "⛔ <b>Доступ запрещён.</b>\n\n"
        f"Ваш Telegram ID (<code>{user_id}</code>) не найден в таблице администрации."
    )
    _safe_send_message(user_id, text, reply_markup=types.ReplyKeyboardRemove())


def _send_panel_entry(user_id, adm, clear_kb=False):
    if clear_kb:
        _clear_old_reply_keyboard(user_id)

    if not WEBAPP_URL:
        _safe_send_message(
            user_id,
            "⚠️ <b>WEBAPP_URL не настроен на сервере.</b>\nУкажите HTTPS-ссылку Mini App в переменных окружения.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
        return

    perm_note = (
        "\n<i>(Активен перманентный доступ руководства)</i>"
        if adm.get("is_permanent_fallback")
        else ""
    )
    text = (
        f"👋 Привет, <b>{adm['nick']}</b>!\n"
        f"Доступ к <b>AQUA Admin Panel</b> подтверждён.{perm_note}\n\n"
        "Нажми кнопку ниже, чтобы открыть панель:"
    )
    _safe_send_message(user_id, text, reply_markup=get_app_inline_keyboard())


# --- Handlers ---

@bot.message_handler(commands=["start", "help", "app"])
def cmd_start(message):
    user_id = message.from_user.id
    adm = staff_mgr.resolve_user_profile(user_id, message.from_user.username, message.from_user.first_name)
    if not adm:
        _deny_access(user_id)
        return
    _send_panel_entry(user_id, adm, clear_kb=True)


@bot.message_handler(func=lambda msg: True, content_types=["text", "photo", "document", "sticker", "voice"])
def handle_any_message(message):
    user_id = message.from_user.id
    adm = staff_mgr.resolve_user_profile(user_id, message.from_user.username, message.from_user.first_name)
    if not adm:
        _deny_access(user_id)
        return
    _send_panel_entry(user_id, adm, clear_kb=False)


def background_sync_worker():
    logger.info("Фоновый поток авто-синхронизации таблицы запущен.")
    while True:
        try:
            time.sleep(CACHE_TTL)
            ok, res = staff_mgr.fetch_and_parse()
            if ok:
                logger.info(f"Фоновая авто-синхронизация успешна: {res}")
            else:
                logger.warning(f"Фоновая синхронизация завершилась с ошибкой: {res}")
        except Exception as e:
            logger.error(f"Исключение в потоке синхронизации: {e}")
            time.sleep(60)


def main():
    print("=" * 60)
    print("🚀 Запуск AQUA Admin Panel BOT + MINI APP (@aqua18admin_bot)...")
    print("=" * 60)

    logger.info("Загрузка данных из таблицы при старте...")
    ok, res = staff_mgr.fetch_and_parse()
    if ok:
        logger.info(f"Начальная загрузка успешна: {res}")
    else:
        logger.error(f"Не удалось загрузить начальные данные: {res}")

    # Устанавливаем постоянную кнопку меню Telegram (слева от поля ввода)
    if WEBAPP_URL:
        try:
            bot.set_chat_menu_button(
                menu_button=types.MenuButtonWebApp(
                    type="web_app",
                    text="Панель",
                    web_app=types.WebAppInfo(url=WEBAPP_URL),
                )
            )
            logger.info(f"Кнопка меню Telegram (MenuButtonWebApp) настроена на {WEBAPP_URL}")
        except Exception as e:
            logger.warning(f"Не удалось установить MenuButtonWebApp: {e}")

    # Запуск HTTP сервера Mini App в фоне
    start_webapp_server_in_thread(host="0.0.0.0", port=WEBAPP_PORT)

    # Запуск фоновой синхронизации Google Таблицы
    t = threading.Thread(target=background_sync_worker, daemon=True)
    t.start()

    logger.info("Бот готов к приёму сообщений (infinity_polling)...")
    bot.infinity_polling(timeout=20, long_polling_timeout=20)


if __name__ == "__main__":
    main()
