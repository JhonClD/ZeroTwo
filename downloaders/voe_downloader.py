"""Descarga de videos alojados en VOE (adaptado de voe-dl-uttuuw.js)."""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from utils.transfer_status import TransferProgress, render_transfer_status

logger = logging.getLogger(__name__)

UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/136.0.0.0 Safari/537.36'
)
PAGE_TIMEOUT = 25
RANGE_TIMEOUT = 45
DIRECT_TIMEOUT = 120
RANGE_CONNECTIONS = 4
RANGE_CHUNK_SIZE = 8 * 1024 * 1024
RANGE_RETRIES = 3
FFMPEG_TIMEOUT = 15 * 60
MAX_PAGE_CHARS = 5 * 1024 * 1024
MAX_VIDEO_SIZE = 1500 * 1024 * 1024

MIRROR_CACHE_PATH = Path(tempfile.gettempdir()) / 'zerotwo-voe-mirrors.json'
MIRROR_CACHE_TTL = 6 * 60 * 60
MAX_LEARNED_MIRRORS = 20

VOE_MIRRORS = (
    'susanexpectcare.com',
    'kathyinformationwhether.com',
    'stevenfamilyedge.com',
    'walterprettytheir.com',
    'voe.sx',
    'markstyleall.com',
    'lukecomparetwo.com',
    'jilliandescribecompany.com',
)
KNOWN_VOE_MIRRORS = set(VOE_MIRRORS)
_JUNK_PATTERNS = ('@$', '^^', '~@', '%?', '*~', '!!', '#&')


def _normalize_host(value: str) -> str:
    try:
        raw = str(value or '').strip()
        parsed = urlparse(raw if '://' in raw else f'https://{raw}')
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
            return ''
        host = (parsed.hostname or '').lower().rstrip('.')
        if not host or '.' not in host:
            return ''
        if re.search(r'(?:^|\.)(?:localhost|local|internal|test|invalid|example)$', host):
            return ''
        if re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', host):
            return ''
        if not re.match(r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$', host):
            return ''
        return host
    except Exception:
        return ''


def _safe_https_url(value: str, base_url: str | None = None) -> str | None:
    try:
        resolved = urljoin(base_url, str(value or '').strip()) if base_url else str(value or '').strip()
        parsed = urlparse(resolved)
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
            return None
        if not _normalize_host(parsed.hostname or ''):
            return None
        return resolved
    except Exception:
        return None


def _load_learned_mirrors() -> list[str]:
    now = time.time()
    try:
        data = json.loads(MIRROR_CACHE_PATH.read_text(encoding='utf-8'))
        entries = data.get('mirrors', []) if isinstance(data, dict) else []
        hosts = []
        for entry in entries:
            host = _normalize_host((entry or {}).get('host', ''))
            expires = float((entry or {}).get('expiresAt', 0))
            if host and expires > now and host not in KNOWN_VOE_MIRRORS:
                hosts.append(host)
        return hosts[:MAX_LEARNED_MIRRORS]
    except Exception:
        return []


def _remember_mirror(value: str) -> None:
    host = _normalize_host(value)
    if not host or host in KNOWN_VOE_MIRRORS:
        return
    now = time.time()
    try:
        current = []
        if MIRROR_CACHE_PATH.exists():
            data = json.loads(MIRROR_CACHE_PATH.read_text(encoding='utf-8'))
            for entry in (data.get('mirrors', []) if isinstance(data, dict) else []):
                h = _normalize_host((entry or {}).get('host', ''))
                exp = float((entry or {}).get('expiresAt', 0))
                if h and exp > now and h != host and h not in KNOWN_VOE_MIRRORS:
                    current.append({'host': h, 'expiresAt': exp})
        entries = [{'host': host, 'expiresAt': now + MIRROR_CACHE_TTL}, *current][:MAX_LEARNED_MIRRORS]
        tmp_path = MIRROR_CACHE_PATH.with_suffix(f'.{os.getpid()}.tmp')
        tmp_path.write_text(json.dumps({'mirrors': entries}), encoding='utf-8')
        os.replace(tmp_path, MIRROR_CACHE_PATH)
    except Exception as exc:
        logger.debug('No se pudo guardar el mirror VOE %s: %s', host, exc)


def _decode_url(value: str) -> str:
    cleaned = (
        str(value or '')
        .replace(r'\/', '/')
        .replace(r'\u0026', '&')
        .replace('&amp;', '&')
        .strip()
    )
    if not re.match(r'^https?://', cleaned, re.I) and re.match(r'^[A-Za-z0-9+/=]{16,}$', cleaned):
        try:
            decoded = base64.b64decode(cleaned).decode('utf-8').strip()
            if re.match(r'^https?://', decoded, re.I):
                return decoded
        except Exception:
            pass
    return cleaned


def _is_fake_video_url(value: str) -> bool:
    return bool(re.search(r'bigbuckbunny|test[-_]?video|sample[-_]?video|placeholder', str(value or ''), re.I))


def _deobfuscate_payload(raw: str) -> dict | None:
    try:
        step1 = codecs.encode(raw, 'rot_13')
        for pattern in _JUNK_PATTERNS:
            step1 = step1.replace(pattern, '')
        step1 = step1.replace('_', '')
        step2 = base64.b64decode(step1).decode('utf-8')
        step3 = ''.join(chr(ord(c) - 3) for c in step2)
        final_json = base64.b64decode(step3[::-1]).decode('utf-8')
        data = json.loads(final_json)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _add_media_candidate(candidates: list[str], value: str) -> None:
    decoded = _decode_url(value)
    if not decoded or _is_fake_video_url(decoded):
        return
    try:
        parsed = urlparse(decoded)
        if parsed.scheme != 'https':
            return
        if re.search(r'\.(?:mp4|m3u8)(?:[?#]|$)|/hls(?:[/?#]|$)', decoded, re.I):
            if decoded not in candidates:
                candidates.append(decoded)
    except Exception:
        pass


def _extract_js_redirect(page_html: str, current_url: str) -> str | None:
    patterns = (
        r'''window\.location\.href\s*=\s*["']([^"']+)["']''',
        r'''window\.location\s*=\s*["']([^"']+)["']''',
        r'''location\.replace\(\s*["']([^"']+)["']\s*\)''',
        r'''<meta[^>]+http-equiv=["']refresh["'][^>]+url=([^"'\s>]+)''',
    )
    for pattern in patterns:
        match = re.search(pattern, page_html, re.I)
        if match and match.group(1):
            resolved = _safe_https_url(_decode_url(match.group(1)), current_url)
            if resolved:
                return resolved
    return None


def _parse_content_range(value: str | None) -> tuple[int, int, int] | None:
    match = re.match(r'^bytes\s+(\d+)-(\d+)/(\d+)$', str(value or '').strip(), re.I)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


class VoeDownloader:
    """Extrae streams MP4/HLS de VOE y sus espejos, y los descarga con progreso."""

    @staticmethod
    def is_voe_url(url: str) -> bool:
        host = _normalize_host(url)
        if not host:
            return False
        candidates = (host, host[4:]) if host.startswith('www.') else (host,)
        learned = set(_load_learned_mirrors())
        return any(c in KNOWN_VOE_MIRRORS or c in learned or 'voe' in c for c in candidates)

    @staticmethod
    def parse_voe_url(url: str) -> dict:
        parsed = urlparse(str(url or '').strip())
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
            raise ValueError('Solo se aceptan enlaces HTTPS válidos de VOE.')
        parts = [p for p in parsed.path.split('/') if p]
        video_id = None
        if len(parts) >= 2 and re.match(r'^(?:e|v|d)$', parts[0], re.I):
            video_id = parts[1]
        elif len(parts) == 1:
            video_id = parts[0]
        if not video_id or not re.match(r'^[a-z0-9_-]{6,64}$', video_id, re.I):
            raise ValueError('No se pudo reconocer el identificador del video de VOE.')
        return {
            'id': video_id,
            'original_host': parsed.hostname or '',
            'page_url': f'https://voe.sx/e/{video_id}',
        }

    @staticmethod
    def extract_manifest(page_html: str) -> str | None:
        candidates: list[str] = []

        # 1. JSON ofuscado <script type="application/json">["..."]</script>
        for match in re.finditer(
            r'''<script[^>]+type=["']application/json["'][^>]*>\s*\[\s*["']([^"']+)["']\s*\]\s*</script>''',
            page_html,
            re.I,
        ):
            decoded = _deobfuscate_payload(match.group(1))
            if not decoded:
                continue
            for key in ('source', 'file', 'hls', 'direct_access_url'):
                val = decoded.get(key)
                if isinstance(val, str):
                    _add_media_candidate(candidates, val)
            if isinstance(decoded.get('sources'), list):
                for s in decoded['sources']:
                    if isinstance(s, dict):
                        val = s.get('hls') or s.get('file') or s.get('src')
                        if isinstance(val, str):
                            _add_media_candidate(candidates, val)

        # 2. Strings largos ofuscados
        for raw in re.findall(r'''["']([A-Za-z0-9+/=@$^~%*!#&_]{60,})["']''', page_html):
            decoded = _deobfuscate_payload(raw)
            if decoded:
                val = decoded.get('source') or decoded.get('hls') or decoded.get('file')
                if isinstance(val, str):
                    _add_media_candidate(candidates, val)

        # 3. Campos hls/source/file en texto plano o Base64
        for match in re.finditer(r'''["'](?:hls|source|file)["']\s*:\s*["']([^"']+)["']''', page_html, re.I):
            _add_media_candidate(candidates, match.group(1))

        # 4. Variables en atob(...)
        for match in re.finditer(r'''atob\(\s*["']([A-Za-z0-9+/=]{20,})["']\s*\)''', page_html, re.I):
            _add_media_candidate(candidates, match.group(1))

        # 5. Enlaces .m3u8 directos
        for raw in re.findall(r'''https?:\\?/\\?/[^\s"'<>]+?\.m3u8(?:\?[^\s"'<>]*)?''', page_html, re.I):
            _add_media_candidate(candidates, raw)

        for candidate in candidates:
            parsed = urlparse(candidate)
            if parsed.scheme == 'https' and re.search(r'\.m3u8', parsed.path, re.I) and not _is_fake_video_url(candidate):
                return candidate
        return None

    @staticmethod
    def extract_direct_mp4(page_html: str) -> str | None:
        for match in re.finditer(
            r'''<script[^>]+type=["']application/json["'][^>]*>\s*\[\s*["']([^"']+)["']\s*\]\s*</script>''',
            page_html,
            re.I,
        ):
            decoded = _deobfuscate_payload(match.group(1))
            if not decoded:
                continue
            direct = decoded.get('direct_access_url')
            if isinstance(direct, list) and direct:
                url = _decode_url(direct[0])
                if url and not _is_fake_video_url(url):
                    return url
            if isinstance(direct, str):
                url = _decode_url(direct)
                if url and not _is_fake_video_url(url):
                    return url

        for match in re.finditer(
            r'''(?:direct_access_url|source|file|src|url|video_url)\s*[:=]\s*["'](https?:\\?/\\?/[^"']+\.mp4(?:\?[^"']*)?)["']''',
            page_html,
            re.I,
        ):
            url = _decode_url(match.group(1))
            if url and not _is_fake_video_url(url):
                return url

        mp4_match = re.search(r'''https?:\\?/\\?/[^\s"'<>]+?\.mp4(?:\?[^\s"'<>]*)?''', page_html, re.I)
        if mp4_match and not _is_fake_video_url(mp4_match.group(0)):
            return _decode_url(mp4_match.group(0))
        return None

    @classmethod
    def _fetch_single_candidate(cls, start_url: str) -> dict:
        safe_start = _safe_https_url(start_url)
        if not safe_start:
            raise ValueError('La URL inicial del mirror VOE no es HTTPS segura.')

        session = requests.Session()
        current_url = safe_start
        visited = {current_url}

        for hop in range(12):
            headers = {
                'User-Agent': UA,
                'Referer': 'https://tioanime.com/' if hop == 0 else start_url,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            }
            response = None
            last_error = None
            for retry in range(3):
                try:
                    response = session.get(
                        current_url,
                        headers=headers,
                        allow_redirects=False,
                        timeout=PAGE_TIMEOUT,
                    )
                    if response.status_code not in (403, 429, 500, 502, 503, 504) or retry == 2:
                        break
                    time.sleep(0.5 * (retry + 1))
                except Exception as exc:
                    last_error = exc
                    if retry == 2:
                        raise
                    time.sleep(0.5 * (retry + 1))
            if response is None:
                raise RuntimeError(str(last_error or 'Sin respuesta del mirror VOE'))

            if 300 <= response.status_code < 400:
                location = response.headers.get('location')
                if not location:
                    raise ValueError(f'Redirección HTTP {response.status_code} sin Location')
                next_url = _safe_https_url(location, current_url)
                if not next_url:
                    raise ValueError('Redirección HTTP bloqueada: destino no válido.')
                if next_url in visited:
                    raise ValueError(f'Bucle de redirección detectado en {urlparse(next_url).hostname}')
                visited.add(next_url)
                current_url = next_url
                continue

            if not response.ok:
                raise RuntimeError(f'HTTP {response.status_code} en {urlparse(current_url).hostname}')

            page_html = response.text or ''
            if len(page_html) > MAX_PAGE_CHARS:
                raise ValueError('La página de VOE es demasiado grande.')

            cookie_header = '; '.join(f'{k}={v}' for k, v in session.cookies.get_dict().items())
            if cls.extract_manifest(page_html) or cls.extract_direct_mp4(page_html):
                return {'html': page_html, 'final_url': current_url, 'cookie_header': cookie_header}

            js_redirect = _extract_js_redirect(page_html, current_url)
            if js_redirect and js_redirect != current_url:
                if js_redirect in visited:
                    raise ValueError(f'Bucle de redirección JS en {urlparse(js_redirect).hostname}')
                visited.add(js_redirect)
                current_url = js_redirect
                continue

            return {'html': page_html, 'final_url': current_url, 'cookie_header': cookie_header}

        raise RuntimeError(f'Demasiados saltos de redirección en {urlparse(current_url).hostname}')

    @classmethod
    def _resolve_stream_sync(cls, page_url: str) -> dict:
        voe = cls.parse_voe_url(page_url)
        learned = _load_learned_mirrors()
        known = set(learned) | KNOWN_VOE_MIRRORS
        original_host = _normalize_host(voe['original_host'])
        ordered = []
        for host in ([original_host] if original_host and original_host in known else []) + learned + list(VOE_MIRRORS):
            norm = _normalize_host(host)
            if norm and norm not in ordered:
                ordered.append(norm)

        errors = []
        for mirror in ordered:
            mirror_url = f'https://{mirror}/e/{voe["id"]}'
            try:
                data = cls._fetch_single_candidate(mirror_url)
                final_url = _safe_https_url(data['final_url'], mirror_url)
                if not final_url:
                    raise ValueError('URL final del mirror no es HTTPS segura.')
                final_host = _normalize_host(final_url)
                manifest = cls.extract_manifest(data['html'])
                raw_mp4 = cls.extract_direct_mp4(data['html'])
                direct_mp4 = _safe_https_url(raw_mp4, final_url) if raw_mp4 else None

                if manifest or direct_mp4:
                    _remember_mirror(mirror)
                    _remember_mirror(final_host)
                    return {
                        'stream_url': direct_mp4 or manifest,
                        'stream_type': 'mp4' if direct_mp4 else 'hls',
                        'cookie_header': data['cookie_header'],
                        'referer': final_url or voe['page_url'],
                    }
                errors.append(f'{mirror}: sin stream')
            except Exception as exc:
                errors.append(f'{mirror}: {exc}')

        raise RuntimeError('No se pudo extraer el video de VOE: ' + ' | '.join(errors[:6]))

    @staticmethod
    def _download_mp4_sequential(stream_url: str, output_path: Path, headers: dict, progress=None) -> int:
        written = 0
        with requests.get(stream_url, headers=headers, stream=True, timeout=(20, DIRECT_TIMEOUT), allow_redirects=True) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get('Content-Type', '').lower()
            if 'text/html' in ctype or 'application/json' in ctype:
                raise ValueError(f'La CDN devolvió {ctype} en lugar de MP4.')
            try:
                total = max(0, int(resp.headers.get('Content-Length') or 0))
            except (TypeError, ValueError):
                total = 0
            with output_path.open('wb') as out:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > MAX_VIDEO_SIZE:
                        raise ValueError('El video supera el límite máximo permitido de 1.5 GB.')
                    out.write(chunk)
                    if progress:
                        progress(written, total)
        if written == 0:
            raise ValueError('VOE devolvió un archivo vacío.')
        return written

    @staticmethod
    def _download_mp4_parallel(stream_url: str, output_path: Path, total: int, headers: dict, progress=None) -> int:
        parts = (total + RANGE_CHUNK_SIZE - 1) // RANGE_CHUNK_SIZE
        with output_path.open('wb') as out:
            out.truncate(total)

        downloaded = 0

        def fetch_part(part: int) -> tuple[int, bytes]:
            start = part * RANGE_CHUNK_SIZE
            end = min(total - 1, start + RANGE_CHUNK_SIZE - 1)
            last_err = None
            for retry in range(1, RANGE_RETRIES + 1):
                try:
                    resp = requests.get(
                        stream_url,
                        headers={**headers, 'Range': f'bytes={start}-{end}'},
                        timeout=(15, RANGE_TIMEOUT),
                        allow_redirects=True,
                    )
                    prange = _parse_content_range(resp.headers.get('Content-Range'))
                    ctype = resp.headers.get('Content-Type', '').lower()
                    if (
                        resp.status_code != 206
                        or not prange
                        or prange != (start, end, total)
                        or 'text/html' in ctype
                        or 'application/json' in ctype
                    ):
                        raise ValueError(f'Respuesta Range inválida (HTTP {resp.status_code})')
                    data = resp.content
                    if len(data) != end - start + 1:
                        raise ValueError(f'Bloque incompleto ({len(data)} bytes)')
                    return start, data
                except Exception as exc:
                    last_err = exc
                    if retry < RANGE_RETRIES:
                        time.sleep(retry)
            raise RuntimeError(f'Bloque {part + 1}/{parts}: {last_err}')

        with ThreadPoolExecutor(max_workers=min(RANGE_CONNECTIONS, parts)) as pool:
            futures = {pool.submit(fetch_part, p): p for p in range(parts)}
            with output_path.open('r+b') as out:
                for fut in as_completed(futures):
                    start, data = fut.result()
                    out.seek(start)
                    out.write(data)
                    downloaded += len(data)
                    if progress:
                        progress(downloaded, total)
        return downloaded

    @staticmethod
    def _download_hls_ffmpeg(stream_url: str, output_path: Path, referer: str, cookie_header: str) -> int:
        header_lines = [f'Referer: {referer}', f'User-Agent: {UA}']
        if cookie_header:
            header_lines.append(f'Cookie: {cookie_header}')
        headers_arg = '\r\n'.join(header_lines) + '\r\n'
        cmd = [
            'ffmpeg', '-y', '-v', 'error',
            '-headers', headers_arg,
            '-i', stream_url,
            '-c', 'copy',
            '-bsf:a', 'aac_adtstoasc',
            str(output_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        if result.returncode != 0 or not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError(f'ffmpeg falló al descargar HLS: {(result.stderr or "").strip()[-400:]}')
        return output_path.stat().st_size

    @classmethod
    def _download_sync(cls, stream_info: dict, output_path: Path, progress=None) -> int:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if stream_info['stream_type'] == 'hls':
                return cls._download_hls_ffmpeg(
                    stream_info['stream_url'],
                    output_path,
                    stream_info['referer'],
                    stream_info['cookie_header'],
                )

            headers = {
                'User-Agent': UA,
                'Referer': stream_info['referer'],
                'Accept': 'video/mp4,video/*;q=0.9,*/*;q=0.8',
            }
            if stream_info['cookie_header']:
                headers['Cookie'] = stream_info['cookie_header']

            try:
                probe = requests.get(
                    stream_info['stream_url'],
                    headers={**headers, 'Range': 'bytes=0-0'},
                    stream=True,
                    timeout=(15, PAGE_TIMEOUT),
                    allow_redirects=True,
                )
                prange = _parse_content_range(probe.headers.get('Content-Range'))
                probe_len = int(probe.headers.get('Content-Length') or 0)
                ctype = probe.headers.get('Content-Type', '').lower()
                status = probe.status_code
                probe.close()
                if 'text/html' in ctype or 'application/json' in ctype:
                    raise ValueError(f'La CDN devolvió {ctype} en lugar de MP4.')
                total = prange[2] if prange else probe_len
                if total > MAX_VIDEO_SIZE:
                    raise ValueError('El video supera el límite máximo permitido de 1.5 GB.')
                if status == 206 and prange and prange[0] == 0 and prange[1] == 0 and total > 0:
                    try:
                        return cls._download_mp4_parallel(stream_info['stream_url'], output_path, total, headers, progress)
                    except Exception as exc:
                        output_path.unlink(missing_ok=True)
                        logger.debug('VOE MP4 paralelo falló (%s); usando modo secuencial.', exc)
            except Exception:
                pass

            return cls._download_mp4_sequential(stream_info['stream_url'], output_path, headers, progress)
        except Exception:
            output_path.unlink(missing_ok=True)
            raise

    @classmethod
    async def download(
        cls,
        url: str,
        dest_dir: Path,
        filename: str | None = None,
        progress_callback=None,
        status_renderer=None,
    ) -> tuple[bool, Path | None, str | None]:
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        out_name = filename or 'voe_video.mp4'
        if not out_name.lower().endswith('.mp4'):
            out_name += '.mp4'
        output_path = dest / out_name

        try:
            stream_info = await asyncio.to_thread(cls._resolve_stream_sync, url)
            loop = asyncio.get_running_loop()
            meter = TransferProgress()
            last_update = [0.0]

            def on_progress(current: int, total: int) -> None:
                if not progress_callback:
                    return
                now = time.monotonic()
                if now - last_update[0] < 2.5 and (total <= 0 or current < total):
                    return
                last_update[0] = now
                if status_renderer:
                    text = status_renderer('download', out_name, current, total, meter)
                else:
                    text = render_transfer_status('download', out_name, current, total, meter)
                fut = asyncio.run_coroutine_threadsafe(progress_callback(text), loop)
                try:
                    fut.result(timeout=15)
                except Exception:
                    logger.debug('No se pudo emitir el progreso de VOE', exc_info=True)

            await asyncio.to_thread(cls._download_sync, stream_info, output_path, on_progress)
            return True, output_path, None
        except Exception as exc:
            output_path.unlink(missing_ok=True)
            return False, None, str(exc)
