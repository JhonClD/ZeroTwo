"""Tests del formato de estado Drive estilo CID, sin red ni Telegram."""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.drive_batch import UPLOADING, BatchItem, DriveBatch
from utils.transfer_status import (
    drive_progress_bar, format_compact_bytes, format_compact_duration,
    render_drive_status,
)

MB = 1024 ** 2
GB = 1024 ** 3


class TestDriveFormatHelpers(unittest.TestCase):
    def test_bar_partial_cell(self):
        # Ejemplo de CID: 13.38% -> 1 llena, 1 parcial, 11 vacías
        self.assertEqual(drive_progress_bar(13.38), "■▨" + "□" * 11)
        self.assertEqual(drive_progress_bar(0), "□" * 13)
        self.assertEqual(drive_progress_bar(100), "■" * 13)
        self.assertEqual(drive_progress_bar(50), "■" * 6 + "▨" + "□" * 6)
        self.assertEqual(len(drive_progress_bar(150)), 13)
        self.assertEqual(len(drive_progress_bar(-5)), 13)

    def test_compact_bytes(self):
        self.assertEqual(format_compact_bytes(199 * MB), "199.00MB")
        self.assertEqual(format_compact_bytes(int(1.45 * GB)), "1.45GB")
        self.assertEqual(format_compact_bytes(512), "512.00B")
        self.assertEqual(format_compact_bytes(0), "0.00B")

    def test_compact_duration(self):
        self.assertEqual(format_compact_duration(45), "45s")
        self.assertEqual(format_compact_duration(69), "1m9s")
        self.assertEqual(format_compact_duration(3720), "1h2m")
        self.assertEqual(format_compact_duration(None), "—")
        self.assertEqual(format_compact_duration(0), "0s")

    def test_render_drive_status_cid_example(self):
        text = render_drive_status(
            "Nombre del vídeo.mkv", 199 * MB, int(1.45 * GB),
            "Subiendo a Drive", file_index=1, file_total=100,
            elapsed=11, speed=18.53 * MB, eta=69)
        lines = text.splitlines()
        self.assertEqual(lines[0], "<b>Nombre del vídeo.mkv</b>")
        self.assertTrue(lines[1].startswith("[■▨"), lines[1])
        self.assertTrue(lines[1].endswith("] 13.41%") or "%" in lines[1])
        self.assertEqual(lines[2], "┠ Processed: 199.00MB of 1.45GB")
        self.assertEqual(lines[3], "┠ File: 1/100")
        self.assertEqual(lines[4], "┠ Status: Subiendo a Drive")
        self.assertEqual(lines[5], "┠ ETA: 1m9s")
        self.assertEqual(lines[6], "┠ Speed: 18.53MB/s")
        self.assertEqual(lines[7], "┠ Elapsed: 11s")

    def test_render_escapes_name(self):
        text = render_drive_status("a<b>.mkv", 1, 2, "En cola")
        self.assertIn("a&lt;b&gt;.mkv", text)
        self.assertIn("┠ File: 1/1", text)


class TestBatchRenderStyle(unittest.TestCase):
    def test_batch_render_block_and_summary(self):
        async def process(batch, item):
            pass
        batch = DriveBatch(process_item=process, idle_seconds=0)
        total = int(1.45 * GB)
        first = BatchItem(name="cap 01.mkv", size=total, status=UPLOADING,
                          percent=13.38, current=199 * MB,
                          speed=18.53 * MB, eta=69,
                          started_at=time.monotonic() - 11)
        batch.items = [first] + [
            BatchItem(name=f"cap {i:02d}.mkv", size=MB) for i in range(2, 101)
        ]
        text = batch.render()
        self.assertIn("<b>cap 01.mkv</b>", text)
        self.assertIn("[■▨" + "□" * 11 + "]", text)
        self.assertIn("┠ Processed: 199.00MB of 1.45GB", text)
        self.assertIn("┠ File: 1/100", text)
        self.assertIn("┠ Status: Subiendo a Drive", text)
        self.assertIn("┠ ETA: 1m9s", text)
        self.assertIn("┠ Speed: 18.53MB/s", text)
        self.assertIn("0/100 subidos", text)
        self.assertIn("99 en cola", text)


if __name__ == "__main__":
    unittest.main()
