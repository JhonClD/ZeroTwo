"""
drive_handler.py - Descarga desde Google Drive, subida a Drive y screenshots de video
Comandos: /gdrive <url_o_id>  |  /gdrive_upload (luego enviar archivo)  |  /gdrive_folder <id>
"""

import logging
import time
import uuid
from html import escape
from pathlib import Path
from pyrogram import filters, enums
from pyrogram.types import Message
from downloaders.drive_downloader import (
    DriveDownloader,
    DriveUploader,
    RcloneUploader,
    format_preview_timestamp,
    take_video_screenshots,
)
from utils.download_queue import download_queue
from utils.transfer_status import TransferProgress, format_bytes, format_file_info, render_transfer_status

logger = logging.getLogger(__name__)

VIDEO_EXTS  = {'.mp4', '.mkv', '.avi', '.mov', '.webm', '.flv', '.m4v'}
AUDIO_EXTS  = {'.mp3', '.m4a', '.wav', '.ogg', '.flac', '.aac'}
IMAGE_EXTS  = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}


def register(app, user_states, download_dir, default_folder_id=None, sync_dir=None):
    """Registra los handlers de Google Drive y sincronización local.

    Si ``sync_dir`` está definido, /drive_sync guarda allí el siguiente archivo
    sin usar la API de Google Drive. /gdrive_upload sube con rclone cuando está
    disponible (remoto RCLONE_REMOTE, carpeta RCLONE_UPLOAD_DIR) y usa la API
    OAuth como fallback o cuando se pasa un ID de carpeta de Drive.
    """

    # ── Descarga desde Drive ──────────────────────────────────────────────────
    @app.on_message(filters.command(['gdrive', 'drive', 'dldrive']))
    async def gdrive_download(client, message: Message):
        """Descarga un archivo de Google Drive dado su URL o ID."""
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            await message.reply_text(
                "☁️ <b>Google Drive Downloader</b>\n\n"
                "Envía el enlace o ID de un archivo compartido públicamente (no requiere API):\n"
                "<code>/gdrive https://drive.google.com/file/d/XXXX/view</code>\n"
                "<code>/gdrive 1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms</code>\n\n"
                "⚠️ Para archivos privados, activa el acceso «Cualquier persona con el enlace».",
                parse_mode=enums.ParseMode.HTML
            )
            return

        url_or_id = args[1].strip()
        user_id   = message.from_user.id
        user_dir  = download_dir / f"user_{user_id}"
        user_dir.mkdir(exist_ok=True)

        task_id = uuid.uuid4().hex[:4].upper()
        user_mention = getattr(message.from_user, "mention", None) or escape(str(user_id))

        def drive_status_renderer(started_at, mode="Download", queue_position=1):
            def render(stage, filename, current, total, meter, speed=None):
                snapshot = meter.snapshot(current, total)
                percent = snapshot["percent"] or 0
                filled = min(13, int(13 * percent / 100))
                bar = "■" * filled + "□" * (13 - filled)
                speed_bytes = speed if speed is not None else snapshot["speed"]
                speed_mib = (speed_bytes or 0) / (1024 * 1024)
                elapsed = max(0, int(time.monotonic() - started_at))
                current_mib = max(0, int(current or 0)) / (1024 * 1024)
                total_mib = max(0, int(total or 0)) / (1024 * 1024)
                average_mib = current_mib / elapsed if elapsed else 0
                eta_seconds = max(0, total_mib - current_mib) / speed_mib if speed_mib and total_mib else 0
                return (
                    f"<b>{escape(Path(str(filename or 'Google Drive')).name)}</b>\n"
                    f"┃ [{bar}] {percent:05.2f}%\n"
                    f"<b>┠ Size:</b> {current_mib:.1f} / {total_mib:.1f} MiB\n"
                    f"<b>┠ Status:</b> {escape(str(stage))}...\n"
                    f"<b>┠ Queue:</b> posición {queue_position} de {max(queue_position, 1 + download_queue.pending)}\n"
                    f"<b>┠ Speed:</b> {speed_mib:.2f} MiB/s <b>| Avg:</b> {average_mib:.2f} MiB/s\n"
                    f"<b>┠ ETA:</b> {int(eta_seconds) // 60}m {int(eta_seconds) % 60:02d}s <b>| Elapsed:</b> {elapsed // 60}m {elapsed % 60}s\n"
                    f"<b>┠ User:</b> {user_mention}\n"
                    f"<b>┠ Task ID:</b> #{task_id}\n"
                    f"<b>┠ Mode:</b> #{mode} | #GoogleDrive\n"
                    f"<b>┠ ID:</b> <code>{user_id}</code>\n"
                    f"<b>┗ Cancelar:</b> /cancel {task_id}"
                )

            return render

        download_status_renderer = drive_status_renderer(time.monotonic())
        status_msg = await message.reply_text(
            f"<b>Google Drive</b>\n"
            "┃ [□□□□□□□□□□□□□] 00.00%\n"
            "<b>┠ Size:</b> 0.0 / 0.0 MiB\n"
            "<b>┠ Status:</b> En cola...\n"
            "<b>┠ Queue:</b> posición 1 de 1\n"
            "<b>┠ Speed:</b> 0.00 MiB/s <b>| Avg:</b> 0.00 MiB/s\n"
            "<b>┠ ETA:</b> — | <b>Elapsed:</b> 0m 0s\n"
            f"<b>┠ User:</b> {user_mention}\n"
            f"<b>┠ Task ID:</b> #{task_id}\n"
            "<b>┠ Mode:</b> #Download | #GoogleDrive\n"
            f"<b>┠ ID:</b> <code>{user_id}</code>\n"
            f"<b>┗ Cancelar:</b> /cancel {task_id}",
            reply_to_message_id=message.id,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )

        async def tg_progress(text):
            try:
                await status_msg.edit_text(text, parse_mode=enums.ParseMode.HTML)
            except Exception:
                pass

        async def queued_notice(position):
            await status_msg.edit_text(
                drive_status_renderer(time.monotonic(), "Download", position)(
                    "En cola", "Google Drive", 0, 0, TransferProgress()
                ),
                parse_mode=enums.ParseMode.HTML,
            )

        success, file_path, error = await download_queue.run(
            "Google Drive",
            lambda: DriveDownloader.download(
                url_or_id, user_dir, tg_progress, status_renderer=download_status_renderer
            ),
            on_queued=queued_notice,
        )

        if not success:
            await status_msg.edit_text(
                f"❌ <b>Error descargando de Drive</b>\n\n{error}",
                parse_mode=enums.ParseMode.HTML
            )
            return

        file_ext  = file_path.suffix.lower()
        filename  = file_path.name

        file_size_bytes = file_path.stat().st_size
        await status_msg.edit_text(
            download_status_renderer(
                "Descarga completada", filename, file_size_bytes, file_size_bytes, TransferProgress()
            ),
            parse_mode=enums.ParseMode.HTML,
        )

        # Screenshots si es video
        if file_ext in VIDEO_EXTS:
            try:
                await status_msg.delete()
            except Exception:
                pass
            await _send_screenshots(message, file_path, user_dir, "drive")
            status_msg = await message.reply_text(
                download_status_renderer(
                    "Preparando subida", filename, file_size_bytes, file_size_bytes, TransferProgress()
                ),
                reply_to_message_id=message.id,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )

        # Enviar archivo
        last_pct = [-10]
        upload_meter = TransferProgress()
        upload_status_renderer = drive_status_renderer(time.monotonic(), "Upload")
        async def upload_progress(current, total):
            if not total:
                return
            pct = int(current / total * 100)
            if pct - last_pct[0] >= 10:
                logger.info(f"📤 Telegram upload {pct}% ({current}/{total} bytes)")
                try:
                    await status_msg.edit_text(
                        upload_status_renderer("Subiendo a Telegram", filename, current, total, upload_meter),
                        parse_mode=enums.ParseMode.HTML,
                    )
                except Exception:
                    pass
                last_pct[0] = pct

        try:
            await _send_file(message, file_path, file_ext, filename, "Drive", upload_progress)
            await status_msg.delete()
        except Exception as e:
            logger.error(f"❌ Error enviando a Telegram: {e}")
            await status_msg.edit_text("❌ Error enviando el archivo a Telegram.")

        file_path.unlink(missing_ok=True)
        logger.info("🗑️ Archivo temporal eliminado")

    # ── Subida a Drive: rclone principal, API como fallback ───────────────────
    @app.on_message(filters.command(['gdrive_upload', 'drive_upload', 'updrive']))
    async def gdrive_upload_start(client, message: Message):
        """Activa el modo de subida a Drive. El siguiente archivo enviado se subirá.

        Sin argumento: rclone a RCLONE_UPLOAD_DIR si está disponible; si no,
        API a la carpeta por defecto. Con un nombre corto: subcarpeta dentro
        de RCLONE_UPLOAD_DIR (rclone). Con un ID largo de carpeta: API.
        """
        user_id = message.from_user.id
        args    = message.text.split(maxsplit=1)
        explicit = args[1].strip() if len(args) > 1 else None
        rclone_ready = await RcloneUploader.is_available()
        folder_id = explicit if explicit else (None if rclone_ready else default_folder_id)

        user_states[user_id] = {
            'action': 'gdrive_upload',
            'step':   'waiting_file',
            'folder_id': folder_id,
        }

        if explicit and len(explicit) >= 25 and ' ' not in explicit and '/' not in explicit:
            folder_info = f"\n📁 Carpeta destino (API): <code>{escape(explicit)}</code>"
        elif rclone_ready:
            destino = RcloneUploader.remote_path('', explicit).rstrip('/')
            folder_info = f"\n📁 Destino (rclone): <code>{escape(destino)}/</code>"
        elif folder_id:
            folder_info = f"\n📁 Carpeta destino (API): <code>{escape(folder_id)}</code>"
        else:
            folder_info = "\n📁 Carpeta destino: Mi unidad"
        await message.reply_text(
            f"☁️ <b>Modo Subida a Drive</b>{folder_info}\n\n"
            "Envíame un documento, foto, video o audio para subirlo a Google Drive.\n"
            "Uso: <code>/gdrive_upload</code> · <code>/gdrive_upload subcarpeta</code> · "
            "<code>/gdrive_upload ID_DE_CARPETA</code>",
            parse_mode=enums.ParseMode.HTML
        )

    # ── Copia local para sincronización Android, sin API ──────────────────────
    @app.on_message(filters.command(['drive_sync', 'sync_drive']))
    async def drive_sync_start(client, message: Message):
        """Activa el modo que guarda el siguiente archivo en la carpeta compartida."""
        if sync_dir is None:
            await message.reply_text("❌ La carpeta de sincronización no está configurada.")
            return
        user_id = message.from_user.id
        user_states[user_id] = {
            'action': 'drive_sync',
            'step': 'waiting_file',
        }
        await message.reply_text(
            f"📁 <b>Modo sincronización local</b>\n\n"
            f"Envía el archivo y se guardará en:\n<code>{escape(str(sync_dir))}</code>\n\n"
            "Una aplicación de sincronización podrá copiarlo a Google Drive.",
            parse_mode=enums.ParseMode.HTML,
        )

    @app.on_message(filters.document | filters.photo | filters.video | filters.audio)
    async def gdrive_upload_file(client, message: Message):
        """Recibe el archivo y lo sube a Drive si el estado es gdrive_upload."""
        user_id = message.from_user.id

        if user_id not in user_states:
            return
        state = user_states[user_id]
        action = state.get('action')
        if action not in ('gdrive_upload', 'drive_sync') or state.get('step') != 'waiting_file':
            return

        folder_id = state.get('folder_id')
        user_dir  = download_dir / f"user_{user_id}"
        user_dir.mkdir(exist_ok=True)

        media = message.document or message.photo or message.video or message.audio
        if not media:
            return

        original_name = getattr(media, 'file_name', None)
        if original_name:
            filename = Path(original_name).name
        else:
            suffix = '.jpg' if message.photo else ''
            filename = f"file_{media.file_unique_id}{suffix}"
        filename = filename or f"file_{media.file_unique_id}"
        mime_type = getattr(media, 'mime_type', None) or ('image/jpeg' if message.photo else 'application/octet-stream')

        download_meter = TransferProgress()
        status_msg = await message.reply_text(
            render_transfer_status("Descargando", "Telegram", filename, 0, getattr(media, 'file_size', 0) or 0, download_meter),
            parse_mode=enums.ParseMode.HTML,
        )
        last_download_pct = [0]

        async def telegram_download_progress(current, total):
            if total:
                pct = min(100, int(current * 100 / total))
                if pct - last_download_pct[0] < 10 and pct != 100:
                    return
                last_download_pct[0] = pct
            await status_msg.edit_text(
                render_transfer_status(
                    "Descargando", "Telegram", filename, current, total, download_meter,
                ),
                parse_mode=enums.ParseMode.HTML,
            )

        try:
            file_path = Path(await message.download(
                file_name=str(user_dir / filename),
                progress=telegram_download_progress,
            ))

            file_size = file_path.stat().st_size / (1024 * 1024)
            logger.info(f"✅ Archivo descargado: {file_path.name} ({file_size:.1f} MB)")

            if action == 'drive_sync':
                sync_dir.mkdir(parents=True, exist_ok=True)
                target_path = sync_dir / file_path.name
                file_path.replace(target_path)
                await status_msg.edit_text(
                    f"✅ <b>Archivo guardado en Termux</b>\n"
                    f"📄 {escape(target_path.name)}\n"
                    f"📦 {format_bytes(target_path.stat().st_size)}\n\n"
                    "La aplicación de sincronización puede subirlo a Google Drive.",
                    parse_mode=enums.ParseMode.HTML,
                )
                del user_states[user_id]
                return

            await status_msg.edit_text(
                render_transfer_status(
                    "Subiendo", "Google Drive", file_path.name, 0,
                    file_path.stat().st_size, TransferProgress(),
                ),
                parse_mode=enums.ParseMode.HTML,
            )

            async def tg_progress(text):
                try:
                    await status_msg.edit_text(text, parse_mode=enums.ParseMode.HTML)
                except Exception:
                    pass

            success, info, error = await DriveUploader.upload(
                file_path,
                folder_id,
                mime_type=mime_type,
                progress_callback=tg_progress,
            )

            if success:
                link = info.get('webViewLink') or (
                    f"https://drive.google.com/file/d/{info['id']}/view"
                    if info.get('id') else None
                )
                destino = (
                    f"🔗 {escape(link, quote=True)}" if link
                    else f"📁 Ruta en Drive: <code>{escape(info.get('remote_path', 'Mi unidad'))}</code>"
                )
                await status_msg.edit_text(
                    f"✅ <b>Subido a Google Drive</b>\n"
                    f"📄 <code>{escape(info.get('name', file_path.name))}</code>\n"
                    f"📦 {format_bytes(file_path.stat().st_size)}\n"
                    f"{destino}",
                    parse_mode=enums.ParseMode.HTML
                )
                logger.info(f"✅ Subida completa: {link or info.get('remote_path')}")
            else:
                await status_msg.edit_text(
                    f"❌ <b>Error subiendo a Drive</b>\n{escape(str(error))}",
                    parse_mode=enums.ParseMode.HTML
                )

            file_path.unlink(missing_ok=True)
            del user_states[user_id]

        except Exception as e:
            logger.error(f"❌ Error en subida Drive: {e}", exc_info=True)
            user_states.pop(user_id, None)
            await status_msg.edit_text(f"❌ Error: {escape(str(e)[:200])}", parse_mode=enums.ParseMode.HTML)


# ── Helpers internos ──────────────────────────────────────────────────────────

async def _send_screenshots(message: Message, video_path: Path, work_dir: Path, prefix: str):
    """Captura y envía 10 screenshots aleatorios del video como álbum."""
    logger.info("📸 Capturando screenshots del video…")
    shots = await take_video_screenshots(video_path, work_dir, prefix=prefix)

    if not shots:
        logger.warning("⚠️ No se generaron screenshots")
        return

    from pyrogram.types import InputMediaPhoto
    media_group = [
        InputMediaPhoto(
            str(path),
            caption=(
                f"🎬 Preview {index}/{len(shots)}\n"
                f"⏱ Posición: {format_preview_timestamp(seconds)}"
            ),
        )
        for index, (path, seconds) in enumerate(shots, start=1)
    ]

    try:
        await message.reply_media_group(media=media_group)
        logger.info(f"✅ {len(shots)} screenshots enviados")
    except Exception as e:
        logger.warning(f"⚠️ Error enviando screenshots: {e}")
    finally:
        for path, _seconds in shots:
            path.unlink(missing_ok=True)


async def _send_file(message: Message, file_path: Path, file_ext: str, filename: str, service: str, progress):
    """Envía el archivo al chat según su tipo."""
    caption = f"✅ Descargado de {service}\n📄 {filename}"
    if file_ext in VIDEO_EXTS:
        await message.reply_video(video=str(file_path), caption=caption, supports_streaming=True, progress=progress)
    elif file_ext in AUDIO_EXTS:
        await message.reply_audio(audio=str(file_path), caption=caption, progress=progress)
    elif file_ext in IMAGE_EXTS:
        await message.reply_photo(photo=str(file_path), caption=caption, progress=progress)
    else:
        await message.reply_document(document=str(file_path), caption=caption, progress=progress)
