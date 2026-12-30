"""Publicar en un canal de Telegram con botones inline de enlace.

Uso (solo propietario, ver TIOANIME_OWNER_IDS):

    /postbtn @TXsimulcastJAP
    ¡ENTRA AL CANAL DE EMISIÓN!
    ¡No te pierdas nada!
    --
    📺 ANIME EMISIONES | https://t.me/TXsimulcastJAP
    📅 Calendario | https://ejemplo.com

- La primera línea puede omitir el canal: se usa @TXsimulcastJAP.
- Todo lo que va antes de ``--`` es el texto (o el caption si respondes
  a una foto/video/documento, que se republica con ese caption).
- Cada línea después de ``--`` es un botón: ``Texto | URL``.
  Para poner dos botones en la misma fila sepáralos con ``;;``.
- El bot debe ser administrador del canal con permiso de publicar.
"""

import os
import re

from pyrogram import filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

DEFAULT_CHANNEL = os.getenv("POSTBTN_CHANNEL", "@TXsimulcastJAP").strip() or "@TXsimulcastJAP"

_owner_env = os.environ.get("TIOANIME_OWNER_IDS", "")
OWNER_IDS = {int(x) for x in _owner_env.split(",") if x.strip().isdigit()}

_URL_RE = re.compile(r"^https?://\S+$|^tg://\S+$", re.IGNORECASE)
_CHANNEL_RE = re.compile(r"^(@[A-Za-z0-9_]{4,}|-100\d+)$")


def _is_owner(message: Message) -> bool:
    if not OWNER_IDS:
        return True
    return bool(message.from_user and message.from_user.id in OWNER_IDS)


def parse_post(raw: str):
    """Devuelve (canal, texto, filas_de_botones) o lanza ValueError."""
    lines = [line.rstrip() for line in (raw or "").strip().splitlines()]
    if not lines:
        raise ValueError("vacío")

    # Primera línea: "/postbtn" solo o "/postbtn @canal"
    first = lines[0].strip()
    parts = first.split()
    channel = DEFAULT_CHANNEL
    if first.startswith("/"):
        if len(parts) >= 2 and _CHANNEL_RE.match(parts[1].strip()):
            channel = parts[1].strip()
            lines = lines[1:]
        elif len(parts) >= 2:
            # No era un canal: era el inicio del texto en la misma línea.
            lines[0] = " ".join(parts[1:])
        else:
            lines = lines[1:]

    if "--" not in [line.strip() for line in lines]:
        raise ValueError("falta --")
    sep = [line.strip() for line in lines].index("--")
    text = "\n".join(lines[:sep]).strip()
    button_lines = [line.strip() for line in lines[sep + 1:] if line.strip()]
    if not button_lines:
        raise ValueError("sin botones")

    rows = []
    for line in button_lines:
        row = []
        for chunk in line.split(";;"):
            if "|" not in chunk:
                raise ValueError(f"botón sin | : {chunk.strip()}")
            label, url = [piece.strip() for piece in chunk.rsplit("|", 1)]
            if not label or not _URL_RE.match(url):
                raise ValueError(f"botón inválido: {chunk.strip()}")
            row.append(InlineKeyboardButton(label[:64], url=url))
        rows.append(row)
    return channel, text, rows


USAGE = (
    "📌 <b>Publicar con botones</b>\n\n"
    "<code>/postbtn @TXsimulcastJAP\n"
    "¡ENTRA AL CANAL DE EMISIÓN!\n"
    "¡No te pierdas nada!\n"
    "--\n"
    "📺 ANIME EMISIONES | https://t.me/TXsimulcastJAP</code>\n\n"
    "• Sin canal en la primera línea usa @TXsimulcastJAP.\n"
    "• Responde a una foto/video con el comando y se publica con ese caption.\n"
    "• Dos botones en una fila: sepáralos con <code>;;</code>.\n"
    "• ZeroTwo debe ser administrador del canal."
)


def register(app):
    # Debe registrarse ANTES que url_handler (ver main.py): el mensaje lleva
    # URLs de botón y url_handler lo capturaría como «URL ignorada».
    @app.on_message(filters.command(["postbtn", "publicar", "btnpost"]))
    async def postbtn_command(client, message: Message):
        if not _is_owner(message):
            await message.reply_text("⛔ Solo el propietario puede publicar en el canal.")
            return
        raw = message.text or message.caption or ""
        try:
            channel, text, rows = parse_post(raw)
        except ValueError:
            await message.reply_text(USAGE)
            return

        markup = InlineKeyboardMarkup(rows)
        reply = message.reply_to_message
        try:
            if reply and (reply.photo or reply.video or reply.animation or reply.document):
                sent = await client.copy_message(
                    chat_id=channel,
                    from_chat_id=reply.chat.id,
                    message_id=reply.id,
                    caption=text or None,
                    reply_markup=markup,
                )
            elif text:
                sent = await client.send_message(
                    chat_id=channel, text=text, reply_markup=markup,
                    disable_web_page_preview=True,
                )
            else:
                await message.reply_text(USAGE)
                return
        except Exception as error:  # canal sin admin, username malo, etc.
            await message.reply_text(
                f"❌ No pude publicar en {channel}.\n"
                f"Revisa que ZeroTwo sea administrador con permiso de publicar.\n"
                f"<code>{type(error).__name__}: {error}</code>"
            )
            return

        link = ""
        username = str(channel).lstrip("@")
        if username and not username.startswith("-"):
            link = f"\nhttps://t.me/{username}/{sent.id}"
        await message.reply_text(f"✅ Publicado en {channel} con {sum(len(r) for r in rows)} botón(es).{link}")
