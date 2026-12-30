"""
ZeroTwo - Bot de Telegram para descargas y anime
Autor: @MINORURAKUEN
GitHub: https://github.com/JhonClD/ZeroTwo
"""

import os
import asyncio
import logging
import shutil
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows no ofrece flock; Pterodactyl/Termux son Linux.
    fcntl = None

# Parche de compatibilidad: Python 3.12+ (incluido Termux) ya no crea
# automáticamente un event loop en el hilo principal. Pyrogram lo necesita
# antes de importarse, así que lo creamos aquí manualmente.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client


# ─────────────────────────────────────────────────────────────────────────────
# Logging: consola limpia + archivo detallado
# ─────────────────────────────────────────────────────────────────────────────
class ConsoleFormatter(logging.Formatter):
    """Formato breve y legible para Termux, sin perder el detalle en bot.log."""

    LEVELS = {
        logging.DEBUG: ("DBG", "\033[90m"),
        logging.INFO: ("INFO", "\033[36m"),
        logging.WARNING: ("WARN", "\033[33m"),
        logging.ERROR: ("ERROR", "\033[31m"),
        logging.CRITICAL: ("FATAL", "\033[1;31m"),
    }

    def format(self, record):
        label, color = self.LEVELS.get(record.levelno, (record.levelname, ""))
        reset = "\033[0m"
        message = record.getMessage()
        timestamp = self.formatTime(record, "%H:%M:%S")
        return f"{color}{timestamp}  {label:<5}{reset} {message}"


console_handler = logging.StreamHandler()
console_handler.setFormatter(ConsoleFormatter("%(asctime)s"))

file_handler = logging.FileHandler("bot.log", encoding="utf-8")
file_handler.setFormatter(logging.Formatter(
    "%(asctime)s | %(name)s | %(levelname)s | %(message)s"
))

logging.basicConfig(
    level=logging.INFO,
    handlers=[console_handler, file_handler],
    force=True,
)

# Pyrogram puede emitir muchos mensajes internos; los errores siguen visibles,
# pero la consola queda centrada en los eventos útiles del bot.
for noisy_logger in ("pyrogram", "asyncio", "httpx", "httpcore"):
    logging.getLogger(noisy_logger).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def print_section(title):
    """Dibuja una sección consistente y compacta en la consola."""
    line = "─" * 58
    logger.info(line)
    logger.info("  %s", title)
    logger.info(line)


def print_status(label, value, ok=True):
    """Muestra una fila de estado alineada."""
    icon = "✓" if ok else "✗"
    logger.info("  %s %-16s %s", icon, label, value)


# Configuración del bot: credenciales de Telegram fuera del repositorio.
# Se leen de variables de entorno o de archivos privados en el HOME,
# igual que el token del bot. Nunca escribas valores reales aquí.
def _leer_credencial(nombre_env, nombre_archivo):
    valor = os.getenv(nombre_env, "").strip()
    if valor:
        return valor
    archivo = Path.home() / nombre_archivo
    if archivo.exists():
        return archivo.read_text(encoding="utf-8").strip()
    return ""


_api_id_raw = _leer_credencial("TELEGRAM_API_ID", ".telegram_api_id")
API_HASH = _leer_credencial("TELEGRAM_API_HASH", ".telegram_api_hash")
if not _api_id_raw.isdigit() or not API_HASH:
    logger.error("Faltan TELEGRAM_API_ID / TELEGRAM_API_HASH")
    logger.error("Defínelas como variables de entorno o crea los archivos")
    logger.error("~/.telegram_api_id y ~/.telegram_api_hash (chmod 600)")
    raise SystemExit(1)
API_ID = int(_api_id_raw)

# Leer token del bot
token_file = Path.home() / ".telegram_bot_token"
if not token_file.exists():
    logger.error("No se encontró el archivo ~/.telegram_bot_token")
    logger.error("Créalo con: echo 'TU_BOT_TOKEN' > ~/.telegram_bot_token")
    raise SystemExit(1)

BOT_TOKEN = token_file.read_text().strip()

# Directorios de trabajo
WORK_DIR = Path.home() / "telegram_bot_files"
DOWNLOAD_DIR = Path.home() / "telegram_downloads"
# Carpeta compartida de Termux para el modo sin API. Una app de sincronización
# puede copiar su contenido a Google Drive.
DEFAULT_SYNC_DIR = Path.home() / "storage" / "shared" / "Download" / "ZeroTwo"
SYNC_DIR = Path(os.getenv("ZERO_TWO_SYNC_DIR", str(DEFAULT_SYNC_DIR))).expanduser()
# Carpeta predeterminada de Google Drive para el modo API opcional.
GOOGLE_DRIVE_FOLDER_ID = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "").strip() or None
WORK_DIR.mkdir(exist_ok=True)
DOWNLOAD_DIR.mkdir(exist_ok=True)
_instance_lock_file = None
if fcntl is not None:
    _instance_lock_file = (WORK_DIR / ".zerotwo.lock").open("a+", encoding="utf-8")
    try:
        fcntl.flock(_instance_lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error("Ya hay otra instancia de ZeroTwo activa en este almacenamiento; se detiene esta copia para evitar respuestas duplicadas.")
        raise SystemExit(1)
    _instance_lock_file.seek(0)
    _instance_lock_file.truncate()
    _instance_lock_file.write(f"pid={os.getpid()}\n")
    _instance_lock_file.flush()
else:
    logger.warning("No se pudo activar el bloqueo de instancia única en este sistema.")
try:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    logger.warning("No se pudo crear %s; ejecuta termux-setup-storage o define ZERO_TWO_SYNC_DIR", SYNC_DIR)

# Crear cliente de Pyrogram
app = Client(
    "video_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)

# Estado de usuarios (DEFINIR ANTES DE IMPORTAR HANDLERS)
user_states = {}

# Importar handlers
from handlers import (
    start_handler,
    help_handler,
    download_handler,
    anime_handler,
    youtube_handler,
    anime_download_handler,
    anidl_download_handler,
    hentai_handler,
    web_tools_handler,
    facebook_handler,
    twitter_handler,
    tiktok_handler,
    url_handler,
    drive_handler,
    enhance_handler,
    tioanime_notify_handler,
    animeav1_notify_handler,
    animedbs_notify_handler,
    monoschinos_notify_handler,
    jkanime_notify_handler,
    torrent_handler,
    crunchyroll_notify_handler,
    video_cover_handler,
    unrar_handler,
    video_processing_handler,
    channel_post_handler,
)

# Registrar handlers
start_handler.register(app)
help_handler.register(app)
download_handler.register(app)
anime_handler.register(app, user_states, WORK_DIR)
youtube_handler.register(app, DOWNLOAD_DIR)
anime_download_handler.register(app, DOWNLOAD_DIR)
anidl_download_handler.register(app, DOWNLOAD_DIR)
hentai_handler.register(app, DOWNLOAD_DIR)
web_tools_handler.register(app, DOWNLOAD_DIR)
facebook_handler.register(app, DOWNLOAD_DIR)
twitter_handler.register(app, DOWNLOAD_DIR)
tiktok_handler.register(app, DOWNLOAD_DIR)
channel_post_handler.register(app)  # antes que url_handler: /postbtn lleva URLs
url_handler.register(app, DOWNLOAD_DIR)
drive_handler.register(
    app,
    user_states,
    DOWNLOAD_DIR,
    default_folder_id=GOOGLE_DRIVE_FOLDER_ID,
    sync_dir=SYNC_DIR,
)
enhance_handler.register(app, user_states, WORK_DIR)
tioanime_notify_handler.register(app, WORK_DIR, BOT_TOKEN)
animeav1_notify_handler.register(app, WORK_DIR)
animedbs_notify_handler.register(app, WORK_DIR)
monoschinos_notify_handler.register(app, WORK_DIR)
jkanime_notify_handler.register(app, WORK_DIR)
torrent_handler.register(app, DOWNLOAD_DIR)
crunchyroll_notify_handler.register(app, WORK_DIR)
video_cover_handler.register(app, WORK_DIR, BOT_TOKEN)
unrar_handler.register(app, DOWNLOAD_DIR)
video_processing_handler.register(app, user_states, DOWNLOAD_DIR)


if __name__ == "__main__":
    print_section("ZERO TWO  ·  TELEGRAM VIDEO BOT")
    print_status("Versión", "Pyrogram · sin límite de tamaño")
    print_status("Trabajo", str(WORK_DIR))
    print_status("Descargas", str(DOWNLOAD_DIR))
    print_status("Registro", "bot.log")

    print_section("COMPROBACIÓN DEL SISTEMA")
    tools = {
        "FFmpeg": "ffmpeg",
        "FFprobe": "ffprobe",
        "Megatools": "megadl",
        "Wget": "wget",
    }
    for name, command in tools.items():
        available = shutil.which(command) is not None
        if name == "Megatools" and not available:
            print_status(name, "fallback portable al primer uso de MEGA", ok=True)
            continue
        version = "disponible" if available else "no disponible"
        print_status(name, version, ok=available)

    rar_extractor = next((name for name in ("unrar", "unar", "7zz", "7z") if shutil.which(name)), None)
    print_status("Extractor RAR", rar_extractor or "instala unrar, unar o 7z", ok=rar_extractor is not None)

    print_section("ESTADO")
    logger.info("  ✓ Bot iniciado correctamente")
    logger.info("  · Carpeta sincronización: %s", SYNC_DIR)
    logger.info("  · Carpeta Drive API: %s", GOOGLE_DRIVE_FOLDER_ID or "no configurada")
    logger.info("  · Pulsa Ctrl+C para detenerlo")
    logger.info("─" * 58)

    async def main():
        await app.start()
        logger.info("Conexión establecida · bot operativo")

        from pyrogram import idle
        await idle()
        await app.stop()

    try:
        app.loop.run_until_complete(main())
    except KeyboardInterrupt:
        logger.info("Bot detenido por el usuario")
    except Exception as error:
        logger.error("Error fatal: %s", error, exc_info=True)
        raise
