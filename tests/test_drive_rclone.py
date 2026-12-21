"""Tests del backend rclone de /gdrive_upload (sin red ni credenciales)."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# El módulo importa requests/bs4 para la descarga pública; en entornos de
# test sin esas dependencias basta un stub mínimo para importar el uploader.
for _name in ('requests', 'bs4'):
    if _name not in sys.modules:
        try:
            __import__(_name)
        except ImportError:
            _stub = types.ModuleType(_name)
            if _name == 'requests':
                _stub.Session = object
                _stub.RequestException = Exception
            else:
                _stub.BeautifulSoup = object
            sys.modules[_name] = _stub

from downloaders import drive_downloader as dd  # noqa: E402

RCLONE_LOCAL = Path.home() / 'workspace' / 'tools' / 'rclone' / 'rclone'


class ParseProgressTests(unittest.TestCase):
    def test_stats_one_line(self):
        parsed = dd.parse_rclone_progress(
            '2026/12/21 21:33:59 INFO  :     5.996 MiB / 28.610 MiB, 21%, 5.996 MiB/s, ETA 3s'
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['percent'], 21.0)
        self.assertAlmostEqual(parsed['current'], 5.996 * 1024 ** 2, delta=2048)
        self.assertAlmostEqual(parsed['total'], 28.610 * 1024 ** 2, delta=2048)
        self.assertAlmostEqual(parsed['speed'], 5.996 * 1024 ** 2, delta=2048)

    def test_transferred_variant_and_gib(self):
        parsed = dd.parse_rclone_progress(
            'Transferred: 1.234 GiB / 5.678 GiB, 21%, 10 MiB/s, ETA 7m'
        )
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed['total'], 5.678 * 1024 ** 3, delta=1024 ** 2)

    def test_non_progress_lines(self):
        self.assertIsNone(dd.parse_rclone_progress('INFO  : big.bin: Copied (new)'))
        self.assertIsNone(dd.parse_rclone_progress(''))
        self.assertIsNone(dd.parse_rclone_progress('ERROR : Failed to copy'))


class RemotePathTests(unittest.TestCase):
    def test_default_and_subfolder(self):
        with mock.patch.dict(os.environ, {'RCLONE_REMOTE': 'drive', 'RCLONE_UPLOAD_DIR': 'RikkaUploads'}):
            self.assertEqual(
                dd.RcloneUploader.remote_path('cap 01.mkv'),
                'drive:RikkaUploads/cap 01.mkv',
            )
            self.assertEqual(
                dd.RcloneUploader.remote_path('cap 01.mkv', 'Anime'),
                'drive:RikkaUploads/Anime/cap 01.mkv',
            )

    def test_traversal_is_sanitized(self):
        with mock.patch.dict(os.environ, {'RCLONE_REMOTE': 'drive', 'RCLONE_UPLOAD_DIR': 'RikkaUploads'}):
            path = dd.RcloneUploader.remote_path('../evil.txt', '../../etc')
            self.assertNotIn('..', path)
            self.assertTrue(path.startswith('drive:RikkaUploads/'))


@unittest.skipUnless(RCLONE_LOCAL.exists(), 'rclone local no disponible')
class RcloneUploadLocalTests(unittest.TestCase):
    def test_upload_to_local_remote(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                config = tmp_path / 'rclone.conf'
                config.write_text('[drive]\ntype = local\n')
                source = tmp_path / 'prueba.bin'
                source.write_bytes(b'x' * (2 * 1024 * 1024))
                env = {
                    'RCLONE_BIN': str(RCLONE_LOCAL),
                    'RCLONE_REMOTE': 'drive',
                    'RCLONE_UPLOAD_DIR': 'RikkaUploads',
                    'RCLONE_CONFIG': str(config),
                }
                progress = []

                async def callback(text):
                    progress.append(text)

                dd.RcloneUploader._availability_cache.clear()
                old_cwd = os.getcwd()
                os.chdir(tmp)
                try:
                    with mock.patch.dict(os.environ, env):
                        self.assertTrue(await dd.RcloneUploader.is_available())
                        success, info, error = await dd.RcloneUploader.upload(
                            source, progress_callback=callback,
                        )
                finally:
                    os.chdir(old_cwd)
                self.assertTrue(success, error)
                self.assertEqual(info['remote_path'], 'drive:RikkaUploads/prueba.bin')
                uploaded = tmp_path / 'RikkaUploads' / 'prueba.bin'
                self.assertEqual(uploaded.stat().st_size, source.stat().st_size)
                self.assertTrue(progress)

        asyncio.run(run())


class BackendSelectionTests(unittest.TestCase):
    def test_long_folder_id_uses_api(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / 'a.txt'
                source.write_text('hola')
                api_calls = []

                def fake_api(file_path, folder_id, mime_type, progress_emit):
                    api_calls.append(folder_id)
                    progress_emit(file_path.stat().st_size)
                    return {'id': 'x', 'name': file_path.name, 'webViewLink': 'https://example.invalid'}

                with mock.patch.object(dd.RcloneUploader, 'is_available', new=mock.AsyncMock(return_value=True)), \
                        mock.patch.object(dd, '_upload_api_sync', side_effect=fake_api):
                    success, info, error = await dd.DriveUploader.upload(
                        source, folder_id='1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms',
                    )
                self.assertTrue(success, error)
                self.assertEqual(api_calls, ['1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms'])

        asyncio.run(run())

    def test_rclone_failure_falls_back_to_api(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / 'a.txt'
                source.write_text('hola')

                def fake_api(file_path, folder_id, mime_type, progress_emit):
                    self.assertIsNone(folder_id)
                    return {'id': 'x', 'name': file_path.name}

                with mock.patch.object(dd.RcloneUploader, 'is_available', new=mock.AsyncMock(return_value=True)), \
                        mock.patch.object(dd.RcloneUploader, 'upload', new=mock.AsyncMock(return_value=(False, None, 'boom'))), \
                        mock.patch.object(dd, '_upload_api_sync', side_effect=fake_api):
                    success, info, error = await dd.DriveUploader.upload(source, folder_id='Anime')
                self.assertTrue(success, error)
                self.assertEqual(info['name'], 'a.txt')

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
