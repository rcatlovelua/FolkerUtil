from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from colorama import Fore, Style, init as color_init
from ddgs import DDGS
from dotenv import load_dotenv
from PIL import Image, ImageOps, UnidentifiedImageError

color_init(autoreset=True)


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
STICKERS_DIR = DATA_DIR / "stickers"
STATE_PATH = DATA_DIR / "state.json"
LOG_PATH = DATA_DIR / "folkcat.log"

QUERIES = [
    "мем бро ты умрешь и т.д. вислоухий кот",
    "бро ты умрёшь и так далее кот мем",
    "Folk Valley cat meme",
]

MAX_DOWNLOAD_BYTES = 12 * 1024 * 1024
MIN_IMAGE_SIDE = 160
MAX_SEARCH_RESULTS = 12
DUPLICATE_DISTANCE = 5
UPLOAD_DAILY_DEFAULT = 2
UPLOAD_BATCH_DEFAULT = 10
RETRY_AFTER_TIMEOUT_SECONDS = 5 * 60

BANNER = r"""
 88888888b          dP dP                                       dP   oo dP             d88  \
 88                 88 88                                       88      88              88  \
a88aaaa    .d8888b. 88 88  .dP  .d8888b. 88d888b.    dP    dP d8888P dP 88    dP   .dP  88  \
 88        88'  `88 88 88888"   88ooood8 88'  `88    88    88   88   88 88    88   d8'  88  \
 88        88.  .88 88 88  `8b. 88.  ... 88          88.  .88   88   88 88    88 .88'   88  \
 dP        `88888P' dP dP   `YP `88888P' dP          `88888P'   dP   dP dP    8888P'   d88P \
"""


class TelegramApiError(RuntimeError):
    def __init__(self, code: int, description: str):
        super().__init__(description)
        self.code = code
        self.description = description


class RetryAfterTimeout(RuntimeError):
    pass


def is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return True
    class_names = [cls.__name__.lower() for cls in type(exc).__mro__]
    if any("timeout" in name for name in class_names):
        return True
    message = str(exc).lower()
    return any(phrase in message for phrase in ("timed out", "timeout", "time out"))


class ColorFormatter(logging.Formatter):
    LEVEL_COLORS = {
        logging.DEBUG: Fore.CYAN,
        logging.INFO: Fore.LIGHTGREEN_EX,
        logging.WARNING: Fore.YELLOW,
        logging.ERROR: Fore.LIGHTRED_EX,
        logging.CRITICAL: Fore.RED + Style.BRIGHT,
    }

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        color = self.LEVEL_COLORS.get(record.levelno, "")
        return f"{color}{rendered}{Style.RESET_ALL}" if color else rendered


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} должен быть целым числом.") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} должен быть от {minimum} до {maximum}.")
    return value


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {"uploaded": [], "hashes": [], "dhashes": []}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state root is not an object")
        state.setdefault("uploaded", [])
        state.setdefault("hashes", [])
        state.setdefault("dhashes", [])
        return state
    except (OSError, ValueError, json.JSONDecodeError):
        logging.exception("Не удалось прочитать state.json; начну новую историю.")
        return {"uploaded": [], "hashes": [], "dhashes": []}


def save_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(STATE_PATH)


def dhash(image: Image.Image) -> str:
    sample = ImageOps.grayscale(image).resize((9, 8), Image.Resampling.LANCZOS)
    # Pillow 13 deprecates getdata(); retain compatibility with older releases.
    pixels = list(sample.get_flattened_data()) if hasattr(sample, "get_flattened_data") else list(sample.getdata())
    value = 0
    bit = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            if pixels[offset + col] > pixels[offset + col + 1]:
                value |= 1 << bit
            bit += 1
    return f"{value:016x}"


def is_duplicate(file_hash: str, image_hash: str, state: dict[str, Any]) -> bool:
    if file_hash in state["hashes"]:
        return True
    new_value = int(image_hash, 16)
    for old_hash in state["dhashes"]:
        try:
            if (new_value ^ int(old_hash, 16)).bit_count() <= DUPLICATE_DISTANCE:
                return True
        except (TypeError, ValueError):
            continue
    return False


def prepare_sticker(raw: bytes) -> tuple[bytes, str, str]:
    try:
        source = Image.open(io.BytesIO(raw))
        source.seek(0)
        source = ImageOps.exif_transpose(source)
        if source.width < MIN_IMAGE_SIDE or source.height < MIN_IMAGE_SIDE:
            raise ValueError("картинка слишком маленькая")
        if source.width > 12000 or source.height > 12000:
            raise ValueError("слишком большое разрешение")

        has_alpha = "A" in source.getbands() or "transparency" in source.info
        image = source.convert("RGBA" if has_alpha else "RGB")
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)

        output = io.BytesIO()
        image.save(output, format="WEBP", quality=86, method=4)
        webp = output.getvalue()
        file_hash = hashlib.sha256(webp).hexdigest()
        image_hash = dhash(image)
        return webp, file_hash, image_hash
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("не удалось открыть картинку") from exc


class TelegramBot:
    def __init__(self, token: str):
        self.base_url = f"https://api.telegram.org/bot{token}"

    def call(
        self,
        method: str,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> Any:
        response = requests.post(
            f"{self.base_url}/{method}",
            data=data or {},
            files=files,
            timeout=(10, 45),
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Telegram вернул непонятный ответ: HTTP {response.status_code}") from exc
        if not payload.get("ok"):
            raise TelegramApiError(
                int(payload.get("error_code", response.status_code)),
                str(payload.get("description", "неизвестная ошибка Telegram")),
            )
        return payload.get("result")


def make_pack_name(configured: str, bot_username: str) -> str:
    suffix = f"_by_{bot_username.lower()}"
    raw = configured.strip().lower()
    if not raw:
        raw = "folk_bro_meme"

    raw = re.sub(r"[^a-z0-9_]+", "_", raw)
    raw = re.sub(r"_+", "_", raw).strip("_")

    if raw.endswith(suffix):
        name = raw
    elif "_by_" in raw:
        raise ValueError(
            "TG_PACK_SHORT_NAME содержит суффикс другого бота. "
            f"Имя должно заканчиваться на {suffix}."
        )
    else:
        base = raw[: 64 - len(suffix)].rstrip("_")
        name = f"{base}{suffix}"

    if not name or not name[0].isalpha() or len(name) > 64:
        raise ValueError("Не получилось составить корректное имя стикерпака.")
    return name


def get_pack(bot: TelegramBot, name: str) -> dict[str, Any] | None:
    try:
        return bot.call("getStickerSet", {"name": name})
    except TelegramApiError as exc:
        message = exc.description.upper()
        if exc.code == 400 and ("STICKERSET_INVALID" in message or "NOT FOUND" in message):
            return None
        raise


def search_candidates() -> list[dict[str, Any]]:
    groups: list[list[dict[str, Any]]] = []
    for query in QUERIES:
        try:
            results = DDGS(timeout=15).images(
                query=query,
                region="ru-ru",
                safesearch="moderate",
                max_results=MAX_SEARCH_RESULTS,
                backend="bing",
            )
            clean = [
                item for item in results
                if isinstance(item, dict) and item.get("image")
            ]
            groups.append(clean)
            logging.info("Поиск «%s»: найдено результатов — %d.", query, len(clean))
        except Exception as exc:
            if is_timeout_error(exc):
                raise RetryAfterTimeout(f"Тайм-аут при поиске «{query}»: {exc}") from exc
            groups.append([])
            logging.warning("Поиск «%s» временно не сработал: %s", query, exc)
        time.sleep(1.5)

    # Чередую темы, чтобы один запрос не вытеснил второй.
    ordered: list[dict[str, Any]] = []
    max_length = max((len(group) for group in groups), default=0)
    for index in range(max_length):
        for query, group in zip(QUERIES, groups):
            if index < len(group):
                item = dict(group[index])
                item["search_query"] = query
                ordered.append(item)

    unique: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in ordered:
        url = str(item.get("image", "")).strip()
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique.append(item)
    return unique


def download_image(url: str) -> bytes:
    headers = {"User-Agent": "FolkCatStickerCollector/1.0"}
    try:
        with requests.get(url, headers=headers, stream=True, timeout=(10, 25)) as response:
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
                raise ValueError("файл больше 12 МБ")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ValueError("файл больше 12 МБ")
                chunks.append(chunk)
            return b"".join(chunks)
    except requests.Timeout as exc:
        raise RetryAfterTimeout(f"Тайм-аут при скачивании картинки: {url}") from exc


def daily_uploads(state: dict[str, Any]) -> int:
    today = now_utc().date().isoformat()
    return sum(
        1 for row in state["uploaded"]
        if isinstance(row, dict) and str(row.get("uploaded_at", "")).startswith(today)
    )


def upload_sticker(
    bot: TelegramBot,
    owner_id: int,
    pack_name: str,
    pack_title: str,
    sticker_bytes: bytes,
    create_pack: bool,
) -> None:
    sticker_input = {
        "sticker": "attach://sticker0",
        "emoji_list": ["🐱"],
        "format": "static",
    }
    data: dict[str, Any] = {"user_id": owner_id}
    if create_pack:
        data.update({
            "name": pack_name,
            "title": pack_title,
            "stickers": json.dumps([sticker_input], ensure_ascii=False),
            "sticker_type": "regular",
        })
        method = "createNewStickerSet"
    else:
        data.update({
            "name": pack_name,
            "sticker": json.dumps(sticker_input, ensure_ascii=False),
        })
        method = "addStickerToSet"

    files = {
        "sticker0": ("folkcat.webp", sticker_bytes, "image/webp"),
    }
    bot.call(method, data=data, files=files)


def process_cycle(
    bot: TelegramBot,
    owner_id: int,
    pack_name: str,
    pack_title: str,
    state: dict[str, Any],
    max_per_day: int,
    max_per_cycle: int,
) -> bool:
    uploaded_today = daily_uploads(state)
    if uploaded_today >= max_per_day:
        logging.info("Дневной лимит достигнут (%d); подожду следующего цикла.", max_per_day)
        return False

    candidates = search_candidates()
    if not candidates:
        logging.info("Подходящих результатов поиска нет.")
        return False

    pack = get_pack(bot, pack_name)
    create_pack = pack is None
    current_pack_size = len(pack.get("stickers", [])) if pack else 0
    if current_pack_size >= 120:
        logging.warning("В наборе уже 120 стикеров — достигнут лимит Telegram.")
        return False
    batch_limit = min(
        max_per_cycle,
        max_per_day - uploaded_today,
        120 - current_pack_size,
    )
    uploaded_this_cycle = 0

    for item in candidates:
        if uploaded_this_cycle >= batch_limit:
            break
        source_url = str(item.get("image", ""))
        source_page = str(item.get("url", ""))
        title = str(item.get("title", ""))[:240]
        try:
            raw = download_image(source_url)
            sticker_bytes, file_hash, image_hash = prepare_sticker(raw)
        except (requests.RequestException, ValueError, OSError) as exc:
            logging.debug("Пропускаю %s: %s", source_url, exc)
            continue

        if is_duplicate(file_hash, image_hash, state):
            continue

        filename = f"{file_hash[:20]}.webp"
        STICKERS_DIR.mkdir(parents=True, exist_ok=True)
        sticker_path = STICKERS_DIR / filename
        if not sticker_path.exists():
            sticker_path.write_bytes(sticker_bytes)

        try:
            upload_sticker(
                bot=bot,
                owner_id=owner_id,
                pack_name=pack_name,
                pack_title=pack_title,
                sticker_bytes=sticker_bytes,
                create_pack=create_pack,
            )
        except TelegramApiError as exc:
            if "USER NOT FOUND" in exc.description.upper():
                logging.error(
                    "Telegram не распознал владельца набора. Проверь TG_USER_ID: нужен числовой ID "
                    "твоего личного аккаунта. Сначала открой бота в Telegram и нажми Start, "
                    "затем сверь ID через @userinfobot, исправь .env и перезапусти программу."
                )
            else:
                logging.error("Telegram не принял стикер: %s", exc.description)
            break

        create_pack = False
        uploaded_this_cycle += 1

        record = {
            "uploaded_at": now_utc().isoformat(timespec="seconds"),
            "title": title,
            "search_query": item.get("search_query", ""),
            "source_page": source_page,
            "image_url": source_url,
            "sha256": file_hash,
            "dhash": image_hash,
            "local_file": str(sticker_path.relative_to(APP_DIR)),
        }
        state["uploaded"].append(record)
        state["hashes"].append(file_hash)
        state["dhashes"].append(image_hash)
        save_state(state)

        logging.info("Загружен стикер %d/%d: %s", uploaded_this_cycle, batch_limit, title or filename)
        logging.info("Набор: https://t.me/addstickers/%s", pack_name)
        logging.info("Источник: %s", source_page or source_url)
        if uploaded_this_cycle < batch_limit:
            time.sleep(1.0)

    if uploaded_this_cycle:
        logging.info("За этот цикл загружено %d стикеров.", uploaded_this_cycle)
    else:
        logging.info("Новых непохожих картинок не найдено.")
    return uploaded_this_cycle > 0


def main() -> int:
    load_dotenv(APP_DIR / ".env")

    token = os.getenv("TG_BOT_TOKEN", "").strip()
    owner_raw = os.getenv("TG_USER_ID", "").strip()
    if not token or not owner_raw:
        print(
            "Сначала заполни TG_BOT_TOKEN и TG_USER_ID в файле .env "
            "(инструкция — README.md).",
            file=sys.stderr,
        )
        return 2
    try:
        owner_id = int(owner_raw)
    except ValueError:
        print("TG_USER_ID должен быть числом.", file=sys.stderr)
        return 2

    try:
        interval_minutes = env_int("CHECK_EVERY_MINUTES", 180, 30, 1440)
        max_per_day = env_int("MAX_NEW_PER_DAY", UPLOAD_DAILY_DEFAULT, 1, 120)
        max_per_cycle = env_int("MAX_PER_CYCLE", UPLOAD_BATCH_DEFAULT, 1, 120)
    except ValueError as exc:
        print(f"Ошибка настройки в .env: {exc}", file=sys.stderr)
        return 2
    pack_title = os.getenv("TG_PACK_TITLE", "Бро и Folk Cat").strip()[:64]
    if not pack_title:
        pack_title = "Бро и Folk Cat"

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STICKERS_DIR.mkdir(parents=True, exist_ok=True)
    log_format = "%(asctime)s | %(levelname)s | %(message)s"
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(ColorFormatter(log_format))
    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(log_format))
    logging.basicConfig(level=logging.INFO, handlers=[console_handler, file_handler])
    print(Fore.LIGHTCYAN_EX + Style.BRIGHT + BANNER + Style.RESET_ALL)

    bot = TelegramBot(token)
    while True:
        try:
            bot_info = bot.call("getMe")
            break
        except (requests.RequestException, TelegramApiError, RuntimeError) as exc:
            if is_timeout_error(exc):
                print(f"Тайм-аут Telegram: {exc}. Повтор через 5 минут.")
                try:
                    time.sleep(RETRY_AFTER_TIMEOUT_SECONDS)
                except KeyboardInterrupt:
                    print("Остановлено пользователем.")
                    return 0
                continue
            print(f"Не удалось подключиться к Telegram: {exc}", file=sys.stderr)
            return 1

    bot_username = str(bot_info.get("username", ""))
    if not bot_username:
        print("Telegram не сообщил имя бота.", file=sys.stderr)
        return 1

    try:
        pack_name = make_pack_name(os.getenv("TG_PACK_SHORT_NAME", ""), bot_username)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2

    logging.info("Запущен сборщик. Бот: @%s", bot_username)
    logging.info("Набор: https://t.me/addstickers/%s", pack_name)
    logging.info(
        "Проверка каждые %d мин.; партия до %d; дневной лимит: %d.",
        interval_minutes,
        max_per_cycle,
        max_per_day,
    )
    logging.info("Остановить программу: Ctrl+C.")

    state = load_state()
    try:
        while True:
            wait_seconds = interval_minutes * 60
            try:
                process_cycle(
                    bot=bot,
                    owner_id=owner_id,
                    pack_name=pack_name,
                    pack_title=pack_title,
                    state=state,
                    max_per_day=max_per_day,
                    max_per_cycle=max_per_cycle,
                )
            except RetryAfterTimeout as exc:
                wait_seconds = RETRY_AFTER_TIMEOUT_SECONDS
                logging.warning("%s Повторю попытку через 5 минут.", exc)
            except (requests.RequestException, TelegramApiError, RuntimeError) as exc:
                if is_timeout_error(exc):
                    wait_seconds = RETRY_AFTER_TIMEOUT_SECONDS
                    logging.warning("Тайм-аут: %s Повторю попытку через 5 минут.", exc)
                else:
                    logging.error("Ошибка цикла: %s", exc)
            logging.info("Следующая проверка примерно через %d мин.", max(1, round(wait_seconds / 60)))
            time.sleep(wait_seconds)
    except KeyboardInterrupt:
        logging.info("Остановлено пользователем.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
