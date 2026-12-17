"""VPN-бот: пробный ключ, оплата CrystalPay (карта/СБП), ключи создаются в панели 3x-ui.

Переменные окружения (или файл .env / env.txt рядом с ботом):
  BOT_TOKEN, CP_LOGIN, CP_SECRET, PANEL_URL, PANEL_USER, PANEL_PASS,
  INBOUND_ID (по умолчанию 1), ADMIN_ID (можно несколько через запятую),
  SUPPORT (ник поддержки), SERVER_HOST (необязательно, IP/домен для ссылки),
  DATA_DIR или DB_PATH (необязательно, где хранить базу)

Установка: pip install -U aiogram aiohttp
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup as KB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vpn-bot")

# месяцев: (название, цена в рублях, дней доступа)
PLANS = {
    1: ("1 месяц", 100, 30),
    3: ("3 месяца", 250, 90),
    12: ("1 год", 700, 365),
}
TRIAL_DAYS = 3
KEY_NAME = "VPN-Техник"
DIR = Path(__file__).parent

# Читаем .env / env.txt, если они есть. Переменные хостинга имеют приоритет.
for env_name in (".env", "env.txt"):
    env_path = DIR / env_name
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                name, value = line.split("=", 1)
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(name.strip(), value)
        break

SUPPORT = os.environ.get("SUPPORT", "Am36036").lstrip("@")
REQUIRED_ENV = ["BOT_TOKEN", "CP_LOGIN", "CP_SECRET", "PANEL_URL", "PANEL_USER", "PANEL_PASS", "ADMIN_ID"]

# Папка для базы: DB_PATH, затем DATA_DIR, затем /data (постоянное хранилище), затем папка бота
if os.environ.get("DB_PATH"):
    DB_PATH = Path(os.environ["DB_PATH"])
else:
    data_dir = Path(os.environ.get("DATA_DIR") or ("/data" if Path("/data").is_dir() else DIR))
    data_dir.mkdir(parents=True, exist_ok=True)
    DB_PATH = data_dir / "bot.db"

db = sqlite3.connect(DB_PATH)
db.execute("CREATE TABLE IF NOT EXISTS keys(key TEXT PRIMARY KEY, user INTEGER, kind TEXT, expires REAL)")
db.execute("CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user INTEGER, created REAL, plan INTEGER)")
db.commit()

dp = Dispatcher()

MENU = KB(inline_keyboard=[
    [B(text="🎁 Попробовать бесплатно", callback_data="trial", style="success")],
    *[[B(text=f"💳 {title}: {price} ₽", callback_data=f"buy:{plan}", style="success")]
      for plan, (title, price, _days) in PLANS.items()],
    [B(text="🔑 Мои ключи", callback_data="my", style="success")],
    [B(text="📖 Как подключиться", callback_data="help", style="success")],
    [B(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT}", style="success")],
])

HELP_TEXT = (
    "📖 Как подключиться к VPN\n\n"
    "1️⃣ Скачайте приложение (подойдёт любое из списка):\n"
    "🤖 Android: Hiddify или v2rayNG (Google Play)\n"
    "🍏 iPhone / iPad: Streisand, V2Box или Happ (App Store)\n"
    "💻 Windows / Mac: Hiddify (hiddify.com) или v2rayN\n\n"
    "2️⃣ Получите ключ в боте: «🎁 Попробовать бесплатно» или купите тариф.\n\n"
    "3️⃣ Нажмите на ключ в сообщении бота, он скопируется. "
    "Он начинается с vless://\n\n"
    "4️⃣ Откройте приложение и нажмите «Добавить из буфера обмена» "
    "(или значок «+» и «Импорт из буфера»).\n\n"
    "5️⃣ Выберите добавленный сервер и нажмите кнопку подключения. Готово!\n\n"
    f"Не получается? Напишите в поддержку: @{SUPPORT}"
)
HINT = "\n\nКак подключиться: нажмите /start, затем «📖 Как подключиться»."


# ---------- общие функции ----------

def check_config():
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise SystemExit("Не заполнены переменные окружения: " + ", ".join(missing))


def admin_ids():
    """ADMIN_ID может содержать несколько ID через запятую, точку с запятой или пробел."""
    raw = os.environ.get("ADMIN_ID", "")
    return [int(x) for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit()]


async def who(bot, user):
    try:
        chat = await bot.get_chat(user)
        name = f"@{chat.username}" if chat.username else (chat.full_name or "")
    except Exception:
        name = ""
    return f"{user} {name}".strip()


async def notify_admin(bot, text):
    for admin in admin_ids():
        try:
            await bot.send_message(admin, text)
        except Exception:
            log.exception("Не удалось написать администратору %s", admin)


# ---------- панель 3x-ui ----------

def panel_session():
    # unsafe=True нужен, чтобы куки работали, когда панель открыта по IP
    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        timeout=aiohttp.ClientTimeout(total=20),
        connector=aiohttp.TCPConnector(ssl=False),
    )


def panel_bases(raw):
    """Варианты адреса панели: сначала указанный в PANEL_URL, затем другой протокол."""
    raw = raw.strip().rstrip("/")
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        other = "https" if scheme == "http" else "http"
        return [f"{scheme}://{rest}", f"{other}://{rest}"]
    return [f"http://{raw}", f"https://{raw}"]


async def panel_json(response, what):
    """Читает ответ панели как JSON и объясняет, если там что-то другое."""
    text = await response.text()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(
            f"панель ({what}) ответила HTTP {response.status} и не JSON. "
            "Проверьте путь в PANEL_URL (например, /vpn)."
        )
    if not data.get("success"):
        raise RuntimeError(f"панель ({what}): {data.get('msg') or 'ошибка без описания'}")
    return data


def parse(value):
    """Панель может вернуть поле и строкой JSON, и уже готовым объектом."""
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value) if value else {}
    return value or {}


def find_csrf(html, session, base):
    """Ищет CSRF-токен на странице входа панели (в meta, в скрытом поле или в куках)."""
    patterns = [
        r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\']\s+name=["\']csrf-token',
        r'name=["\']_?csrf["\'][^>]*value=["\']([^"\']+)',
        r'value=["\']([^"\']+)["\'][^>]*name=["\']_?csrf',
        r'csrf[_-]?token["\']?\s*[:=]\s*["\']([^"\']+)',
    ]
    for pattern in patterns:
        m = re.search(pattern, html, re.IGNORECASE)
        if m:
            return m.group(1)
    for cookie in session.cookie_jar:
        if "csrf" in cookie.key.lower():
            return cookie.value
    return None


async def open_panel(session):
    """Входит в панель с CSRF-токеном и возвращает базовый адрес, по которому вход прошёл."""
    creds = {"username": os.environ["PANEL_USER"], "password": os.environ["PANEL_PASS"]}
    errors = []
    for base in panel_bases(os.environ["PANEL_URL"]):
        try:
            # 1. Открываем страницу входа: там панель выдаёт CSRF-токен и ставит куки
            async with session.get(f"{base}/login") as r:
                page = await r.text()
            token = find_csrf(page, session, base)
            if not token:
                log.error("CSRF-токен не найден на странице входа. Начало страницы: %s", page[:500])
                raise RuntimeError("не найден CSRF-токен на странице входа панели")
            # 2. Отправляем логин вместе с токеном
            headers = {"X-CSRF-Token": token, "Referer": f"{base}/login", "Origin": base}
            data = dict(creds, _csrf=token, csrf_token=token)
            async with session.post(f"{base}/login", data=data, headers=headers) as r:
                await panel_json(r, "вход")
            return base
        except RuntimeError:
            # Панель ответила, но вход отклонён или путь неверный: другой протокол не поможет
            raise
        except Exception as e:
            errors.append(f"{base}: {type(e).__name__}: {e}")
            log.error("Панель не ответила по адресу %s: %s", base, errors[-1])
    raise RuntimeError("панель не отвечает по адресу PANEL_URL. " + " | ".join(errors))


async def build_link(s, base, tag, days):
    """Создаёт клиента в панели и возвращает ссылку vless://."""
    inbound_id = int(os.environ.get("INBOUND_ID", "1"))

    async with s.get(f"{base}/panel/api/inbounds/get/{inbound_id}") as r:
        inbound = (await panel_json(r, "получение подключения")).get("obj")
    if not inbound:
        raise RuntimeError(f"подключение (inbound) №{inbound_id} не найдено в панели")
    if inbound.get("protocol") != "vless":
        raise RuntimeError("бот умеет только VLESS")

    stream = parse(inbound.get("streamSettings"))
    if stream.get("security") != "reality":
        raise RuntimeError("бот умеет только VLESS + Reality")
    reality = stream.get("realitySettings") or {}
    inner = reality.get("settings") or {}
    pbk = inner.get("publicKey") or reality.get("publicKey")
    if not pbk:
        raise RuntimeError("в подключении не найден publicKey для Reality")
    fp = inner.get("fingerprint") or reality.get("fingerprint") or "chrome"
    sni = (reality.get("serverNames") or [""])[0]
    sid = (reality.get("shortIds") or [""])[0]
    network = stream.get("network", "tcp")

    clients = parse(inbound.get("settings")).get("clients") or [{}]
    flow = clients[0].get("flow", "")

    client_id = str(uuid.uuid4())
    client = {
        "id": client_id,
        "flow": flow,
        "email": f"{tag}-{int(time.time())}",
        "limitIp": 0,
        "totalGB": 0,
        "expiryTime": int((time.time() + days * 86400) * 1000),
        "enable": True,
        "tgId": "",
        "subId": uuid.uuid4().hex[:16],
        "comment": "",
        "reset": 0,
    }
    data = {"id": inbound_id, "settings": json.dumps({"clients": [client]})}
    async with s.post(f"{base}/panel/api/inbounds/addClient", data=data) as r:
        await panel_json(r, "создание клиента")

    host = os.environ.get("SERVER_HOST") or urlparse(base).hostname
    params = f"type={network}&security=reality&pbk={pbk}&fp={fp}&sni={sni}&sid={sid}&spx=%2F"
    if flow:
        params += f"&flow={flow}"
    return f"vless://{client_id}@{host}:{inbound['port']}?{params}#{quote(KEY_NAME)}"


async def create_key(days, tag):
    """Входит в панель, создаёт клиента на нужное число дней и возвращает ссылку."""
    async with panel_session() as s:
        base = await open_panel(s)
        return await build_link(s, base, tag, days)


async def issue_key(user, kind, days):
    """Создаёт ключ в панели и запоминает его в базе."""
    link = await create_key(days, f"u{user}")
    db.execute("INSERT INTO keys VALUES(?,?,?,?)", (link, user, kind, time.time() + days * 86400))
    db.commit()
    return link


async def check_panel():
    """Проверяет связь с панелью без создания ключа. Используется командой /panel."""
    async with panel_session() as s:
        base = await open_panel(s)
        inbound_id = int(os.environ.get("INBOUND_ID", "1"))
        async with s.get(f"{base}/panel/api/inbounds/get/{inbound_id}") as r:
            inbound = (await panel_json(r, "получение подключения")).get("obj")
        if not inbound:
            raise RuntimeError(f"подключение №{inbound_id} не найдено")
        return f"Панель доступна: {base}\nПодключение №{inbound_id}: {inbound.get('remark', '')} ({inbound.get('protocol')})"


# ---------- оплата CrystalPay ----------

async def crystalpay(method, **data):
    data.update(auth_login=os.environ["CP_LOGIN"], auth_secret=os.environ["CP_SECRET"])
    url = f"https://api.crystalpay.io/v3/invoice/{method}/"
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=data) as response:
            result = await response.json(content_type=None)
    if result.get("error"):
        raise RuntimeError(result.get("errors"))
    return result


# ---------- бот ----------

@dp.message(CommandStart())
async def start(message):
    await message.answer("VPN Техник. Выберите действие:", reply_markup=MENU)


@dp.callback_query(F.data == "help")
async def help_cb(call):
    await call.message.answer(HELP_TEXT)
    await call.answer()


@dp.callback_query(F.data == "trial")
async def trial(call):
    user = call.from_user.id
    if db.execute("SELECT 1 FROM keys WHERE user=? AND kind='trial'", (user,)).fetchone():
        await call.answer("Пробный ключ вы уже получали", show_alert=True)
        return
    await call.answer()
    try:
        key = await issue_key(user, "trial", TRIAL_DAYS)
    except Exception as e:
        log.exception("Не удалось создать пробный ключ")
        await call.message.answer(f"Не получилось выдать ключ, напишите в поддержку: @{SUPPORT}")
        await notify_admin(call.bot, f"❌ Пробный ключ не создан для {user}\nПричина: {e}")
        return
    await call.message.answer(f"Ваш пробный ключ на {TRIAL_DAYS} дня:\n\n{key}{HINT}")
    await notify_admin(call.bot, f"🎁 Пробный ключ\nПользователь: {await who(call.bot, user)}")


@dp.callback_query(F.data == "my")
async def my_keys(call):
    rows = db.execute("SELECT key, expires FROM keys WHERE user=?", (call.from_user.id,)).fetchall()
    lines = []
    for key, expires in rows:
        until = time.strftime("%d.%m.%Y", time.localtime(expires)) if expires else "?"
        lines.append(f"До {until}:\n{key}")
    await call.message.answer("\n\n".join(lines) or "Ключей пока нет.")
    await call.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def buy(call):
    await call.answer()
    plan = int(call.data.split(":")[1])
    try:
        invoice = await crystalpay("create", amount=PLANS[plan][1], type="purchase", lifetime=30)
    except Exception:
        log.exception("Не удалось создать счёт")
        await call.message.answer("Оплата сейчас недоступна, попробуйте позже.")
        return
    db.execute("INSERT INTO orders VALUES(?,?,?,?)", (invoice["id"], call.from_user.id, time.time(), plan))
    db.commit()
    await call.message.answer(
        "Оплатите счёт. Ключ придёт сам после оплаты.",
        reply_markup=KB(inline_keyboard=[[B(text="💳 Оплатить", url=invoice["url"], style="success")]]),
    )


@dp.message(Command("panel"))
async def panel_status(message):
    """Проверка связи с панелью. Только для администратора."""
    if message.from_user.id not in admin_ids():
        return
    try:
        text = await check_panel()
    except Exception as e:
        log.exception("Проверка панели не прошла")
        text = f"❌ Панель недоступна: {e}"
    await message.answer(text)


@dp.message(Command("give"))
async def give(message, command: CommandObject):
    """Бесплатный ключ по ID. Только для администратора."""
    if message.from_user.id not in admin_ids():
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not 1 <= int(parts[1]) <= 3650:
        await message.answer("Формат: /give ID дни\nПример: /give 123456789 30")
        return
    user, days = int(parts[0]), int(parts[1])
    try:
        key = await issue_key(user, "gift", days)
    except Exception as e:
        log.exception("Не удалось создать подарочный ключ")
        await message.answer(f"Не получилось создать ключ: {e}")
        return
    try:
        await message.bot.send_message(user, f"Вам выдан ключ на {days} дн.:\n\n{key}{HINT}")
        status = "и отправлен пользователю"
    except Exception:
        status = "но пользователю отправить не удалось (он не запускал бота), перешлите ему сами"
    await message.answer(f"Ключ на {days} дн. создан {status}:\n\n{key}")


async def watch_payments(bot):
    warned = set()
    while True:
        for invoice_id, user, created, plan in db.execute("SELECT * FROM orders").fetchall():
            try:
                info = await crystalpay("info", id=invoice_id)
                if info.get("state") == "payed":
                    title, price, days = PLANS[plan]
                    try:
                        key = await issue_key(user, "paid", days)
                    except Exception as e:
                        log.exception("Не удалось создать ключ для оплаченного заказа %s", invoice_id)
                        if invoice_id not in warned:
                            warned.add(invoice_id)
                            await bot.send_message(user, f"Оплата получена, ключ пришлём чуть позже. Поддержка: @{SUPPORT}")
                            await notify_admin(
                                bot,
                                f"⚠️ Оплачено, но ключ НЕ создан!\nТариф: {title}, {price} ₽\n"
                                f"Покупатель: {await who(bot, user)}\nСчёт: {invoice_id}\nПричина: {e}",
                            )
                        continue
                    db.execute("DELETE FROM orders WHERE id=?", (invoice_id,))
                    db.commit()
                    warned.discard(invoice_id)
                    await bot.send_message(user, f"Оплачено! Ваш ключ:\n\n{key}{HINT}")
                    await notify_admin(
                        bot,
                        f"💰 Новая покупка\nТариф: {title} ({days} дн.)\nСумма: {price} ₽\n"
                        f"Покупатель: {await who(bot, user)}",
                    )
                elif time.time() - created > 3600:
                    db.execute("DELETE FROM orders WHERE id=?", (invoice_id,))
                    db.commit()
            except Exception:
                log.exception("Ошибка проверки счёта %s", invoice_id)
            await asyncio.sleep(1)
        await asyncio.sleep(10)


async def main():
    check_config()
    bot = Bot(os.environ["BOT_TOKEN"])
    watcher = asyncio.create_task(watch_payments(bot))
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    asyncio.run(main())
