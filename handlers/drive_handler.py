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
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import Message
from downloaders.drive_downloader import (
    DriveDownloader,
    DriveUploader,
    RcloneUploader,
    format_preview_timestamp,
    take_video_screenshots,
)
from utils.download_queue import download_queue
from utils.drive_batch import (
    DOWNLOADING, UPLOADING, DriveBatch, batch_idle_seconds,
)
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

    # ── Lotes de subida a Drive / sincronización local ───────────────────────
    # Un lote por usuario: /gdrive_upload [subcarpeta] abre, los archivos se
    # encolan (álbumes incluidos), /done|/listo|/fin cierra, el cierre
    # automático llega tras DRIVE_BATCH_IDLE_SECONDS sin archivos nuevos y
    # /cancel_lote descarta lo pendiente. drive_sync comparte la misma cola.
    batches: dict[int, DriveBatch] = {}

    def _batch_help(idle: float) -> str:
        cierre = (f"\n⏱️ Se cierra solo tras {int(idle)} s sin archivos nuevos."
                  if idle > 0 else "")
        return (
            "\n\n📦 <b>Lote:</b> envía uno o varios archivos seguidos (también álbumes); "
            "se suben en orden, uno a uno.\n"
            "✔️ Cerrar lote: /done · /listo · /fin\n"
            "🚫 Cancelar pendientes: /cancel_lote"
            f"{cierre}"
        )

    async def _open_batch(message: Message, action: str, folder_id=None,
                          destino_info: str = ""):
        user_id = message.from_user.id
        old = batches.get(user_id)
        if old is not None and not old.done:
            await message.reply_text(
                "📦 Ya tienes un lote abierto. Envía más archivos, ciérralo con "
                "/done o cancélalo con /cancel_lote.",
                parse_mode=enums.ParseMode.HTML,
            )
            return None
        idle = batch_idle_seconds()
        status_msg = await message.reply_text(
            f"☁️ <b>{'Sincronización local' if action == 'drive_sync' else 'Subida a Drive'}</b>"
            f"{destino_info}{_batch_help(idle)}",
            parse_mode=enums.ParseMode.HTML,
        )
        edit_state = {"last": 0.0, "text": None}

        async def on_update(batch: DriveBatch, force: bool):
            text = batch.render()
            now = time.monotonic()
            if not force and now - edit_state["last"] < 3:
                return
            if text == edit_state["text"]:
                return
            try:
                await status_msg.edit_text(text, parse_mode=enums.ParseMode.HTML,
                                           disable_web_page_preview=True)
                edit_state.update(last=now, text=text)
            except MessageNotModified:
                edit_state.update(last=now, text=text)
            except FloodWait as e:
                edit_state["last"] = now + min(int(getattr(e, "value", 5) or 5), 60)
                logger.warning("FloodWait editando estado del lote: %ss", e.value)
            except Exception:
                logger.debug("No se pudo editar el estado del lote", exc_info=True)
            if batch.done:
                batches.pop(user_id, None)
                if user_states.get(user_id, {}).get("action") == action:
                    user_states.pop(user_id, None)

        async def process_item(batch: DriveBatch, item):
            msg = item.payload
            user_dir = download_dir / f"user_{user_id}"
            user_dir.mkdir(parents=True, exist_ok=True)
            await batch.progress(item, DOWNLOADING, 0, current=0)
            last_pct = [-10.0]
            dl_meter = TransferProgress()

            async def dl_progress(current, total):
                if not total:
                    return
                pct = min(100.0, current * 100 / total)
                if pct - last_pct[0] >= 5 or pct == 100:
                    last_pct[0] = pct
                    snapshot = dl_meter.snapshot(current, total)
                    await batch.progress(
                        item, DOWNLOADING, pct, current=current,
                        speed=snapshot["speed"], eta=snapshot["eta"])

            file_path = Path(await msg.download(
                file_name=str(user_dir / item.name), progress=dl_progress,
            ))
            try:
                item.size = file_path.stat().st_size
                if action == "drive_sync":
                    await batch.progress(item, UPLOADING, 0, current=0)
                    sync_dir.mkdir(parents=True, exist_ok=True)
                    target = sync_dir / item.name
                    # No pisar un archivo previo con el mismo nombre
                    if target.exists():
                        from utils.drive_batch import dedupe_name
                        existing = {p.name for p in sync_dir.iterdir()}
                        target = sync_dir / dedupe_name(item.name, existing)
                        item.name = target.name
                    file_path.replace(target)
                    item.link = str(target)
                    return
                await batch.progress(item, UPLOADING, 0, current=0)

                async def tg_progress(text):
                    # DriveUploader reporta el bloque estilo CID; extraemos
                    # porcentaje, bytes procesados y velocidad para el lote.
                    import re as _re
                    from utils.transfer_status import parse_bytes as _pb
                    pct_m = _re.search(r"\]\s*([\d.]+)%", text or "")
                    if not pct_m:
                        return
                    cur_m = _re.search(r"Processed:\s*([\d.]+\s*[KMGT]?B)", text)
                    spd_m = _re.search(r"Speed:\s*([\d.]+\s*[KMGT]?B)/s", text)
                    await batch.progress(
                        item, UPLOADING, float(pct_m.group(1)),
                        current=_pb(cur_m.group(1)) if cur_m else None,
                        speed=_pb(spd_m.group(1)) if spd_m else None)

                success, info, error = await DriveUploader.upload(
                    file_path, folder_id, mime_type=item.mime_type,
                    progress_callback=tg_progress,
                )
                if not success:
                    raise RuntimeError(str(error)[:160])
                info = info or {}
                item.link = info.get("webViewLink") or (
                    f"https://drive.google.com/file/d/{info['id']}/view"
                    if info.get("id") else info.get("remote_path")
                )
            finally:
                file_path.unlink(missing_ok=True)

        batch = DriveBatch(
            process_item=process_item, on_update=on_update, idle_seconds=idle,
            title="Sincronización local" if action == "drive_sync" else "Subida a Drive",
            upload_label="Guardando en local" if action == "drive_sync" else "Subiendo a Drive",
        )
        batches[user_id] = batch
        user_states[user_id] = {"action": action, "step": "batch",
                                "folder_id": folder_id}
        return batch

    @app.on_message(filters.command(['gdrive_upload', 'drive_upload', 'updrive']))
    async def gdrive_upload_start(client, message: Message):
        """Abre un lote de subida a Drive (rclone principal, API fallback).

        Sin argumento: rclone a RCLONE_UPLOAD_DIR si está disponible; si no,
        API a la carpeta por defecto. Con un nombre corto: subcarpeta dentro
        de RCLONE_UPLOAD_DIR (rclone). Con un ID largo de carpeta: API.
        """
        args = message.text.split(maxsplit=1)
        explicit = args[1].strip() if len(args) > 1 else None
        rclone_ready = await RcloneUploader.is_available()
        folder_id = explicit if explicit else (None if rclone_ready else default_folder_id)
        if explicit and len(explicit) >= 25 and ' ' not in explicit and '/' not in explicit:
            folder_info = f"\n📁 Carpeta destino (API): <code>{escape(explicit)}</code>"
        elif rclone_ready:
            destino = RcloneUploader.remote_path('', explicit).rstrip('/')
            folder_info = f"\n📁 Destino (rclone): <code>{escape(destino)}/</code>"
        elif folder_id:
            folder_info = f"\n📁 Carpeta destino (API): <code>{escape(folder_id)}</code>"
        else:
            folder_info = "\n📁 Carpeta destino: Mi unidad"
        await _open_batch(message, 'gdrive_upload', folder_id, folder_info)

    @app.on_message(filters.command(['drive_sync', 'sync_drive']))
    async def drive_sync_start(client, message: Message):
        """Abre un lote que guarda los archivos en la carpeta compartida."""
        if sync_dir is None:
            await message.reply_text("❌ La carpeta de sincronización no está configurada.")
            return
        await _open_batch(
            message, 'drive_sync', None,
            f"\n📁 Carpeta local: <code>{escape(str(sync_dir))}</code>",
        )

    @app.on_message(filters.command(['done', 'listo', 'fin']))
    async def batch_close(client, message: Message):
        batch = batches.get(message.from_user.id)
        if batch is None or batch.done:
            return
        batch.close()
        if not batch.items:
            await message.reply_text("📦 Lote cerrado sin archivos.")
            batches.pop(message.from_user.id, None)
            user_states.pop(message.from_user.id, None)
        else:
            await batch._notify(force=True)

    @app.on_message(filters.command(['cancel_lote', 'cancelar_lote']))
    async def batch_cancel(client, message: Message):
        batch = batches.get(message.from_user.id)
        if batch is None or batch.done:
            await message.reply_text("📦 No tienes un lote abierto.")
            return
        n = batch.cancel()
        await message.reply_text(
            f"🚫 Lote cancelado: {n} archivo(s) pendiente(s) descartado(s). "
            "El que estuviera en curso termina igual."
        )
        await batch._notify(force=True)

    @app.on_message(filters.document | filters.photo | filters.video | filters.audio)
    async def gdrive_upload_file(client, message: Message):
        """Encola el archivo en el lote abierto del usuario (álbumes incluidos)."""
        user_id = message.from_user.id
        batch = batches.get(user_id)
        if batch is None or batch.done:
            return
        media = message.document or message.photo or message.video or message.audio
        if not media:
            return
        original_name = getattr(media, 'file_name', None)
        if original_name:
            filename = Path(original_name).name
        else:
            suffix = '.jpg' if message.photo else ''
            filename = f"file_{media.file_unique_id}{suffix}"
        mime_type = getattr(media, 'mime_type', None) or (
            'image/jpeg' if message.photo else 'application/octet-stream')
        item = batch.add(filename, getattr(media, 'file_size', 0) or 0,
                         payload=message, mime_type=mime_type)
        if item is None:
            await message.reply_text(
                "📦 El lote ya se cerró. Abre otro con /gdrive_upload.")
            return
        await batch._notify(force=False)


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
