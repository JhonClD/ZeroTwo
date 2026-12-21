"""Tests de la cola de lote Drive (utils/drive_batch.py), sin red ni Telegram."""

import asyncio
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.drive_batch import (
    CANCELLED, DONE, ERROR, DriveBatch, batch_idle_seconds,
    dedupe_name, sanitize_filename,
)


def make_batch(process=None, idle=0, updates=None):
    async def default_process(batch, item):
        item.link = f"drive:RikkaUploads/{item.name}"
    async def on_update(batch, force):
        if updates is not None:
            updates.append((force, batch.render()))
    return DriveBatch(process_item=process or default_process,
                      on_update=on_update, idle_seconds=idle)


class TestNames(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename('a/b\\c:d*e?.mkv'), "b_c_d_e_.mkv")
        self.assertEqual(sanitize_filename(""), "archivo")
        self.assertEqual(sanitize_filename("  cap 01.mkv "), "cap 01.mkv")

    def test_dedupe(self):
        taken = {"cap.mkv", "cap (1).mkv"}
        self.assertEqual(dedupe_name("cap.mkv", taken), "cap (2).mkv")
        self.assertEqual(dedupe_name("otro.mkv", taken), "otro.mkv")
        self.assertEqual(dedupe_name("sin_ext", {"sin_ext"}), "sin_ext (1)")

    def test_idle_env(self):
        os.environ["DRIVE_BATCH_IDLE_SECONDS"] = "15"
        self.assertEqual(batch_idle_seconds(), 15.0)
        os.environ["DRIVE_BATCH_IDLE_SECONDS"] = "0"
        self.assertEqual(batch_idle_seconds(), 0.0)
        os.environ["DRIVE_BATCH_IDLE_SECONDS"] = "basura"
        self.assertEqual(batch_idle_seconds(), 60.0)
        del os.environ["DRIVE_BATCH_IDLE_SECONDS"]


class TestBatch(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_sequential_and_close_command(self):
        order = []
        async def process(batch, item):
            order.append(item.name)
            await asyncio.sleep(0.01)
            item.link = f"drive:RikkaUploads/{item.name}"
        batch = make_batch(process)
        batch.add("a.mkv", 100)
        batch.add("b.mkv", 200)
        batch.add("c.mkv", 300)  # encolado mientras procesa
        batch.close()
        self.assertIsNone(batch.add("tarde.mkv", 1))  # cerrado no acepta
        await batch.wait()
        self.assertEqual(order, ["a.mkv", "b.mkv", "c.mkv"])
        self.assertTrue(all(i.status == DONE for i in batch.items))
        self.assertEqual(batch.total_size, 600)
        text = batch.render()
        self.assertIn("3/3", text)
        self.assertIn("Subidos 3/3", text)

    async def test_duplicates_renamed_in_batch(self):
        batch = make_batch()
        names = [batch.add("cap.mkv", 1).name for _ in range(3)]
        self.assertEqual(names, ["cap.mkv", "cap (1).mkv", "cap (2).mkv"])
        batch.close()
        await batch.wait()

    async def test_error_does_not_stop_batch(self):
        async def process(batch, item):
            if item.name == "malo.mkv":
                raise RuntimeError("rclone falló")
            item.link = "drive:RikkaUploads/" + item.name
        batch = make_batch(process)
        batch.add("bueno1.mkv", 10)
        batch.add("malo.mkv", 10)
        batch.add("bueno2.mkv", 10)
        batch.close()
        await batch.wait()
        self.assertEqual([i.status for i in batch.items], [DONE, ERROR, DONE])
        self.assertIn("rclone falló", batch.items[1].error)
        self.assertIn("fallidos 1", batch.render())

    async def test_idle_auto_close(self):
        batch = make_batch(idle=0.05)
        batch.add("a.mkv", 10)
        await asyncio.sleep(0.02)
        batch.add("b.mkv", 10)  # reinicia la ventana de inactividad
        await asyncio.wait_for(batch.wait(), timeout=2)
        self.assertTrue(batch.closed)
        self.assertTrue(batch.done)
        self.assertEqual(len(batch.items), 2)

    async def test_cancel_pending(self):
        started = asyncio.Event()
        async def process(batch, item):
            started.set()
            await asyncio.sleep(0.05)
            item.link = "drive:RikkaUploads/" + item.name
        batch = make_batch(process)
        batch.add("en_curso.mkv", 10)
        batch.add("pendiente1.mkv", 10)
        batch.add("pendiente2.mkv", 10)
        await started.wait()
        self.assertEqual(batch.cancel(), 2)
        await batch.wait()
        self.assertEqual([i.status for i in batch.items],
                         [DONE, CANCELLED, CANCELLED])

    async def test_empty_batch_close(self):
        batch = make_batch()
        batch.close()
        self.assertTrue(batch.done)
        await batch.wait()


if __name__ == "__main__":
    unittest.main()
