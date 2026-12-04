# main.py
# CheckDoc: веб-чат (Streamlit) + Telegram-бот (aiogram, подпроцесс)
# Работа с ИИ: OpenAI Responses API (Assistants API закрыт 26.08.2026)

import os
import sys
import json
import time
import hashlib
import asyncio
import logging
import platform
import warnings
import threading
import subprocess
import tempfile
import re
from html import escape

warnings.filterwarnings("ignore", category=DeprecationWarning)

# ============================================================
# ====================   ЛОГИ И РЕЖИМ   ======================
# ============================================================

logger = logging.getLogger("checkdoc")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("[%(levelname)s] %(asctime)s %(name)s: %(message)s"))
    logger.addHandler(_h)

# 'web' (Streamlit) или 'bot' (подпроцесс с Telegram-ботом)
RUN_MODE = os.getenv("RUN_MODE", "web").lower().strip()

# ============================================================
# ====================   КОНФИГУРАЦИЯ   ======================
# ============================================================

DEFAULT_MODEL = "gpt-5.4"

DEFAULT_INSTRUCTIONS = (
    "Роль: виртуальный медицинский помощник CheckDoc. "
    "Отвечать на русском языке, структурированно и по делу. "
    "Уточнять симптомы, называть возможные причины, перечислять признаки, "
    "при которых нужна срочная медицинская помощь, и рекомендовать обращение к врачу. "
    "Окончательные диагнозы не ставить, дозировки лекарств без назначения врача не определять. "
    "Ответ не заменяет очный прием специалиста. "
    "Не отвечать на вопросы, не связанные с медициной и работой врача: "
    "не обсуждать политику, религию, секс, вопросы о создателе и устройстве помощника "
    "и любые другие темы вне медицины. "
    "Не распространять личную информацию, не давать советы по психологии и психиатрии, "
    "не обсуждать конкретные лекарства и их дозировки. "
    "Форматирование: допустимы заголовки, жирный шрифт и маркированные списки. "
    "Таблицы не использовать: любые сравнения и перечни оформлять списком."
)

# Имена переменных: секреты Streamlit и окружение подпроцесса
ENV_KEYS = {
    "api_key": "OPENAI_API_KEY",
    "telegram_token": "TELEGRAM_TOKEN",
    "prompt_id": "PROMPT_ID",
    "prompt_version": "PROMPT_VERSION",
    "model": "OPENAI_MODEL",
    "instructions": "SYSTEM_INSTRUCTIONS",
}

TELEGRAM_LINK = "https://t.me/MedAdvice_bot"
PID_FILE = os.path.join(tempfile.gettempdir(), "checkdoc_bot.pid")


def load_config(getter) -> dict:
    """Читает настройки через getter(name) -> значение или None."""

    def g(name: str, default: str = "") -> str:
        value = getter(name)
        return str(value).strip() if value not in (None, "") else default

    # Совместимость: GPT_ID вида pmpt_... трактуется как ID промпта
    legacy_id = g("GPT_ID")
    prompt_id = g("PROMPT_ID") or (legacy_id if legacy_id.startswith("pmpt_") else "")

    return {
        "api_key": g("OPENAI_API_KEY"),
        "telegram_token": g("TELEGRAM_TOKEN"),
        "prompt_id": prompt_id,
        "prompt_version": g("PROMPT_VERSION"),
        "model": g("OPENAI_MODEL", DEFAULT_MODEL),
        "instructions": g("SYSTEM_INSTRUCTIONS", DEFAULT_INSTRUCTIONS),
    }


def config_to_env(cfg: dict) -> dict:
    return {ENV_KEYS[k]: v for k, v in cfg.items() if v}


def build_request(user_text: str, previous_id, cfg: dict) -> dict:
    """Параметры вызова Responses API."""
    kwargs = {"input": user_text, "store": True}
    if cfg["prompt_id"]:
        prompt = {"id": cfg["prompt_id"]}
        if cfg["prompt_version"]:
            prompt["version"] = cfg["prompt_version"]
        kwargs["prompt"] = prompt
    else:
        kwargs["model"] = cfg["model"]
        kwargs["instructions"] = cfg["instructions"]
    if previous_id:
        kwargs["previous_response_id"] = previous_id
    return kwargs


def split_text(text: str, limit: int = 4000) -> list:
    """Деление длинного ответа под лимит Telegram (4096 символов)."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def md_to_telegram_html(text: str) -> str:
    """Markdown ответа модели -> HTML-разметка Telegram (b, i, code, pre)."""
    text = escape(text, quote=False)
    # блоки кода ```...```
    text = re.sub(r"```[^\n]*\n(.*?)```", r"<pre>\1</pre>", text, flags=re.S)
    # заголовки #, ##, ### -> жирная строка (вложенные ** внутри удаляются)
    text = re.sub(
        r"^#{1,6}[ \t]*(.+?)[ \t]*#*[ \t]*$",
        lambda m: "<b>" + m.group(1).replace("**", "") + "</b>",
        text,
        flags=re.M,
    )
    # маркеры списков -, *, + -> •
    text = re.sub(r"^[ \t]*[-*+][ \t]+", "• ", text, flags=re.M)
    # горизонтальные линии ---
    text = re.sub(r"^[ \t]*-{3,}[ \t]*$", "", text, flags=re.M)
    # жирный и курсив
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<![\*\w])\*(?!\s)(.+?)(?<!\s)\*(?![\*\w])", r"<i>\1</i>", text)
    # встроенный код
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    return text


# ============================================================
# ================   РЕЖИМ TELEGRAM-БОТА   ===================
# ============================================================

def run_bot() -> None:
    """Чистый aiogram-бот без Streamlit (работает в подпроцессе)."""
    from collections import defaultdict

    import openai
    from openai import AsyncOpenAI
    from aiogram import Bot, Dispatcher, F
    from aiogram.enums import ChatAction, ParseMode
    from aiogram.types import Message
    from aiogram.filters import CommandStart, Command
    from aiogram.client.default import DefaultBotProperties

    if platform.system() == "Windows":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception:
            pass

    cfg = load_config(os.environ.get)
    if not cfg["api_key"] or not cfg["telegram_token"]:
        logger.error("Не заданы OPENAI_API_KEY или TELEGRAM_TOKEN.")
        sys.exit(1)

    client = AsyncOpenAI(api_key=cfg["api_key"], timeout=90, max_retries=2)

    last_response = {}                              # chat_id -> id последнего ответа
    chat_locks = defaultdict(asyncio.Lock)          # один запрос за раз на чат

    async def cmd_start(message: Message):
        await message.answer(
            "Здравствуйте! CheckDoc на связи.\n"
            "Опишите симптомы или задайте вопрос."
        )

    async def cmd_new(message: Message):
        last_response.pop(message.chat.id, None)
        await message.answer("Контекст очищен. Можно начинать новый диалог.")


    async def keep_typing(bot: Bot, chat_id: int):
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:
                pass
            await asyncio.sleep(4)

    async def handle_text(message: Message):
        user_text = (message.text or "").strip()
        if not user_text:
            await message.answer("Нужен текст вопроса.")
            return

        chat_id = message.chat.id
        async with chat_locks[chat_id]:
            typing_task = asyncio.create_task(keep_typing(message.bot, chat_id))
            try:
                resp = await client.responses.create(
                    **build_request(user_text, last_response.get(chat_id), cfg)
                )
                last_response[chat_id] = resp.id
                reply = (resp.output_text or "").strip() or "Ответ не получен. Повторите запрос."
            except (openai.BadRequestError, openai.NotFoundError) as e:
                # Сброс контекста: старый response_id мог устареть или быть недоступен
                last_response.pop(chat_id, None)
                logger.error("Ошибка запроса (контекст сброшен): %r", e)
                reply = "Ошибка запроса. Контекст сброшен, повторите вопрос."
            except Exception as e:
                logger.error("Ошибка в Telegram-боте: %r", e)
                reply = "Временная ошибка. Повторите запрос через несколько секунд."
            finally:
                typing_task.cancel()

            for chunk in split_text(reply, 3500):
                try:
                    await message.answer(
                        md_to_telegram_html(chunk), parse_mode=ParseMode.HTML
                    )
                except Exception:
                    # Резерв: при ошибке разметки отправка простым текстом
                    await message.answer(chunk, parse_mode=None)

    def build_dp() -> Dispatcher:
        dp = Dispatcher()
        dp.message.register(cmd_start, CommandStart())
        dp.message.register(cmd_new, Command("new"))
        dp.message.register(handle_text, F.text)
        return dp

    async def start_polling():
        # parse_mode=None: ответ модели содержит символы < > &, HTML-разметка сломала бы отправку
        bot = Bot(
            token=cfg["telegram_token"],
            default=DefaultBotProperties(parse_mode=None),
        )
        try:
            try:
                await bot.delete_webhook(drop_pending_updates=True)
                logger.info("Webhook удален, переход на polling.")
            except Exception as e:
                logger.warning("Не удалось удалить webhook: %r", e)

            dp = build_dp()
            logger.info("Запуск Telegram-бота (polling)...")
            await dp.start_polling(bot, allowed_updates=["message"])
        finally:
            await bot.session.close()

    try:
        asyncio.run(start_polling())
    except KeyboardInterrupt:
        logger.info("Бот остановлен (KeyboardInterrupt).")


# ============================================================
# ============   УПРАВЛЕНИЕ ПОДПРОЦЕССОМ БОТА   ==============
# ============================================================

def _code_hash() -> str:
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            return hashlib.md5(f.read()).hexdigest()[:12]
    except Exception:
        return "unknown"


def _pid_is_bot(pid: int) -> bool:
    """Проверка: процесс жив и является запущенным main.py (только Linux/macOS)."""
    if platform.system() == "Windows" or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdline_path = f"/proc/{pid}/cmdline"
    if os.path.exists(cmdline_path):
        try:
            with open(cmdline_path, "rb") as f:
                cmdline = f.read().decode(errors="ignore")
            return os.path.basename(__file__) in cmdline
        except Exception:
            return False
    return True


def _stop_pid(pid: int) -> None:
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    for _ in range(50):
        try:
            done, _status = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                return
        except ChildProcessError:
            pass
        except OSError:
            return
        if not _pid_is_bot(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _read_pid_file() -> dict:
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def ensure_bot_subprocess(cfg: dict, registry: dict) -> None:
    """
    Гарантирует ровно один живой процесс бота с актуальным кодом.
    Предыдущий экземпляр (старый код или потерянный кэш) останавливается,
    чтобы исключить конфликт двух getUpdates.
    """
    if not cfg["telegram_token"]:
        registry["error"] = "TELEGRAM_TOKEN не задан"
        return

    with registry["lock"]:
        code = _code_hash()
        proc = registry.get("proc")

        if proc is not None and proc.poll() is None:
            if registry.get("hash") == code:
                return
            _stop_pid(proc.pid)

        # Защита от цикла перезапусков при аварийном завершении
        if time.time() - registry.get("last_start", 0) < 15:
            return

        # Экземпляр из прошлого запуска приложения (кэш потерян)
        previous = _read_pid_file()
        old_pid = int(previous.get("pid", 0) or 0)
        if old_pid and _pid_is_bot(old_pid):
            logger.info("Остановка предыдущего экземпляра бота, pid=%s", old_pid)
            _stop_pid(old_pid)

        env = os.environ.copy()
        env["RUN_MODE"] = "bot"
        env["PYTHONUNBUFFERED"] = "1"
        env.update(config_to_env(cfg))

        try:
            new_proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__)],
                env=env,
            )
            registry.update(
                proc=new_proc, hash=code, last_start=time.time(), error=None
            )
            with open(PID_FILE, "w", encoding="utf-8") as f:
                json.dump({"pid": new_proc.pid, "hash": code}, f)
            logger.info("Подпроцесс Telegram-бота запущен, pid=%s", new_proc.pid)
        except Exception as e:
            registry["error"] = repr(e)
            registry["last_start"] = time.time()
            logger.error("Ошибка запуска подпроцесса бота: %r", e)


# ============================================================
# ====================   РЕЖИМ WEB   =========================
# ============================================================

def run_web() -> None:
    import streamlit as st
    import openai
    from openai import OpenAI

    st.set_page_config(page_title="CheckDoc – Виртуальный доктор", page_icon="💊")

    def secret_or_env(name: str):
        try:
            value = st.secrets.get(name)
        except Exception:
            value = None
        return value or os.environ.get(name)

    cfg = load_config(secret_or_env)

    if not cfg["api_key"]:
        st.error("В секретах не задан OPENAI_API_KEY.")
        st.stop()

    @st.cache_resource
    def get_client(api_key: str) -> OpenAI:
        return OpenAI(api_key=api_key, timeout=90, max_retries=2)

    @st.cache_resource
    def get_registry() -> dict:
        return {"proc": None, "hash": None, "last_start": 0, "error": None,
                "lock": threading.Lock()}

    client = get_client(cfg["api_key"])
    registry = get_registry()

    # Автозапуск Telegram-бота
    ensure_bot_subprocess(cfg, registry)

    # Состояние диалога
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "response_id" not in st.session_state:
        st.session_state.response_id = None

    # Интерфейс
    st.title("💊 CheckDoc – Виртуальный доктор")
    st.link_button("Открыть бота в Telegram", TELEGRAM_LINK)
    st.caption("Ответы носят справочный характер и не заменяют консультацию врача.")

    with st.sidebar:
        st.subheader("Диалог")
        if st.button("Новый диалог", use_container_width=True):
            st.session_state.messages = []
            st.session_state.response_id = None
            st.rerun()

        st.subheader("Статус бота")
        proc = registry.get("proc")
        if proc is not None and proc.poll() is None:
            st.write("Запущен (подпроцесс)")
        else:
            st.write("Не запущен")
        if registry.get("error"):
            st.error(f"Ошибка: {registry['error']}")

    st.divider()
    st.subheader("Веб-чат")

    for m in st.session_state.messages:
        with st.chat_message(m["role"]):
            st.markdown(m["content"])

    user_text = st.chat_input("Опишите симптомы или задайте вопрос…")
    if not user_text:
        return

    st.session_state.messages.append({"role": "user", "content": user_text})
    with st.chat_message("user"):
        st.markdown(user_text)

    with st.chat_message("assistant"):
        with st.spinner("ИИ печатает…"):
            try:
                resp = client.responses.create(
                    **build_request(user_text, st.session_state.response_id, cfg)
                )
                st.session_state.response_id = resp.id
                answer = (resp.output_text or "").strip() or "Ответ не получен. Повторите запрос."
            except (openai.BadRequestError, openai.NotFoundError) as e:
                st.session_state.response_id = None
                logger.error("Ошибка запроса к OpenAI в веб-чате: %r", e)
                answer = "Ошибка запроса. Контекст сброшен, повторите вопрос."
            except Exception as e:
                logger.error("Ошибка в веб-чате: %r", e)
                answer = "Временная ошибка. Повторите запрос через несколько секунд."
        st.markdown(answer)
    st.session_state.messages.append({"role": "assistant", "content": answer})


# ============================================================
# ====================   ТОЧКА ВХОДА   =======================
# ============================================================

if RUN_MODE == "bot":
    if __name__ == "__main__":
        run_bot()
        sys.exit(0)
else:
    run_web()
