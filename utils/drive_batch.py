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

from utils.transfer_status import format_bytes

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
    percent: int = 0
    link: str | None = None   # enlace o ruta remota al terminar
    error: str | None = None


@dataclass
class DriveBatch:
    """Lote de un usuario: se encola mientras se procesa en secuencia."""

    process_item: Callable[["DriveBatch", BatchItem], Awaitable[None]]
    on_update: Callable[["DriveBatch", bool], Awaitable[None]] | None = None
    idle_seconds: float = field(default_factory=batch_idle_seconds)
    title: str = "Subida a Drive"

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
                try:
                    await self.process_item(self, item)
                    if item.status not in (DONE, ERROR):
                        item.status = DONE
                        item.percent = 100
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

    async def progress(self, item: BatchItem, status: str, percent: int = 0) -> None:
        """Actualiza estado/% de un ítem y avisa (el handler hace throttling)."""
        changed = item.status != status
        item.status = status
        item.percent = max(0, min(100, int(percent)))
        await self._notify(force=changed)

    # ── Presentación ─────────────────────────────────────────────────────────
    @property
    def total_size(self) -> int:
        return sum(i.size for i in self.items)

    @property
    def finished_count(self) -> int:
        return sum(1 for i in self.items if i.status in (DONE, ERROR, CANCELLED))

    def render(self) -> str:
        total = len(self.items)
        ok = sum(1 for i in self.items if i.status == DONE)
        bad = sum(1 for i in self.items if i.status == ERROR)
        if self.done:
            head = "🚫 <b>Lote cancelado</b>" if self.cancelled else "✅ <b>Lote terminado</b>"
        elif self.closed:
            head = f"☁️ <b>{escape(self.title)}</b> · lote cerrado, procesando"
        else:
            head = f"☁️ <b>{escape(self.title)}</b> · envía más archivos o /done para cerrar"
        lines = [
            head,
            f"📦 {self.finished_count}/{total} · {format_bytes(self.total_size)}"
            + (f" · ✅ {ok}" if ok else "") + (f" · ❌ {bad}" if bad else ""),
            "",
        ]
        for item in self.items:
            icon = _ICONS.get(item.status, "⏳")
            extra = ""
            if item.status in (DOWNLOADING, UPLOADING) and item.percent:
                extra = f" {item.percent}%"
            elif item.status == ERROR and item.error:
                extra = f" — {escape(item.error)}"
            lines.append(f"{icon} <code>{escape(item.name)}</code> "
                         f"({format_bytes(item.size)}){extra}")
            if item.status == DONE and item.link:
                lines.append(f"   🔗 {escape(item.link, quote=True)}")
        if self.done:
            elapsed = int((self.finished_at or time.monotonic()) - self.started_at)
            lines += ["", f"🏁 Subidos {ok}/{total}"
                      + (f" · fallidos {bad}" if bad else "")
                      + f" · {format_bytes(self.total_size)} · {elapsed // 60}m {elapsed % 60:02d}s"]
        return "\n".join(lines)
