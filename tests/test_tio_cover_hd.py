import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from handlers import tioanime_notify_handler as tio


def test_video_meta_genera_cover_hd(tmp_path):
    video = tmp_path / "ep.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc=size=1280x720:rate=10:duration=3",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    duration, thumb, width, height, cover = asyncio.run(tio._video_meta(video, tmp_path))
    assert (width, height) == (1280, 720)
    assert thumb and Path(thumb).stat().st_size <= 200 * 1024
    assert cover and Path(cover).stat().st_size > 0
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", cover],
        text=True,
    ).strip()
    assert probe == "1280,720"


def test_send_episode_video_reenvia_con_cover_y_borra_primera():
    events = []

    class FakeMessage:
        video = SimpleNamespace(file_id="FILE123")

        async def edit_caption(self, *a, **k):
            events.append("edit_caption")

        async def delete(self):
            events.append("delete")

    class FakeClient:
        async def send_video(self, chat_id, path, **kwargs):
            events.append(("send", kwargs.get("disable_notification"), "caption" in kwargs))
            return FakeMessage()

    with mock.patch.object(tio, "_bot_api_send_video_cover",
                           side_effect=lambda *a: events.append(("cover", a[1], a[3]))):
        asyncio.run(tio._send_episode_video(
            FakeClient(), 42, Path("ep.mp4"),
            {"caption": "<b>Ep</b>", "thumb": "t.jpg"},
            "cover_hd.jpg", 1440, 1280, 720,
        ))
    assert events == [("send", True, False), ("cover", "FILE123", "<b>Ep</b>"), "delete"]


def test_send_episode_video_fallback_si_bot_api_falla():
    events = []

    class FakeMessage:
        video = SimpleNamespace(file_id="FILE123")

        async def edit_caption(self, caption, **k):
            events.append(("edit_caption", caption))

        async def delete(self):
            events.append("delete")

    class FakeClient:
        async def send_video(self, chat_id, path, **kwargs):
            return FakeMessage()

    with mock.patch.object(tio, "_bot_api_send_video_cover",
                           side_effect=RuntimeError("rechazado")):
        asyncio.run(tio._send_episode_video(
            FakeClient(), 42, Path("ep.mp4"), {"caption": "Ep"},
            "cover_hd.jpg", 1440, 1280, 720,
        ))
    assert events == [("edit_caption", "Ep")]
