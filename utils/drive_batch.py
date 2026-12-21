"""Cola de lote para subidas a Drive / sincronización local.

Lógica pura y testeable: el handler inyecta `process_item` (descargar de
Telegram + subir) y `on_update` (editar el mensaje de estado). Este módulo
solo orquesta: encolar, deduplicar nombres, procesar en secuencia, cerrar
por comando o por inactividad y cancelar lo pendiente.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Awaitable, Callable

from utils.transfer_status import (
    format_bytes, format_compact_bytes, format_compact_duration,
    render_drive_status,
)

logger = logging.getLogger(__name__)

# Estados de un ítem del lote
QUEUED = "queued"
DOWNLOADING = "downloading"
UPLOADING = "uploading"
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"

_ICONS = {
    QUEUED: "⏳",
    DOWNLOADING: "⬇️",
    UPLOADING: "⬆️",
    DONE: "✅",
    ERROR: "❌",
    CANCELLED: "🚫",
}

_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def sanitize_filename(name: str, fallback: str = "archivo") -> str:
    """Nombre seguro para Drive/disco: sin rutas ni caracteres de control."""
    clean = _UNSAFE.sub("_", Path(str(name or "")).name).strip(" .")
    return clean or fallback


def dedupe_name(name: str, taken: set[str]) -> str:
    """Devuelve `name` o `nombre (1).ext`, `(2)`... si ya está en el lote."""
    if name not in taken:
        return name
    path = Path(name)
    stem, suffix = path.stem, path.suffix
    n = 1
    while f"{stem} ({n}){suffix}" in taken:
        n += 1
    return f"{stem} ({n}){suffix}"


def batch_idle_seconds() -> float:
    """Segundos de inactividad para cerrar el lote (env, default 60; 0 = nunca)."""
    try:
        return max(0.0, float(os.getenv("DRIVE_BATCH_IDLE_SECONDS", "60")))
    except ValueError:
        return 60.0


@dataclass
class BatchItem:
    name: str                 # nombre final (ya deduplicado)
    size: int = 0             # bytes conocidos (media.file_size)
    payload: object = None    # mensaje de Telegram u objeto del handler
    mime_type: str = "application/octet-stream"
    status: str = QUEUED
    percent: float = 0.0
    current: int = 0                    # bytes procesados del archivo en curso
    speed: float | None = None          # bytes/s recientes
    eta: float | None = None            # segundos estimados
    started_at: float | None = None     # inicio del archivo en curso
    link: str | None = None   # enlace o ruta remota al terminar
    error: str | None = None


@dataclass
class DriveBatch:
    """Lote de un usuario: se encola mientras se procesa en secuencia."""

    process_item: Callable[["DriveBatch", BatchItem], Awaitable[None]]
    on_update: Callable[["DriveBatch", bool], Awaitable[None]] | None = None
    idle_seconds: float = field(default_factory=batch_idle_seconds)
    title: str = "Subida a Drive"
    upload_label: str = "Subiendo a Drive"

    items: list[BatchItem] = field(default_factory=list)
    closed: bool = False       # ya no acepta archivos nuevos
    cancelled: bool = False
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    _taken: set[str] = field(default_factory=set)
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    _worker: asyncio.Task | None = None
    _idle_task: asyncio.Task | None = None
    _last_activity: float = field(default_factory=time.monotonic)

    # ── Encolado ─────────────────────────────────────────────────────────────
    def add(self, name: str, size: int = 0, payload=None,
            mime_type: str = "application/octet-stream") -> BatchItem | None:
        """Encola un archivo; None si el lote ya cerró."""
        if self.closed or self.cancelled:
            return None
        final = dedupe_name(sanitize_filename(name), self._taken)
        self._taken.add(final)
        item = BatchItem(name=final, size=max(0, int(size or 0)),
                         payload=payload, mime_type=mime_type)
        self.items.append(item)
        self._last_activity = time.monotonic()
        self._wake.set()
        self._restart_idle_timer()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())
        return item

    # ── Cierre / cancelación ─────────────────────────────────────────────────
    def close(self) -> None:
        """Cierra el lote: procesa lo encolado y termina."""
        if not self.closed:
            self.closed = True
            self._cancel_idle_timer()
            self._wake.set()
            if self._worker is None:
                self.finished_at = time.monotonic()

    def cancel(self) -> int:
        """Cancela lo pendiente (no el archivo en curso). Devuelve cuántos."""
        self.cancelled = True
        self.closed = True
        self._cancel_idle_timer()
        n = 0
        for item in self.items:
            if item.status == QUEUED:
                item.status = CANCELLED
                n += 1
        self._wake.set()
        return n

    async def wait(self) -> None:
        if self._worker is not None:
            await self._worker

    @property
    def done(self) -> bool:
        return self.finished_at is not None

    # ── Temporizador de inactividad ──────────────────────────────────────────
    def _restart_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self.idle_seconds > 0 and not self.closed:
            self._idle_task = asyncio.create_task(self._idle_watch())

    def _cancel_idle_timer(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    async def _idle_watch(self) -> None:
        try:
            await asyncio.sleep(self.idle_seconds)
        except asyncio.CancelledError:
            return
        # Solo cierra si de verdad no llegó nada nuevo en la ventana.
        if not self.closed and time.monotonic() - self._last_activity >= self.idle_seconds:
            logger.info("⏱️ Lote Drive cerrado por inactividad (%ss)", self.idle_seconds)
            self.close()
            await self._notify(force=True)

    # ── Worker secuencial ────────────────────────────────────────────────────
    async def _run(self) -> None:
        try:
            while True:
                item = next((i for i in self.items if i.status == QUEUED), None)
                if item is None:
                    if self.closed:
                        break
                    self._wake.clear()
                    # Re-chequeo tras limpiar para no perder un add() simultáneo
                    if any(i.status == QUEUED for i in self.items) or self.closed:
                        continue
                    await self._wake.wait()
                    continue
                if self.cancelled:
                    item.status = CANCELLED
                    continue
                item.status = DOWNLOADING
                item.started_at = time.monotonic()
                try:
                    await self.process_item(self, item)
                    if item.status not in (DONE, ERROR):
                        item.status = DONE
                        item.percent = 100.0
                        item.current = item.size
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # un archivo malo no mata el lote
                    item.status = ERROR
                    item.error = str(e)[:160] or e.__class__.__name__
                    logger.warning("❌ Lote Drive: %s -> %s", item.name, item.error)
                await self._notify(force=True)
        finally:
            self._cancel_idle_timer()
            self.finished_at = time.monotonic()
            await self._notify(force=True)

    async def _notify(self, force: bool = False) -> None:
        if self.on_update is None:
            return
        try:
            await self.on_update(self, force)
        except Exception:
            logger.debug("on_update del lote falló", exc_info=True)

    async def progress(self, item: BatchItem, status: str, percent: float = 0,
                       current: int | None = None,
                       speed: float | None = None,
                       eta: float | None = None) -> None:
        """Actualiza estado/progreso de un ítem y avisa (throttling en handler)."""
        changed = item.status != status
        item.status = status
        item.percent = max(0.0, min(100.0, float(percent or 0)))
        if current is not None:
            item.current = max(0, int(current))
        elif item.size:
            item.current = int(item.size * item.percent / 100)
        if speed is not None:
            item.speed = max(0.0, float(speed))
        if eta is not None:
            item.eta = max(0.0, float(eta))
        elif item.speed and item.size:
            item.eta = max(0, item.size - item.current) / item.speed
        await self._notify(force=changed)

    # ── Presentación ─────────────────────────────────────────────────────────
    @property
    def total_size(self) -> int:
        return sum(i.size for i in self.items)

    @property
    def finished_count(self) -> int:
        return sum(1 for i in self.items if i.status in (DONE, ERROR, CANCELLED))

    def _status_label(self, item: BatchItem) -> str:
        return {
            QUEUED: "En cola",
            DOWNLOADING: "Descargando de Telegram",
            UPLOADING: self.upload_label,
            DONE: "Completado",
            ERROR: "Error",
            CANCELLED: "Cancelado",
        }.get(item.status, item.status)

    def render(self) -> str:
        total = len(self.items)
        ok = sum(1 for i in self.items if i.status == DONE)
        bad = sum(1 for i in self.items if i.status == ERROR)
        cancelled = sum(1 for i in self.items if i.status == CANCELLED)
        queued = sum(1 for i in self.items if i.status == QUEUED)
        if not self.items:
            return (f"☁️ <b>{escape(self.title)}</b>\n"
                    "┠ Status: En cola\n"
                    "┠ File: 0/0")
        current_item = next(
            (i for i in self.items if i.status in (DOWNLOADING, UPLOADING)),
            next((i for i in self.items if i.status == QUEUED), self.items[-1]),
        )
        index = self.items.index(current_item) + 1
        now = time.monotonic()
        elapsed = None
        if current_item.started_at is not None:
            end = self.finished_at if self.done else now
            elapsed = max(0.0, (end or now) - current_item.started_at)
        current_bytes = current_item.current
        if current_item.status == DONE:
            current_bytes = current_item.size
        elif not current_bytes and current_item.size and current_item.percent:
            current_bytes = int(current_item.size * current_item.percent / 100)
        lines = [render_drive_status(
            current_item.name, current_bytes, current_item.size,
            self._status_label(current_item),
            file_index=index, file_total=total,
            elapsed=elapsed, speed=current_item.speed, eta=current_item.eta,
        ), ""]
        if self.done:
            head = "🚫 <b>Lote cancelado</b>" if self.cancelled else "✅ <b>Lote terminado</b>"
            batch_elapsed = format_compact_duration(
                (self.finished_at or now) - self.started_at)
            lines.append(
                f"{head} · Subidos {ok}/{total}"
                + (f" · fallidos {bad}" if bad else "")
                + (f" · cancelados {cancelled}" if cancelled else "")
                + f" · {format_compact_bytes(self.total_size)} · {batch_elapsed}")
        else:
            lines.append(
                f"📦 {ok}/{total} subidos"
                + (f" · ❌ {bad} fallidos" if bad else "")
                + (f" · ⏳ {queued} en cola" if queued else "")
                + f" · {format_compact_bytes(self.total_size)}"
                + ("" if self.closed else " · envía más o /done para cerrar"))
        for item in self.items:
            if item.status == DONE and item.link:
                lines.append(f"✅ <code>{escape(item.name)}</code>")
                lines.append(f"   🔗 {escape(item.link, quote=True)}")
            elif item.status == ERROR:
                lines.append(f"❌ <code>{escape(item.name)}</code>"
                             + (f" — {escape(item.error)}" if item.error else ""))
            elif item.status == CANCELLED and self.done:
                lines.append(f"🚫 <code>{escape(item.name)}</code>")
        return "\n".join(lines)
