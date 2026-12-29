import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from downloaders.yourupload_downloader import YourUploadDownloader as YU


class FakeResponse:
    def __init__(self, text, url):
        self.text = text
        self.url = url

    def raise_for_status(self):
        pass


def test_extract_ignora_novideo():
    page = "var o = { file: 'https://www.yourupload.com/embed/novideo.mp4' }"
    assert YU._extract_direct_url("https://www.yourupload.com/embed/abc", page) is None


def test_respaldo_ruta_download():
    pages = {
        "https://www.yourupload.com/embed/abc123": FakeResponse(
            "file: '/embed/novideo.mp4'", "https://www.yourupload.com/embed/abc123"),
        "https://www.yourupload.com/watch/abc123": FakeResponse(
            '<a href="/download?file=5441548">Download</a>',
            "https://www.yourupload.com/watch/abc123"),
        "https://www.yourupload.com/download?file=5441548": FakeResponse(
            '<a data-url="/download?file=5441548&amp;sendFile=true&amp;token=68c7">Download File</a>',
            "https://www.yourupload.com/download?file=5441548"),
    }

    class FakeSession:
        headers = {}

        def get(self, url, **kwargs):
            return pages[url]

    with mock.patch("downloaders.yourupload_downloader.requests.Session", FakeSession):
        session, direct = YU._resolve_sync("https://www.yourupload.com/embed/abc123")
    assert direct == "https://www.yourupload.com/download?file=5441548&sendFile=true&token=68c7"


def test_reproductor_con_video_no_usa_respaldo():
    class FakeSession:
        headers = {}

        def get(self, url, **kwargs):
            assert "/watch/" not in url
            return FakeResponse(
                "file: 'https://cdn.example.com/video.mp4'", url)

    with mock.patch("downloaders.yourupload_downloader.requests.Session", FakeSession):
        _, direct = YU._resolve_sync("https://www.yourupload.com/embed/abc123")
    assert direct == "https://cdn.example.com/video.mp4"
