import logging
import requests
from math import ceil
from typing import Dict, List, Tuple, Optional

from shapely.geometry import Point, Polygon
from shapely.ops import nearest_points

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)
from telegram.error import TimedOut, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    ConversationHandler,
    filters,
)
from telegram.request import HTTPXRequest

# =========================
# НАСТРОЙКИ
# =========================
TELEGRAM_TOKEN = "8668918157:AAFQy8T98VmKctVI1_Dak_tzudc0R6XnzVs"
TOMTOM_API_KEY = "CMBgcpn4AMPTQjLV2v5KVrxstIL2nYe4"

TECH_DATA: Dict[str, List[str]] = {
    "Автокраны": ["25 тонн", "40 тонн", "50 тонн", "100 тонн"],
    "Автовышки": ["18 м", "22 м", "28 м", "45 м"],
    "Манипуляторы": ["3 т", "5 т", "10 т"],
    "Экскаваторы": ["Мини-экскаватор", "Колёсный", "Гусеничный"],
}

CHOOSE_CATEGORY, CHOOSE_MODEL, INPUT_PRICE, INPUT_ADDRESS, CHOOSE_ADDRESS = range(5)

# =========================
# ЛОГИ
# =========================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# =========================
# ГРАНИЦЫ СПБ + ЛЕНОБЛАСТИ
# =========================
TOP_LEFT = "61.5,28.5"
BOTTOM_RIGHT = "59.0,32.5"

MIN_LAT = 59.0
MAX_LAT = 61.5
MIN_LON = 28.5
MAX_LON = 32.5

# =========================
# УСЛОВНЫЙ ПОЛИГОН КАД ДЛЯ MVP
# =========================
KAD_POLYGON_COORDS: List[Tuple[float, float]] = [
    (29.68, 59.78),
    (29.80, 59.71),
    (30.10, 59.67),
    (30.42, 59.72),
    (30.63, 59.83),
    (30.74, 60.02),
    (30.64, 60.15),
    (30.38, 60.23),
    (30.02, 60.20),
    (29.78, 60.05),
    (29.68, 59.90),
]

KAD_POLYGON = Polygon(KAD_POLYGON_COORDS)

# =========================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# =========================
def build_keyboard(items: List[str], row_width: int = 2) -> ReplyKeyboardMarkup:
    rows = []
    for i in range(0, len(items), row_width):
        rows.append([KeyboardButton(x) for x in items[i:i + row_width]])
    rows.append([KeyboardButton("Отмена")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def parse_price(text: str) -> float:
    cleaned = text.replace(",", ".").strip()
    return float(cleaned)


def build_map_link(lat: float, lon: float) -> str:
    return f"https://yandex.ru/maps/?pt={lon},{lat}&z=15&l=map"


def is_inside_kad(lat: float, lon: float) -> bool:
    point = Point(lon, lat)
    return KAD_POLYGON.contains(point)


def is_in_spb_region(lat: float, lon: float) -> bool:
    return MIN_LAT <= lat <= MAX_LAT and MIN_LON <= lon <= MAX_LON


def get_nearest_kad_point(lat: float, lon: float) -> Tuple[float, float]:
    point = Point(lon, lat)
    nearest_geom = nearest_points(point, KAD_POLYGON.boundary)[1]
    return nearest_geom.y, nearest_geom.x


def tomtom_geocode_candidates(address: str) -> List[dict]:
    """
    Возвращает несколько найденных адресов через TomTom Geocoding API.
    Только СПб и Ленобласть.
    """
    url = f"https://api.tomtom.com/search/2/geocode/{address}.json"
    params = {
        "key": TOMTOM_API_KEY,
        "countrySet": "RU",
        "language": "ru-RU",
        "limit": 5,
        "view": "Unified",
        "topLeft": TOP_LEFT,
        "btmRight": BOTTOM_RIGHT,
    }

    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    data = response.json()

    results = data.get("results", [])
    candidates = []

    for result in results:
        pos = result.get("position", {})
        address_info = result.get("address", {})

        lat = pos.get("lat")
        lon = pos.get("lon")
        freeform = address_info.get("freeformAddress", "")

        if lat is None or lon is None:
            continue

        if not is_in_spb_region(lat, lon):
            continue

        candidates.append({
            "label": freeform,
            "lat": lat,
            "lon": lon,
        })

    return candidates


def tomtom_route_distance_km(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
) -> float:
    """
    Считает расстояние ПО ДОРОГАМ через TomTom Routing API.
    """
    url = (
        "https://api.tomtom.com/routing/1/calculateRoute/"
        f"{origin_lat},{origin_lon}:{dest_lat},{dest_lon}/json"
    )
    params = {
        "key": TOMTOM_API_KEY,
        "routeType": "fastest",
        "traffic": "true",
    }

    response = requests.get(url, params=params, timeout=30)
    response.raise_for_status()
    data = response.json()

    routes = data.get("routes", [])
    if not routes:
        raise ValueError("TomTom не вернул маршрут")

    summary = routes[0].get("summary", {})
    length_meters = summary.get("lengthInMeters")

    if length_meters is None:
        raise ValueError("TomTom не вернул длину маршрута")

    return length_meters / 1000.0


def calculate_delivery_distance_km(lat: float, lon: float) -> float:
    if is_inside_kad(lat, lon):
        return 0.0

    kad_lat, kad_lon = get_nearest_kad_point(lat, lon)

    return tomtom_route_distance_km(
        origin_lat=kad_lat,
        origin_lon=kad_lon,
        dest_lat=lat,
        dest_lon=lon,
    )


async def send_result(update: Update, context: ContextTypes.DEFAULT_TYPE, chosen: dict):
    lat = chosen["lat"]
    lon = chosen["lon"]
    full_address = chosen["label"]

    inside = is_inside_kad(lat, lon)
    distance_km = calculate_delivery_distance_km(lat, lon)
    price_per_km = context.user_data["price_per_km"]

    delivery_price = 0.0 if inside else distance_km * price_per_km
    map_link = build_map_link(lat, lon)

    category = context.user_data.get("category", "-")
    model = context.user_data.get("model", "-")

    result_text = (
        f"Техника: {category}\n"
        f"Модификация: {model}\n"
        f"Цена за 1 км: {price_per_km:.2f} ₽\n\n"
        f"Адрес: {full_address}\n"
        f"Координаты: {lat:.6f}, {lon:.6f}\n"
        f"Точка на карте: {map_link}\n\n"
        f"Внутри КАД: {'Да' if inside else 'Нет'}\n"
        f"Расстояние по дороге от КАД: {distance_km:.2f} км\n"
        f"Стоимость доставки: {ceil(delivery_price):.0f} ₽"
    )

    await update.message.reply_text(result_text, reply_markup=ReplyKeyboardRemove())
    await update.message.reply_text("Для нового расчёта нажмите /start")


# =========================
# ХЕНДЛЕРЫ
# =========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    keyboard = build_keyboard(list(TECH_DATA.keys()), row_width=2)

    await update.message.reply_text(
        "Выберите тип техники:",
        reply_markup=keyboard,
    )
    return CHOOSE_CATEGORY


async def choose_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if text == "Отмена":
        return await cancel(update, context)

    if text not in TECH_DATA:
        await update.message.reply_text("Пожалуйста, выберите технику кнопкой.")
        return CHOOSE_CATEGORY

    context.user_data["category"] = text
    keyboard = build_keyboard(TECH_DATA[text], row_width=2)

    await update.message.reply_text(
        f"Вы выбрали: {text}\nТеперь выберите модификацию:",
        reply_markup=keyboard,
    )
    return CHOOSE_MODEL


async def choose_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if text == "Отмена":
        return await cancel(update, context)

    category = context.user_data.get("category")
    if not category:
        await update.message.reply_text("Сессия сброшена. Нажмите /start")
        return ConversationHandler.END

    if text not in TECH_DATA[category]:
        await update.message.reply_text("Пожалуйста, выберите модификацию кнопкой.")
        return CHOOSE_MODEL

    context.user_data["model"] = text

    await update.message.reply_text(
        "Введите цену за 1 км в рублях.\nНапример: 150",
        reply_markup=ReplyKeyboardRemove(),
    )
    return INPUT_PRICE


async def input_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if text.lower() == "отмена":
        return await cancel(update, context)

    try:
        price_per_km = parse_price(text)
        if price_per_km < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите корректную цену за 1 км. Например: 150")
        return INPUT_PRICE

    context.user_data["price_per_km"] = price_per_km

    await update.message.reply_text(
        "Теперь введите адрес в Санкт-Петербурге или Ленинградской области.\n"
        "Например:\n"
        "Гатчина\n"
        "Всеволожск, Октябрьский проспект 10\n"
        "Выборгское шоссе 372"
    )
    return INPUT_ADDRESS


async def input_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    address = update.message.text.strip()

    if address.lower() == "отмена":
        return await cancel(update, context)

    await update.message.reply_text("Ищу возможные адреса, подождите...")

    try:
        logger.info("Пробую геокодинг через TomTom: %s", address)
        candidates = tomtom_geocode_candidates(address)

        if not candidates:
            await update.message.reply_text(
                "Не удалось найти адрес в пределах Санкт-Петербурга и Ленинградской области.\n"
                "Попробуйте указать точнее."
            )
            return INPUT_ADDRESS

        context.user_data["address_candidates"] = candidates

        buttons = [c["label"] for c in candidates]
        keyboard = build_keyboard(buttons, row_width=1)

        await update.message.reply_text(
            "Выберите точный адрес из найденных вариантов:",
            reply_markup=keyboard,
        )
        return CHOOSE_ADDRESS

    except requests.RequestException as e:
        logger.exception("Ошибка запроса к TomTom API: %s", e)
        await update.message.reply_text(
            "Ошибка подключения к TomTom API.\nПопробуйте ещё раз позже."
        )
        return INPUT_ADDRESS

    except Exception as e:
        logger.exception("Неожиданная ошибка при поиске адреса: %s", e)
        await update.message.reply_text(
            "Не удалось найти адрес.\nПопробуйте другой вариант."
        )
        return INPUT_ADDRESS


async def choose_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if text == "Отмена":
        return await cancel(update, context)

    candidates = context.user_data.get("address_candidates", [])
    chosen = None

    for item in candidates:
        if item["label"] == text:
            chosen = item
            break

    if chosen is None:
        await update.message.reply_text("Пожалуйста, выберите адрес кнопкой.")
        return CHOOSE_ADDRESS

    try:
        await send_result(update, context, chosen)
        return ConversationHandler.END
    except requests.RequestException as e:
        logger.exception("Ошибка запроса к TomTom API: %s", e)
        await update.message.reply_text(
            "Ошибка подключения к TomTom API.\nПопробуйте ещё раз позже."
        )
        return CHOOSE_ADDRESS
    except Exception as e:
        logger.exception("Неожиданная ошибка при расчёте: %s", e)
        await update.message.reply_text(
            "Не удалось рассчитать маршрут.\nПопробуйте другой адрес."
        )
        return CHOOSE_ADDRESS


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Расчёт отменён. Для нового расчёта нажмите /start",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Ошибка во время обработки update:", exc_info=context.error)


# =========================
# MAIN
# =========================
def main():
    request = HTTPXRequest(
        connect_timeout=20.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )

    app = ApplicationBuilder().token(TELEGRAM_TOKEN).request(request).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CHOOSE_CATEGORY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_category)
            ],
            CHOOSE_MODEL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_model)
            ],
            INPUT_PRICE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, input_price)
            ],
            INPUT_ADDRESS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, input_address)
            ],
            CHOOSE_ADDRESS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_address)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(conv_handler)
    app.add_error_handler(error_handler)

    print("Бот запущен...")

    app.run_polling(
        poll_interval=2.0,
        timeout=30,
        bootstrap_retries=5,
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    try:
        main()
    except (TimedOut, NetworkError) as e:
        print("Ошибка сети при запуске бота:", e)
        print("Проверь интернет, VPN или доступ к api.telegram.org")
    except Exception as e:
        print("Неожиданная ошибка запуска:", e)
        raise