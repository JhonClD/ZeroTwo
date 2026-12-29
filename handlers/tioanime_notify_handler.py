"""
tioanime_notify_handler.py — Notificador automático de nuevos episodios
TioAnime (SUB) + LatAnime (LAT/ESP) para Zero Two (Pyrogram / Telegram).

Puerto de plugins/tioanime-notify.js (WhatsApp/Baileys) para ZeroTwo:
detecta episodios, los encola y los envía al chat como documento/video.
Fuentes: TioAnime usa YourUpload → MEGA; LatAnime usa MediaFire → MEGA → GoFile.

Comandos (mismos nombres que el JS):
  /tiostart [min]   /tiostop     /tiostatus   /tiocheck
  /tioqueue         /tioflush    /tiounblock  /tiointerval <min>
  /tioexample [N]   /latexample [N]

Comandos "owner-only" (tiostart, tiostop, tiointerval, tioflush, tiounblock):
  Restringidos vía la lista OWNER_IDS (variable de entorno TIOANIME_OWNER_IDS,
  IDs de Telegram separados por coma). Si no se configura ninguno, no se
  restringe (comportamiento abierto, ya que Zero Two no tiene un concepto de
  "owner" global como el bot de WhatsApp).
"""

import os
import re
import json
import html
import time
import asyncio
import logging
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from pyrogram import filters, enums
from pyrogram.types import Message

from downloaders import GoFileDownloader, MEGADownloader, MediaFireDownloader, VoeDownloader, YourUploadDownloader
from utils.transfer_status import TransferProgress

logger = logging.getLogger(__name__)

TIOANIME_URL = 'https://tioanime.com'
LATANIME_URL = 'https://latanime.org'

CHECK_INTERVAL_DEFAULT = 10
QUEUE_DELAY            = 90
MAX_REINTENTOS         = 3
ESPERA_REINTENTO       = 3 * 60
ESPERA_REQUEUE         = 5 * 60

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
HEADERS = {
    'User-Agent': UA,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'es-419,es;q=0.9,en;q=0.8',
}

try:
    GOFILE_MAX_BYTES = max(50, min(4096, int(os.getenv('ZERO_TWO_GOFILE_MAX_MB', '1800')))) * 1024 * 1024
except ValueError:
    GOFILE_MAX_BYTES = 1800 * 1024 * 1024

COMANDOS_OWNER = {'tiostart', 'tiostop', 'tiointerval', 'tioflush', 'tiounblock'}
_owner_env = os.environ.get('TIOANIME_OWNER_IDS', '')
OWNER_IDS = {int(x) for x in _owner_env.split(',') if x.strip().isdigit()}

def _is_owner(user_id: int) -> bool:
    return (not OWNER_IDS) or (user_id in OWNER_IDS)

_client            = None
_bot_token         = None
_loop              = None
_active_notifiers  = {}
_notifier_interval = {}
_episode_queue     = []
_queue_running     = False
_queue_task        = None

SEEN_FILE  = None
STATE_FILE = None

def _create_task(coro):
    """Crea una Task de forma segura tanto si el loop ya está corriendo
    (dentro de un handler async) como si todavía no arrancó (register() se
    llama en main.py antes de app.loop.run_until_complete(...))."""
    loop = _loop
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()
    return loop.create_task(coro)

def _is_queued_item(item: dict) -> bool:
    """Comprueba por identidad si un episodio sigue pendiente en la cola."""
    return any(queued is item for queued in _episode_queue)

def _remove_queued_item(item: dict) -> bool:
    """Retira solo ese objeto, tolerando que /tioflush ya lo haya quitado."""
    for index, queued in enumerate(_episode_queue):
        if queued is item:
            del _episode_queue[index]
            return True
    return False

def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}

def _save_json(path: Path, data: dict) -> None:
    try:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass

def load_seen() -> dict:  return _load_json(SEEN_FILE)
def save_seen(d):         _save_json(SEEN_FILE, d)
def load_state() -> dict: return _load_json(STATE_FILE)
def save_state(d):        _save_json(STATE_FILE, d)

def zero_pad(n) -> str:
    return str(n).zfill(2)

def safe_file(s: str) -> str:
    s = re.sub(r'[/\\:*?"<>|]', '_', s)
    return re.sub(r'\s+', ' ', s).strip()

def build_file_name(titulo: str, ep_num) -> str:
    return f"{zero_pad(ep_num)} {safe_file(titulo)}.mp4"

def _progress_bar(pct: int, width: int = 10) -> str:
    filled = int(width * pct / 100)
    return '▓' * filled + '░' * (width - filled)

async def _get(url: str, **kwargs) -> requests.Response:
    """GET no bloqueante (requests corre en un hilo aparte)."""
    kwargs.setdefault('headers', HEADERS)
    kwargs.setdefault('timeout', 15)
    return await asyncio.to_thread(requests.get, url, **kwargs)

async def _video_meta(video_path: Path, tmp_dir: Path) -> tuple:
    """Devuelve duración, thumbnail JPEG y resolución usando ffprobe/ffmpeg.

    Las propiedades se consultan por separado: algunos contenedores no exponen
    ``format.duration`` cuando se combina con ``-select_streams``. Además, no
    se envían ceros ni ``None`` a Pyrogram, porque eso impide que Telegram
    calcule o acepte correctamente los metadatos.
    """
    import subprocess as _sp

    duration = width = height = 0
    probe = await asyncio.to_thread(
        _sp.run,
        ['ffprobe', '-v', 'error', '-show_entries',
         'format=duration:stream=duration,width,height', '-of', 'json', str(video_path)],
        capture_output=True, text=True, timeout=30
    )
    if probe.returncode != 0:
        logger.warning('[tioanime-notify] ffprobe falló para %s: %s', video_path, (probe.stderr or '').strip()[-500:])
    else:
        try:
            data = json.loads(probe.stdout or '{}')
            stream = next((s for s in data.get('streams', []) if s.get('codec_type', 'video') == 'video'), {})
            width = int(float(stream.get('width') or 0))
            height = int(float(stream.get('height') or 0))
            raw_duration = data.get('format', {}).get('duration') or stream.get('duration') or 0
            duration = max(0, int(round(float(raw_duration))))
        except (ValueError, TypeError, json.JSONDecodeError, AttributeError) as exc:
            logger.warning('[tioanime-notify] Metadatos inválidos en %s: %s', video_path, exc)

    scale = 'scale=320:-2' if width >= height else 'scale=-2:320'
    # Cover HD para la vista previa: Telegram limita la miniatura clásica a
    # 320px, pero el cover de Bot API se muestra en grande y nítido.
    # 1920 con lanczos + enfoque: Telegram reescala el cover al mostrarlo y
    # un frame 720p tal cual se ve blando en pantallas grandes.
    cover_scale = ("scale=1920:-2:flags=lanczos,unsharp=5:5:0.8:5:5:0.0"
                   if width >= height else
                   "scale=-2:1920:flags=lanczos,unsharp=5:5:0.8:5:5:0.0")
    cover_path = tmp_dir / 'cover_hd.jpg'
    thumb_path = tmp_dir / 'thumb.jpg'
    try:
        thumb_path.unlink(missing_ok=True)
    except OSError:
        pass

    mid = max(1, duration // 2) if duration else 1
    thumb = None
    for quality in (5, 10, 16, 23):
        cmd = ['ffmpeg', '-y', '-v', 'error', '-ss', str(mid), '-i', str(video_path),
               '-frames:v', '1', '-vf', scale, '-q:v', str(quality),
               '-f', 'image2', '-pix_fmt', 'yuvj420p', str(thumb_path)]
        result = await asyncio.to_thread(_sp.run, cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and thumb_path.exists() and 0 < thumb_path.stat().st_size <= 200 * 1024:
            thumb = str(thumb_path)
            break
        if result.returncode != 0:
            logger.warning('[tioanime-notify] ffmpeg no generó thumbnail para %s: %s', video_path, (result.stderr or '').strip()[-500:])
    cover = None
    try:
        cover_path.unlink(missing_ok=True)
    except OSError:
        pass
    cmd = ['ffmpeg', '-y', '-v', 'error', '-ss', str(mid), '-i', str(video_path),
           '-frames:v', '1', '-vf', cover_scale, '-q:v', '2',
           '-f', 'image2', '-pix_fmt', 'yuvj420p', str(cover_path)]
    result = await asyncio.to_thread(_sp.run, cmd, capture_output=True, text=True, timeout=30)
    if result.returncode == 0 and cover_path.exists() and cover_path.stat().st_size > 0:
        cover = str(cover_path)
    else:
        logger.warning('[tioanime-notify] ffmpeg no generó cover HD para %s', video_path)
    return duration, thumb, width, height, cover


def _bot_api_send_video_cover(chat_id, file_id, cover_path, caption, duration, width, height):
    """Reenvía el video por Bot API con cover HD reutilizando su file_id.

    Pyrogram (MTProto) no expone el campo cover; Bot API sí. El video ya
    está en servidores de Telegram, así que no se vuelven a subir sus bytes.
    """
    token = _bot_token
    if not token:
        token_file = Path.home() / '.telegram_bot_token'
        token = token_file.read_text(encoding='utf-8').strip() if token_file.exists() else ''
    if not token:
        raise RuntimeError('Sin token para Bot API')
    data = {
        'chat_id': str(chat_id),
        'video': file_id,
        'caption': caption,
        'parse_mode': 'HTML',
        'supports_streaming': 'true',
        # Bot API solo toma el archivo multipart si el campo lo referencia
        # con attach://; sin esto lo ignora en silencio y queda el thumb 320px.
        'cover': 'attach://cover',
    }
    if duration:
        data['duration'] = str(duration)
    if width:
        data['width'] = str(width)
    if height:
        data['height'] = str(height)
    with open(cover_path, 'rb') as cover_file:
        response = requests.post(
            f'https://api.telegram.org/bot{token}/sendVideo',
            data=data,
            files={'cover': ('cover.jpg', cover_file, 'image/jpeg')},
            timeout=60,
        )
    result = response.json()
    if not result.get('ok'):
        raise RuntimeError(f"Bot API rechazó el cover HD: {result.get('description', 'error sin detalle')}")
    # El registro nunca debe tumbar un envío ya hecho: cover llega como
    # lista de tamaños PhotoSize, no como dict.
    try:
        video_info = (result.get('result') or {}).get('video') or {}
        cover_info = video_info.get('cover') or []
        if isinstance(cover_info, list):
            cover_sizes = [c.get('file_size') for c in cover_info if isinstance(c, dict)]
        else:
            cover_sizes = [cover_info.get('file_size')]
        thumb_info = video_info.get('thumbnail') or video_info.get('thumb') or {}
        logger.info(
            '[tioanime-notify] Bot API sendVideo ok=True cover=%s thumb=%s',
            cover_sizes,
            thumb_info.get('file_size') if isinstance(thumb_info, dict) else None,
        )
    except Exception:
        logger.debug('[tioanime-notify] No se pudo registrar la respuesta Bot API', exc_info=True)
    return result


async def _send_episode_video(client, chat_id, video_path, video_kwargs, cover, duration, width, height):
    """Sube el episodio y lo deja con vista previa (cover) en HD.

    Primero sube por Pyrogram sin caption ni notificación; luego Bot API lo
    reenvía con el cover HD y se borra la primera copia. Si Bot API falla,
    la primera copia se queda y solo se le pone el caption final.
    """
    caption = video_kwargs.pop('caption', '')
    if not cover:
        video_kwargs['caption'] = caption
        return await client.send_video(chat_id, str(video_path), **video_kwargs)
    first = await client.send_video(
        chat_id, str(video_path), disable_notification=True, **video_kwargs
    )
    file_id = getattr(getattr(first, 'video', None), 'file_id', None)
    if not file_id:
        await first.edit_caption(caption, parse_mode=enums.ParseMode.HTML)
        return first
    try:
        await asyncio.to_thread(
            _bot_api_send_video_cover, chat_id, file_id, cover, caption, duration, width, height
        )
    except Exception as error:
        logger.warning('[tioanime-notify] Cover HD falló, queda miniatura clásica: %s', error)
        await first.edit_caption(caption, parse_mode=enums.ParseMode.HTML)
        return first
    try:
        await first.delete()
    except Exception as error:
        logger.warning('[tioanime-notify] No se pudo borrar la copia sin cover: %s', error)
    return first


def _format_mib(value: int | float | None, decimals: int = 1) -> str:
    return f"{max(0.0, float(value or 0)) / (1024 ** 2):.{decimals}f} MiB"

def _styled_title(value: str) -> str:
    return ''.join(chr(0x1D5D4 + ord(char) - ord('A')) if 'A' <= char <= 'Z' else char
                   for char in str(value).upper())

def _format_eta(seconds: float | None) -> str:
    if seconds is None:
        return 'calculando…'
    remaining = max(0, int(seconds))
    hours, remainder = divmod(remaining, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f'{hours}h {minutes:02d}m'
    return f'{minutes}m {secs:02d}s'

def _format_quality(height: int | None) -> str:
    height = max(0, int(height or 0))
    if height >= 2160:
        return f'{height}p 4K UHD'
    if height >= 1080:
        return f'{height}p Full HD'
    if height >= 720:
        return f'{height}p HD'
    if height >= 480:
        return f'{height}p SD'
    return f'{height}p' if height else 'No detectada'

def _format_audio(fuente: str, idioma: str) -> tuple[str, str]:
    if fuente == 'latanime':
        if idioma == 'castellano':
            return '🇪🇸', 'Español Castellano'
        return '🇲🇽', 'Español Latino'
    return '🇯🇵', 'Japonés · Sub Español'

def _shorten_title(title: str, max_length: int = 64) -> str:
    title = ' '.join(str(title).split())
    if len(title) <= max_length:
        return title
    raw_prefix = title[:max_length - 1]
    prefix = raw_prefix.rsplit(' ', 1)[0]
    if not prefix or len(prefix) < max_length * 0.6:
        prefix = raw_prefix
    return prefix.rstrip(' ,:;.-') + '…'

def _strip_episode_number(title: str, ep_num=None) -> str:
    title = ' '.join(str(title).split())
    if ep_num is not None:
        try:
            episode_number = str(int(ep_num))
        except (TypeError, ValueError):
            episode_number = str(ep_num).strip()
        if episode_number.isdigit():
            number = re.escape(episode_number)
            title = re.sub(
                rf'(?i)\b(?:episodio|cap[ií]tulo|episode|chapter|ep\.?)\s*[-_#]*0*{number}\b',
                ' ', title,
            )
            trailing_number = re.search(rf'[\s_-]+0*{number}\s*$', title)
            if trailing_number and any(char.isalpha() for char in title[:trailing_number.start()]):
                title = title[:trailing_number.start()]
    return title.strip()

def _strip_audio_language_suffix(title: str, fuente: str, idioma: str) -> str:
    if fuente != 'latanime':
        return title
    if idioma == 'castellano':
        suffix = r'(?:español[\s_-]+)?castellano'
    else:
        suffix = r'(?:español[\s_-]+)?(?:latinoamérica|latino|latina|latam)'
    cleaned = re.sub(rf'(?i)(?:\s+|[_-]){suffix}\s*$', '', title)
    return cleaned.rstrip(' ,:;_-')

def _clean_episode_title(title: str, ep_num, fuente: str, idioma: str) -> str:
    title = _strip_audio_language_suffix(' '.join(str(title).split()), fuente, idioma)
    return _strip_episode_number(title, ep_num)

def _episode_hashtag(title: str, max_length: int = 48, ep_num=None) -> str:
    max_length = max(1, int(max_length))
    title = _strip_episode_number(title, ep_num)

    words = []
    current = []
    for char in title:
        if char.isalnum():
            current.append(char)
        elif current:
            words.append(''.join(current))
            current = []
    if current:
        words.append(''.join(current))

    hashtag = '_'.join(words) or 'Anime'
    if not hashtag[0].isalpha():
        hashtag = f'Anime_{hashtag}'
    return hashtag[:max_length].rstrip('_') or 'Anime'[:max_length]

def _build_video_caption(titulo: str, ep_num, fuente: str, idioma: str) -> str:
    if fuente == 'latanime' and idioma == 'castellano':
        language = 'Español Castellano 🇪🇸'
    elif fuente == 'latanime':
        language = 'Español Latino 🇲🇽'
    else:
        language = 'Sub Español 🇯🇵'
    clean_title = _clean_episode_title(titulo, ep_num, fuente, idioma)
    title = html.escape(_shorten_title(clean_title))
    hashtag = html.escape(_episode_hashtag(clean_title))
    return (
        f'<b>{title} Capítulo {zero_pad(ep_num)} {language}</b>'
        f'\n\n#{hashtag}'
    )

def _build_episode_card(
    titulo: str,
    ep_num,
    fuente: str,
    idioma: str,
    ep_url: str,
    server_label: str,
    quality: str,
    phase: str,
    current: int = 0,
    total: int = 0,
    speed: float | None = None,
    eta: float | None = None,
    elapsed: float | None = None,
    error: str | None = None,
) -> str:
    title = html.escape(_styled_title(_clean_episode_title(titulo, ep_num, fuente, idioma)))
    safe_url = html.escape(str(ep_url), quote=True)
    source_name = 'LatAnime' if fuente == 'latanime' else 'TioAnime'
    flag, audio = _format_audio(fuente, idioma)
    audio_display = f'{audio} {flag}'
    if total > 0:
        percent = min(100.0, max(0.0, current * 100.0 / total))
    else:
        percent = 0.0
    filled = min(13, int(13 * percent / 100))
    bar = '■' * filled + '□' * (13 - filled)

    lines = [
        f'✦ <b>{title}</b>',
        f'╰› <b>Capítulo {zero_pad(ep_num)}</b> · <i>En emisión</i>',
        '',
        '<b>◦ Detalles</b>',
        f'  › <b>Fuente:</b> {source_name}',
        f'  › <b>Audio:</b> {audio_display}',
        f'  › <b>Calidad:</b> {html.escape(quality)}',
        f'  › <b>Servidor:</b> {html.escape(server_label)}',
        '',
        '<b>◦ Enlace</b>',
        f'  › <a href="{safe_url}">{html.escape(str(ep_url))}</a>',
        '',
        '─────────────────────',
    ]

    if phase in {'download', 'upload'}:
        icon, label = ('⏳', 'Descargando...') if phase == 'download' else ('📤', 'Enviando...')
        lines.extend([
            f'{icon} <b>Estado:</b> <i>{label}</i>',
            f' › [{bar}] {percent:.2f}%',
        ])
        size_line = f' › {_format_mib(current)}'
        if total > 0:
            size_line += f' / {_format_mib(total)}'
        if speed is not None and speed > 0:
            size_line += f' · {_format_mib(speed, 2)}/s'
        lines.append(size_line)
        lines.append(f' › ETA: {_format_eta(eta)}')
    elif phase == 'complete':
        lines.extend([
            '✅ <b>Estado:</b> Completado',
            f' › Tiempo total: {_format_eta(elapsed)}',
            f' › Tamaño: {_format_mib(current)}',
        ])
    elif phase == 'error':
        lines.extend([
            '❌ <b>Estado:</b> Error',
            f' › {html.escape(str(error or "No se pudo completar la transferencia."))[:250]}',
        ])
    else:
        lines.extend(['⏳ <b>Estado:</b> <i>Preparando descarga...</i>'])

    return '\n'.join(lines)

def detectar_serv_nombre(url: str) -> str:
    u = url.lower()
    if 'mediafire' in u:  return 'mediafire'
    if 'mega.nz' in u:    return 'mega'
    if 'gofile.io' in u: return 'gofile'
    if 'yourupload' in u: return 'yourupload'
    if 'voe' in u:        return 'voe'
    if 'filemoon' in u:   return 'filemoon'
    if 'mp4upload' in u:  return 'mp4upload'
    if 'streamwish' in u: return 'streamwish'
    if 'streamtape' in u: return 'streamtape'
    if 'dood' in u:       return 'doodstream'
    if 'ok.ru' in u:      return 'okru'
    return 'embed'

async def fetch_latest_episodes() -> list[dict]:
    res = await _get(TIOANIME_URL)
    soup = BeautifulSoup(res.text, 'html.parser')
    lista: list[dict] = []
    ids = set()

    candidatos = soup.select(
        'ul.episodes-list li, .episodes-list li, article.episode, '
        '.episode-item, .anime-item, [class*="episode"], [class*="item"]'
    )

    def _parse(a_tag, contenedor):
        href = a_tag.get('href', '') if a_tag else ''
        if not href:
            return None
        m = re.search(r'/ver/(.+?)[-_](\d+)/?$', href)
        if not m:
            return None
        slug, ep_num = m.group(1), int(m.group(2))
        titulo_el = contenedor.select_one('h3, h2, .title, .anime-title, p') if contenedor else None
        titulo = (titulo_el.get_text(strip=True) if titulo_el else '') \
            or a_tag.get('title', '') or slug.replace('-', ' ')
        titulo = titulo.strip()
        img_el = contenedor.select_one('img') if contenedor else None
        img_src = (img_el.get('src') or img_el.get('data-src') or img_el.get('data-lazy-src') or '') if img_el else ''
        if img_src.startswith('http'):
            img_url = img_src
        elif img_src.startswith('//'):
            img_url = 'https:' + img_src
        elif img_src:
            img_url = TIOANIME_URL + img_src
        else:
            img_url = ''
        ep_url = href if href.startswith('http') else TIOANIME_URL + href
        norm_slug = re.sub(r'-(?:sub|hd|fhd|1080p|720p|480p)$', '', slug, flags=re.IGNORECASE).lower()
        eid = f"{norm_slug}-{ep_num}"
        return {'id': eid, 'slug': norm_slug, 'titulo': titulo, 'epNum': ep_num, 'epUrl': ep_url, 'imgUrl': img_url}

    for el in candidatos:
        a_tag = el.find('a')
        item = _parse(a_tag, el)
        if item and item['id'] not in ids:
            ids.add(item['id'])
            lista.append(item)

    if not lista:
        for a_tag in soup.select('a[href*="/ver/"]'):
            href = a_tag.get('href', '')
            m = re.search(r'/ver/(.+?)[-_](\d+)/?$', href)
            if not m:
                continue
            slug, ep_num = m.group(1), int(m.group(2))
            titulo = (a_tag.get('title') or a_tag.get_text(strip=True) or slug.replace('-', ' ')).strip()
            ep_url = href if href.startswith('http') else TIOANIME_URL + href
            norm_slug = re.sub(r'-(?:sub|hd|fhd|1080p|720p|480p)$', '', slug, flags=re.IGNORECASE).lower()
            eid = f"{norm_slug}-{ep_num}"
            if eid not in ids:
                ids.add(eid)
                lista.append({'id': eid, 'slug': norm_slug, 'titulo': titulo, 'epNum': ep_num, 'epUrl': ep_url, 'imgUrl': ''})

    logger.info(f"[tioanime-notify] {len(lista)} episodios en portada")
    return lista

async def scrape_servidores(ep_url: str) -> list[dict]:
    res = await _get(ep_url, headers={**HEADERS, 'Referer': TIOANIME_URL})
    soup = BeautifulSoup(res.text, 'html.parser')
    srvs: list[dict] = []
    urls_vistos = set()

    m_slug = re.search(r'/ver/(.+)$', ep_url)
    ep_slug = m_slug.group(1).rstrip('/') if m_slug else ''

    def _push(nombre, url, directo):
        if url in urls_vistos:
            return
        urls_vistos.add(url)
        srvs.append({'nombre': nombre, 'url': url, 'directo': directo})

    if ep_slug:
        try:
            api_url = f"{TIOANIME_URL}/api/download?episode={ep_slug}"
            api_res = await _get(api_url, headers={**HEADERS, 'Referer': ep_url, 'X-Requested-With': 'XMLHttpRequest'}, timeout=12)
            data = api_res.json()
            descargas = data if isinstance(data, list) else (data.get('downloads') or data.get('data') or [])
            for d in descargas:
                url = d.get('url') or d.get('link') or d.get('href') or ''
                nombre = (d.get('server') or d.get('name') or d.get('label') or '').lower()
                if not url.startswith('http') or url in urls_vistos:
                    continue
                if 'hqq.tv' in url or 'netu.tv' in url or 'netu.ac' in url:
                    continue
                es_mega = 'mega.nz' in url or 'mega.co.nz' in url
                es_mediafire = 'mediafire.com' in url
                es_yourupload = YourUploadDownloader.is_yourupload_url(url) or 'yourupload' in nombre
                _push('yourupload' if es_yourupload else 'mega' if es_mega else 'mediafire' if es_mediafire else nombre,
                      url, es_mega or es_mediafire)
        except Exception:
            pass

    for a_tag in soup.select('a[href]'):
        href = a_tag.get('href', '')
        if not href.startswith('http') or href in urls_vistos:
            continue
        es_mega = 'mega.nz' in href or 'mega.co.nz' in href
        es_mediafire = 'mediafire.com' in href
        es_yourupload = YourUploadDownloader.is_yourupload_url(href)
        es_otro = 'gofile.io' in href or '1fichier' in href or 'pixeldrain' in href or es_yourupload
        sin_soporte = 'hqq.tv' in href or 'netu.tv' in href
        if sin_soporte or not (es_mega or es_mediafire or es_otro):
            continue
        label = a_tag.get_text(strip=True).lower()
        _push('yourupload' if es_yourupload else 'mega' if es_mega else 'mediafire' if es_mediafire else (label or 'descarga'),
              href, not es_yourupload)

    for script in soup.find_all('script'):
        code = script.string or script.get_text() or ''
        if 'var videos' not in code:
            continue
        m = re.search(r'var\s+videos\s*=\s*(\[\s*\[[\s\S]*?\]\s*\])\s*[;,]?', code)
        if m:
            try:
                for item in json.loads(m.group(1)):
                    if not isinstance(item, list) or not str(item[1]).startswith('http'):
                        continue
                    url = item[1]
                    if url in urls_vistos:
                        continue
                    if 'hqq.tv' in url or 'netu.tv' in url or 'netu.ac' in url:
                        continue
                    es_mega = 'mega.nz' in url or 'mega.co.nz' in url
                    es_mediafire = 'mediafire.com' in url
                    server_label = str(item[0]).lower()
                    es_yourupload = YourUploadDownloader.is_yourupload_url(url) or 'yourupload' in server_label
                    _push('yourupload' if es_yourupload else 'mega' if es_mega else 'mediafire' if es_mediafire else server_label,
                          url, es_mega or es_mediafire)
            except Exception:
                pass
        m_arr = re.search(r'var\s+videos\s*=\s*(\[[\s\S]*?\]);', code)
        if m_arr and not any(not s['directo'] for s in srvs):
            try:
                for item in json.loads(m_arr.group(1)):
                    url = (item or {}).get('url') or (item or {}).get('file') or (item or {}).get('code') or ''
                    nom = ((item or {}).get('title') or (item or {}).get('label') or (item or {}).get('server') or '').lower()
                    if not url.startswith('http') or url in urls_vistos:
                        continue
                    if 'hqq.tv' in url or 'netu.tv' in url or 'netu.ac' in url:
                        continue
                    es_mega = 'mega.nz' in url
                    es_yourupload = YourUploadDownloader.is_yourupload_url(url) or 'yourupload' in nom
                    _push('yourupload' if es_yourupload else 'mega' if es_mega else (nom or url),
                          url, es_mega)
            except Exception:
                pass

    if not srvs:
        for iframe in soup.select('iframe[src]'):
            src = iframe.get('src', '')
            if src.startswith('http'):
                _push('iframe', src, False)

    return srvs

async def fetch_latest_episodes_latanime() -> list[dict]:
    """Extrae las tarjetas de episodios recientes directamente de LatAnime.

    La portada publica los episodios en enlaces ``/ver/...-episodio-N``. Se
    recorren esos enlaces en el orden en que aparecen en el HTML, igual que el
    bloque «Añadidos recientemente» que ve el usuario; no se visitan fichas de
    anime ni se reordena la lista por número de episodio.
    """
    res = await _get(LATANIME_URL + '/')
    res.raise_for_status()
    soup = BeautifulSoup(res.text, 'html.parser')
    lista: list[dict] = []
    ids: set[str] = set()
    dominio = urlparse(LATANIME_URL).netloc

    for a_tag in soup.select('a[href]'):
        ep_url = urljoin(LATANIME_URL + '/', a_tag.get('href', '').strip())
        parsed = urlparse(ep_url)
        if parsed.netloc != dominio or not parsed.path.startswith('/ver/'):
            continue
        match = re.search(r'/ver/(.+?)-episodio-(\d+)/?$', parsed.path, re.I)
        if not match:
            continue
        slug, ep_num_text = match.groups()
        ep_num = int(ep_num_text)
        eid = f'lat-{slug.lower()}-{ep_num}'
        if eid in ids:
            continue

        tarjeta = a_tag.find_parent(['article', 'li', 'div']) or a_tag
        img_el = tarjeta.select_one('img')
        img_src = ''
        if img_el:
            img_src = (img_el.get('data-src') or img_el.get('data-lazy') or
                       img_el.get('data-original') or img_el.get('src') or '').strip()
        img_url = '' if not img_src or img_src.startswith('data:') else urljoin(ep_url, img_src)

        texto = a_tag.get_text(' ', strip=True)
        titulo = re.sub(r'^.*?Episodio\s+\d+\s*[-–—]\s*', '', texto, flags=re.I).strip()
        if not titulo:
            titulo = re.sub(r'\s*[-–—]?\s*(?:capitulo|episodio)\s*\d+.*$', '', texto, flags=re.I).strip()
        titulo = re.sub(r'\s+\d{1,2}\s+[A-Za-zÁÉÍÓÚáéíóú]+\s+\d{4}\s*$', '', titulo).strip()
        titulo = titulo or slug.replace('-', ' ')
        idioma = 'castellano' if re.search(r'castellano|espanol|español', texto + ' ' + parsed.path, re.I) else 'latino'

        ids.add(eid)
        lista.append({'id': eid, 'slug': slug, 'titulo': titulo, 'epNum': ep_num,
                      'epUrl': ep_url, 'imgUrl': img_url, 'fuente': 'latanime',
                      'idioma': idioma})

    logger.info('[tioanime-notify] %s episodios en el orden de «Añadidos recientemente» de LatAnime', len(lista))
    return lista

async def scrape_servidores_latanime(ep_url: str) -> list[dict]:
    res = await _get(ep_url, headers={**HEADERS, 'Referer': LATANIME_URL})
    soup = BeautifulSoup(res.text, 'html.parser')
    srvs: list[dict] = []
    urls_vistos = set()

    for a_tag in soup.select('a[href]'):
        href = a_tag.get('href', '').strip()
        label = a_tag.get_text(' ', strip=True).lower()
        if not href.startswith('http') or href in urls_vistos:
            continue

        es_mega = 'mega.nz' in href
        es_mediafire = 'mediafire.com' in href
        es_yourupload = YourUploadDownloader.is_yourupload_url(href)
        es_gofile = GoFileDownloader.is_gofile_url(href)
        es_otro = es_yourupload or es_gofile or any(d in href for d in ['voe.sx', 'streamtape', 'filemoon', 'mp4upload', 'streamwish',
                                           'dood', 'upstream', 'ok.ru', 'vidhide', 'mixdrop', 'savefiles',
                                           'byse'])
        es_redirector = ('latanime.org' not in href and 'javascript' not in href and '#' not in href
                          and len(href) > 20 and not re.search(r'\.(jpg|png|gif|css|js)$', href))

        urls_vistos.add(href)
        if es_mega or es_mediafire:
            srvs.append({'nombre': 'mega' if es_mega else 'mediafire', 'url': href, 'directo': True})
        elif es_otro:
            nombre = 'yourupload' if es_yourupload else 'gofile' if es_gofile else (label or detectar_serv_nombre(href))
            srvs.append({'nombre': nombre, 'url': href, 'directo': False})
        elif es_redirector:
            srvs.append({'nombre': label or 'redir', 'url': href, 'directo': False, 'esRedirector': True})

    dominios = ['mega.nz', 'mediafire.com', 'yourupload.com', 'gofile.io', 'voe.sx', 'streamtape', 'filemoon', 'mp4upload',
                'streamwish', 'dood', 'ok.ru']
    for r in [s for s in srvs if s.get('esRedirector')]:
        try:
            resp = await asyncio.to_thread(
                requests.get, r['url'], headers={'User-Agent': UA, 'Referer': LATANIME_URL},
                allow_redirects=True, timeout=10
            )
            body = resp.text if isinstance(resp.text, str) else ''
            final_url = resp.url or ''
            url_real = None
            for d in dominios:
                m = re.search(rf'https?://[^"\'\s]*{re.escape(d)}[^"\'\s]*', body)
                if m:
                    url_real = m.group(0).strip()
                    break
            if not url_real and final_url and any(d in final_url for d in dominios):
                url_real = final_url
            idx = next((i for i, s in enumerate(srvs) if s['url'] == r['url']), -1)
            if url_real and idx != -1:
                srvs[idx]['url'] = url_real
                srvs[idx]['nombre'] = detectar_serv_nombre(url_real)
                srvs[idx]['directo'] = 'mega.nz' in url_real or 'mediafire.com' in url_real
                srvs[idx].pop('esRedirector', None)
            elif idx != -1:
                srvs.pop(idx)
        except Exception:
            idx = next((i for i, s in enumerate(srvs) if s['url'] == r['url']), -1)
            if idx != -1:
                srvs.pop(idx)

    for el in soup.select('[data-src], [data-player], [data-url], iframe[src]'):
        raw = (el.get('data-src') or el.get('data-player') or el.get('data-url') or el.get('src') or '').strip()
        embed_url = raw
        try:
            import base64
            decoded = base64.b64decode(raw).decode('utf-8', errors='ignore')
            if decoded.startswith('http'):
                embed_url = decoded
        except Exception:
            pass
        if embed_url.startswith('http') and not any(s['url'] == embed_url for s in srvs):
            srvs.append({'nombre': detectar_serv_nombre(embed_url), 'url': embed_url, 'directo': False})

    return srvs

def ordenar_servidores(srvs: list[dict], fuente: str = 'tioanime') -> list[dict]:
    mega = [s for s in srvs if s['nombre'] == 'mega']
    mediafire = [s for s in srvs if s['nombre'] == 'mediafire']
    yourupload = [s for s in srvs if s['nombre'] == 'yourupload']
    gofile = [s for s in srvs if s['nombre'] == 'gofile']
    voe = [s for s in srvs if s['nombre'] == 'voe']

    if fuente == 'latanime':
        return mediafire + mega + gofile + voe
    return yourupload + voe + mega

async def enviar_episodio(chat_id: int, ep: dict, client) -> None:
    titulo   = ep['titulo']
    ep_num   = ep['epNum']
    ep_url   = ep['epUrl']
    img_url  = ep.get('imgUrl', '')
    fuente   = ep.get('fuente', 'tioanime')
    idioma   = ep.get('idioma', 'latino')
    file_name = build_file_name(titulo, ep_num)

    work_dir = STATE_FILE.parent.parent / 'temp_videos'
    work_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = work_dir / f"tio_{int(time.time() * 1000)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    card_message = None
    started_at = time.monotonic()
    server_label = 'Buscando...'
    quality = 'Detectando...'
    # Telegram puede responder con ``RetryAfter`` al editar demasiado rápido.
    # Dejamos margen sobre el límite observado de 5–6 segundos y serializamos
    # las callbacks porque algunos descargadores reportan progreso en paralelo.
    CARD_EDIT_INTERVAL = 7.0
    last_card_edit = [0.0]
    last_card_text = [None]
    card_edit_lock = asyncio.Lock()

    async def update_card(text: str, force: bool = False) -> None:
        if card_message is None:
            return
        if text == last_card_text[0]:
            return
        async with card_edit_lock:
            now = time.monotonic()
            elapsed = now - last_card_edit[0]
            if not force and elapsed < CARD_EDIT_INTERVAL:
                return
            if force and elapsed < CARD_EDIT_INTERVAL:
                await asyncio.sleep(CARD_EDIT_INTERVAL - elapsed)
            try:
                if getattr(card_message, 'photo', None):
                    await card_message.edit_caption(text, parse_mode=enums.ParseMode.HTML)
                else:
                    await card_message.edit_text(text, parse_mode=enums.ParseMode.HTML)
                last_card_edit[0] = time.monotonic()
                last_card_text[0] = text
            except Exception as error:
                logger.debug('[tioanime-notify] No se pudo actualizar la ficha de progreso: %s', error)

    try:
        caption = _build_episode_card(
            titulo, ep_num, fuente, idioma, ep_url, server_label, quality, 'prepare'
        )
        if img_url:
            try:
                card_message = await client.send_photo(
                    chat_id, img_url, caption=caption, parse_mode=enums.ParseMode.HTML
                )
            except Exception:
                card_message = await client.send_message(
                    chat_id, caption, parse_mode=enums.ParseMode.HTML
                )
        else:
            card_message = await client.send_message(
                chat_id, caption, parse_mode=enums.ParseMode.HTML
            )

        def status_renderer(stage, filename, current, total, meter, speed_override=None):
            snapshot = meter.snapshot(current, total)
            speed = speed_override if speed_override and speed_override > 0 else snapshot['speed']
            remaining = max(0, total - current) if total else 0
            eta = remaining / speed if total and speed and speed > 0 else None
            return _build_episode_card(
                titulo, ep_num, fuente, idioma, ep_url, server_label, quality, 'download',
                current=int(current or 0), total=int(total or 0), speed=speed, eta=eta,
            )

        async def progress_callback(text):
            await update_card(text)

        logger.info(f"[tioanime-notify] Buscando servidores para \"{titulo}\" ep {ep_num}...")
        srvs = (await scrape_servidores_latanime(ep_url)) if fuente == 'latanime' else (await scrape_servidores(ep_url))
        if not srvs:
            raise RuntimeError('No se encontraron servidores')

        await update_card(_build_episode_card(
            titulo, ep_num, fuente, idioma, ep_url, server_label, quality, 'download'
        ), force=True)
        await asyncio.sleep(15)
        orden = ordenar_servidores(srvs, fuente)[:5]
        video_path = None
        loop = asyncio.get_running_loop()

        for srv in orden:
            nombre_servidor = (srv.get('nombre') or 'servidor').upper()
            procesables = ('mediafire', 'mega', 'gofile', 'voe') if fuente == 'latanime' else ('yourupload', 'mega', 'voe')
            if srv['nombre'] not in procesables:
                continue
            server_label = {
                'yourupload': 'YourUpload',
                'mega': 'MEGA',
                'mediafire': 'MediaFire',
                'gofile': 'GoFile',
                'voe': 'VOE',
            }.get(srv['nombre'], nombre_servidor)
            await update_card(_build_episode_card(
                titulo, ep_num, fuente, idioma, ep_url, server_label, quality, 'download'
            ), force=True)
            try:
                logger.info(f"[tioanime-notify] Conectando con [ {nombre_servidor} ]...")
                if srv['nombre'] == 'mega':
                    ok, fpath, err = await MEGADownloader.download(
                        srv['url'], tmp_dir, progress_callback=progress_callback,
                        status_renderer=status_renderer,
                    )
                elif srv['nombre'] == 'mediafire':
                    ok, fpath, err = await MediaFireDownloader.download(
                        srv['url'], tmp_dir, progress_callback=progress_callback,
                        status_renderer=status_renderer,
                    )
                elif srv['nombre'] == 'yourupload':
                    ok, fpath, err = await YourUploadDownloader.download(
                        srv['url'], tmp_dir, file_name, progress_callback=progress_callback,
                        status_renderer=status_renderer,
                    )
                elif srv['nombre'] == 'voe':
                    ok, fpath, err = await VoeDownloader.download(
                        srv['url'], tmp_dir, file_name, progress_callback=progress_callback,
                        status_renderer=status_renderer,
                    )
                else:
                    share = await asyncio.to_thread(GoFileDownloader.list_shared_files, srv['url'])
                    video_exts = {'.mp4', '.mkv', '.avi', '.mov', '.webm'}
                    entry = next((item for item in share['files']
                                  if Path(item.get('name', '')).suffix.lower() in video_exts), None)
                    if entry is None:
                        raise ValueError('GoFile no contiene un archivo de video compatible.')
                    gofile_name = GoFileDownloader._safe_filename(entry.get('name'), str(entry.get('id') or 'episode'))
                    gofile_meter = TransferProgress()
                    last_gofile_update = [0.0]

                    def gofile_progress(current, total):
                        now = time.monotonic()
                        if now - last_gofile_update[0] < 2.5 and (total <= 0 or current < total):
                            return
                        last_gofile_update[0] = now
                        snapshot = gofile_meter.snapshot(current, total)
                        speed = snapshot['speed']
                        eta = ((total - current) / speed
                               if total and speed and speed > 0 else None)
                        text = _build_episode_card(
                            titulo, ep_num, fuente, idioma, ep_url, server_label,
                            quality, 'download', current=current, total=total,
                            speed=speed, eta=eta,
                        )
                        future = asyncio.run_coroutine_threadsafe(update_card(text), loop)
                        try:
                            future.result(timeout=15)
                        except Exception as error:
                            logger.debug('[tioanime-notify] No se pudo publicar progreso GoFile: %s', error)

                    fpath, _ = await asyncio.to_thread(
                        GoFileDownloader.download_file,
                        entry,
                        tmp_dir / gofile_name,
                        GOFILE_MAX_BYTES,
                        gofile_progress,
                        share.get('content_id', ''),
                    )
                    file_name = gofile_name
                    ok, err = True, None

                if ok and fpath:
                    video_path = fpath
                    break
                else:
                    logger.info(f"[tioanime-notify] [ {nombre_servidor} ] falló: {err}")
            except Exception as e:
                logger.info(f"[tioanime-notify] [ {nombre_servidor} ] falló: {e}")

            for f in tmp_dir.glob('*'):
                if f.name != 'cover.jpg':
                    try:
                        f.unlink()
                    except Exception:
                        pass

        if not video_path:
            raise RuntimeError('Todos los servidores fallaron')

        size_bytes = video_path.stat().st_size
        size_mb = size_bytes / 1024 / 1024
        logger.info(f"[tioanime-notify] Descarga completa: {file_name} ({size_mb:.1f} MB) — subiendo a Telegram...")
        video_exts = {'.mp4', '.mkv', '.avi', '.mov', '.webm'}
        if video_path.suffix.lower() in video_exts:
            duration, thumb, width, height, cover = await _video_meta(video_path, tmp_dir)
            quality = _format_quality(height)
            upload_meter = TransferProgress()
            last_upload_update = [0.0]

            async def upload_progress(current, total):
                now = time.monotonic()
                snapshot = upload_meter.snapshot(current, total)
                percent = snapshot['percent']
                if (percent is not None and percent < 100
                        and now - last_upload_update[0] < 2.5):
                    return
                last_upload_update[0] = now
                speed = snapshot['speed']
                eta = ((total - current) / speed
                       if total and speed and speed > 0 else None)
                await update_card(_build_episode_card(
                    titulo, ep_num, fuente, idioma, ep_url, server_label,
                    quality, 'upload', current=current, total=total,
                    speed=speed, eta=eta,
                ))

            await update_card(_build_episode_card(
                titulo, ep_num, fuente, idioma, ep_url, server_label,
                quality, 'upload', current=0, total=size_bytes,
            ), force=True)
            final_caption = _build_video_caption(titulo, ep_num, fuente, idioma)
            video_kwargs = {
                'caption': final_caption,
                'parse_mode': enums.ParseMode.HTML,
                'supports_streaming': True,
                'file_name': file_name,
                'progress': upload_progress,
            }
            if duration > 0:
                video_kwargs['duration'] = duration
            if thumb:
                video_kwargs['thumb'] = thumb
            if width > 0:
                video_kwargs['width'] = width
            if height > 0:
                video_kwargs['height'] = height
            await _send_episode_video(
                client, chat_id, video_path, video_kwargs,
                cover, duration, width, height,
            )
        else:
            quality = _format_quality(0)
            upload_meter = TransferProgress()

            async def upload_progress(current, total):
                snapshot = upload_meter.snapshot(current, total)
                speed = snapshot['speed']
                eta = ((total - current) / speed
                       if total and speed and speed > 0 else None)
                await update_card(_build_episode_card(
                    titulo, ep_num, fuente, idioma, ep_url, server_label,
                    quality, 'upload', current=current, total=total,
                    speed=speed, eta=eta,
                ))

            await update_card(_build_episode_card(
                titulo, ep_num, fuente, idioma, ep_url, server_label,
                quality, 'upload', current=0, total=size_bytes,
            ), force=True)
            final_caption = _build_video_caption(titulo, ep_num, fuente, idioma)
            await client.send_document(
                chat_id, str(video_path), caption=final_caption,
                parse_mode=enums.ParseMode.HTML, file_name=file_name,
                progress=upload_progress,
            )

        await update_card(_build_episode_card(
            titulo, ep_num, fuente, idioma, ep_url, server_label,
            quality, 'complete', current=size_bytes,
            elapsed=time.monotonic() - started_at,
        ), force=True)
        logger.info(f"[tioanime-notify] Enviado: {file_name}")

    except Exception as error:
        try:
            await update_card(_build_episode_card(
                titulo, ep_num, fuente, idioma, ep_url, server_label,
                quality, 'error', error=error,
            ), force=True)
        except Exception:
            pass
        raise

    finally:
        try:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass

async def procesar_cola() -> None:
    global _queue_running, _queue_task
    if _queue_running or not _episode_queue:
        return
    _queue_running = True
    current_task = asyncio.current_task()
    _queue_task = current_task

    try:
        while _episode_queue:
            item = _episode_queue[0]
            chat_id, ep = item['chat_id'], item['ep']
            intentos, exito = 0, False

            while intentos < MAX_REINTENTOS and not exito:
                if not _is_queued_item(item):
                    break
                intentos += 1
                client = _client
                if not client:
                    await asyncio.sleep(ESPERA_REINTENTO)
                    continue
                try:
                    await enviar_episodio(chat_id, ep, client)
                    exito = True
                    _remove_queued_item(item)
                except Exception as err:
                    if not _is_queued_item(item):
                        break
                    msg = str(err).lower()
                    es_conexion = any(s in msg for s in [
                        'connection closed', 'stream errored', 'timed out', 'econnreset',
                        'socket hang up', 'precondition required'])
                    if es_conexion and intentos < MAX_REINTENTOS:
                        await asyncio.sleep(ESPERA_REINTENTO * intentos)
                    elif es_conexion:
                        if _remove_queued_item(item):
                            _episode_queue.append(item)
                        await asyncio.sleep(ESPERA_REQUEUE)
                        break
                    else:
                        _remove_queued_item(item)
                        try:
                            if _client:
                                await _client.send_message(
                                    chat_id,
                                    f"❌ Error enviando <b>{ep['titulo']}</b> ep <b>{zero_pad(ep['epNum'])}</b>:\n{err}",
                                    parse_mode=enums.ParseMode.HTML
                                )
                        except Exception:
                            pass
            if _episode_queue:
                await asyncio.sleep(QUEUE_DELAY)
    finally:
        if _queue_task is current_task:
            _queue_task = None
            _queue_running = False

async def check_nuevos_episodios(chat_id: int, client) -> None:
    lista = []
    try:
        lista += await fetch_latest_episodes()
    except Exception:
        pass
    try:
        lista += await fetch_latest_episodes_latanime()
    except Exception:
        pass
    if not lista:
        return

    seen = load_seen()
    vistos_chat = seen.setdefault(str(chat_id), [])
    nuevos = [e for e in lista if e['id'] not in vistos_chat]
    if not nuevos:
        return

    for e in nuevos:
        vistos_chat.append(e['id'])
    if len(vistos_chat) > 500:
        seen[str(chat_id)] = vistos_chat[-500:]
    save_seen(seen)

    if len(nuevos) > 1:
        try:
            texto = f"📋 <b>{len(nuevos)} episodios nuevos detectados</b>\n\n" + \
                "\n".join(f"{i + 1}. <b>{e['titulo']}</b> — Ep {zero_pad(e['epNum'])}" for i, e in enumerate(nuevos)) + \
                "\n\n⏳ <i>Se enviarán de uno en uno...</i>"
            await client.send_message(chat_id, texto, parse_mode=enums.ParseMode.HTML)
        except Exception:
            pass

    for e in nuevos:
        _episode_queue.append({'chat_id': chat_id, 'ep': e})
    _create_task(procesar_cola())

async def _notifier_loop(chat_id: int, interval_min: int) -> None:
    try:
        while True:
            await asyncio.sleep(interval_min * 60)
            client = _client
            if not client:
                continue
            try:
                await check_nuevos_episodios(chat_id, client)
            except Exception:
                pass
    except asyncio.CancelledError:
        pass

def iniciar_notificador(chat_id: int, client, interval_min: int = CHECK_INTERVAL_DEFAULT) -> bool:
    """Inicia o actualiza el notificador y devuelve si ya estaba activo."""
    global _client
    if client:
        _client = client
    ya_activo = chat_id in _active_notifiers
    prev_interval = _notifier_interval.get(chat_id)
    prev = _active_notifiers.get(chat_id)
    if prev and prev_interval == interval_min and not prev.done():
        return True
    if prev:
        prev.cancel()
    _active_notifiers[chat_id] = _create_task(_notifier_loop(chat_id, interval_min))
    _notifier_interval[chat_id] = interval_min

    state = load_state()
    anterior = state.get(str(chat_id), {})
    state[str(chat_id)] = {
        'intervalMin': interval_min,
        'startedAt': anterior.get('startedAt', int(time.time() * 1000)),
    }
    save_state(state)
    return ya_activo

def detener_notificador(chat_id: int) -> None:
    task = _active_notifiers.pop(chat_id, None)
    _notifier_interval.pop(chat_id, None)
    if task:
        task.cancel()
    state = load_state()
    state.pop(str(chat_id), None)
    save_state(state)

def restaurar_notificadores(client) -> None:
    global _client
    if client:
        _client = client
    state = load_state()
    for chat_id_str, cfg in state.items():
        chat_id = int(chat_id_str)
        if chat_id not in _active_notifiers:
            iniciar_notificador(chat_id, client, cfg.get('intervalMin', CHECK_INTERVAL_DEFAULT))

def register(app, work_dir: Path, bot_token: str | None = None):
    """Registra los comandos tio*/lat* en el bot. work_dir es el mismo Path que
    usan otros handlers de Zero Two (ver main.py)."""
    global SEEN_FILE, STATE_FILE, _client, _loop, _bot_token
    _client = app
    _bot_token = bot_token
    _loop = getattr(app, 'loop', None)

    db_dir = Path(work_dir) / 'database'
    db_dir.mkdir(parents=True, exist_ok=True)
    SEEN_FILE = db_dir / 'tioanime_seen.json'
    STATE_FILE = db_dir / 'tioanime_state.json'

    @app.on_message(filters.all, group=-1)
    async def _tio_bootstrap(client, message: Message):
        try:
            restaurar_notificadores(client)
        except Exception as e:
            logger.error(f"[tioanime-notify] Error restaurando notificadores: {e}")

    async def _guard_owner(message: Message, command: str) -> bool:
        if command not in COMANDOS_OWNER or not OWNER_IDS:
            return True
        sender = getattr(message, "from_user", None)
        if sender and _is_owner(sender.id):
            return True
        await message.reply_text("⛔ Solo el <b>owner</b> puede usar este comando.", parse_mode=enums.ParseMode.HTML)
        return False

    command_filter_tiostart = filters.command("tiostart")
    command_filter_tiostop = filters.command("tiostop")
    channel_filter_tiostart = filters.channel & filters.command("tiostart")
    channel_filter_tiostop = filters.channel & filters.command("tiostop")

    @app.on_message(command_filter_tiostart)
    @app.on_message(channel_filter_tiostart)
    async def tiostart_cmd(client, message: Message):
        if not await _guard_owner(message, 'tiostart'):
            return
        args = message.text.split(maxsplit=1)
        if len(args) > 1:
            try:
                interval_min = int(args[1].strip())
            except ValueError:
                await message.reply_text("❌ El intervalo debe ser un número entre <b>5</b> y <b>60</b> minutos.", parse_mode=enums.ParseMode.HTML)
                return
            if not 5 <= interval_min <= 60:
                await message.reply_text("❌ El intervalo permitido es de <b>5</b> a <b>60</b> minutos.", parse_mode=enums.ParseMode.HTML)
                return
        else:
            interval_min = CHECK_INTERVAL_DEFAULT
        intervalo_anterior = _notifier_interval.get(message.chat.id)
        ya_activo = iniciar_notificador(message.chat.id, client, interval_min)
        if ya_activo and intervalo_anterior != interval_min:
            accion = 'actualizado'
        elif ya_activo:
            accion = 'ya estaba activo'
        else:
            accion = 'activado'
        await message.reply_text(
            f"✅ <b>Notificador TioAnime + LatAnime {accion}</b>\n\n"
            f"╭━━━━━━〔 📡 〕━━━━━━\n"
            f"┃ ⏱️ Intervalo: <b>{interval_min} min</b>\n"
            f"┃ 🇯🇵 TioAnime — Sub japonés\n"
            f"┃ 🇲🇽🇪🇸 LatAnime — Latino / Castellano\n"
            f"┃ 💬 Chat registrado\n"
            f"╰━━━━━━━━━━━━━━━━━━\n\n"
            f"<i>Usa /tiostop para detener.</i>",
            parse_mode=enums.ParseMode.HTML
        )
        try:
            if ya_activo:
                return
            tio = await fetch_latest_episodes()
            lat = await fetch_latest_episodes_latanime()
            lista = tio + lat
            seen = load_seen()
            vistos = seen.setdefault(str(message.chat.id), [])
            for e in lista:
                if e['id'] not in vistos:
                    vistos.append(e['id'])
            if len(vistos) > 500:
                seen[str(message.chat.id)] = vistos[-500:]
            save_seen(seen)
            await message.reply_text(
                f"📋 <b>{len(tio)}</b> ep TioAnime + <b>{len(lat)}</b> ep LatAnime registrados como base.\n"
                f"<i>Solo los nuevos se enviarán.</i>",
                parse_mode=enums.ParseMode.HTML
            )
        except Exception:
            pass

    @app.on_message(command_filter_tiostop)
    @app.on_message(channel_filter_tiostop)
    async def tiostop_cmd(client, message: Message):
        if not await _guard_owner(message, 'tiostop'):
            return
        activo = message.chat.id in _active_notifiers
        pendientes_antes = sum(1 for item in _episode_queue if item['chat_id'] == message.chat.id)
        if activo:
            detener_notificador(message.chat.id)
        _episode_queue[:] = [item for item in _episode_queue if item['chat_id'] != message.chat.id]
        if not activo and pendientes_antes == 0:
            await message.reply_text("ℹ️ El notificador ya estaba detenido y no había episodios pendientes.")
            return
        await message.reply_text(
            f"🛑 <b>Notificador detenido.</b>\n"
            f"🗑️ Episodios pendientes cancelados: <b>{pendientes_antes}</b>\n"
            f"<i>Usa /tiostart para reactivar.</i>", parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command('tiostatus'))
    async def tiostatus_cmd(client, message: Message):
        activo = message.chat.id in _active_notifiers
        interval_min = _notifier_interval.get(message.chat.id)
        cola = [i for i in _episode_queue if i['chat_id'] == message.chat.id]
        vistos = len(load_seen().get(str(message.chat.id), []))
        txt = "📡 <b>Estado TioAnime</b>\n\n"
        txt += f"✅ <b>Activo</b> — cada {interval_min} min\n" if activo else "🔴 <b>Inactivo</b>\n"
        txt += f"📋 Cola: <b>{len(cola)}</b> pendiente(s)\n"
        txt += f"🔵 Procesando: <b>{'Sí' if _queue_running else 'No'}</b>\n"
        txt += f"👁️ Vistos: <b>{vistos}</b>"
        if cola:
            txt += "\n\n<b>En cola:</b>\n" + "\n".join(
                f"  {n + 1}. {i['ep']['titulo']} ep {zero_pad(i['ep']['epNum'])}" for n, i in enumerate(cola[:5])
            )
        await message.reply_text(txt, parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command('tioqueue'))
    async def tioqueue_cmd(client, message: Message):
        if not _episode_queue:
            await message.reply_text("✅ Cola vacía.")
            return
        txt = f"📋 <b>Cola ({len(_episode_queue)}):</b>\n\n" + "\n".join(
            f"{n + 1}. <b>{i['ep']['titulo']}</b> ep {zero_pad(i['ep']['epNum'])} "
            f"[{'este chat' if i['chat_id'] == message.chat.id else 'otro chat'}]"
            for n, i in enumerate(_episode_queue)
        )
        await message.reply_text(txt, parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command('tioflush'))
    async def tioflush_cmd(client, message: Message):
        if not await _guard_owner(message, 'tioflush'):
            return
        antes = len(_episode_queue)
        _episode_queue[:] = [i for i in _episode_queue if i['chat_id'] != message.chat.id]
        await message.reply_text(f"🗑️ <b>{antes - len(_episode_queue)}</b> episodio(s) eliminado(s).", parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command('tiounblock'))
    async def tiounblock_cmd(client, message: Message):
        if not await _guard_owner(message, 'tiounblock'):
            return
        estaba = _queue_running
        if estaba:
            await message.reply_text(
                "ℹ️ La cola ya está procesando. No iniciaré otro procesador en paralelo."
            )
        elif _episode_queue:
            await message.reply_text(
                "🔓 Cola reanudada.\n"
                f"▶️ Reanudando {len(_episode_queue)} episodio(s)...",
                parse_mode=enums.ParseMode.HTML
            )
            _create_task(procesar_cola())
        else:
            await message.reply_text(
                "🔓 Cola desbloqueada.\nℹ️ No hay episodios pendientes.",
                parse_mode=enums.ParseMode.HTML
            )

    @app.on_message(filters.command('tiocheck'))
    async def tiocheck_cmd(client, message: Message):
        await message.reply_text("🔍 Chequeando TioAnime...")
        try:
            await check_nuevos_episodios(message.chat.id, client)
            if not any(i['chat_id'] == message.chat.id for i in _episode_queue):
                await message.reply_text("✅ Sin episodios nuevos.")
        except Exception as e:
            await message.reply_text(f"❌ Error: {e}")

    @app.on_message(filters.command('tiointerval'))
    async def tiointerval_cmd(client, message: Message):
        if not await _guard_owner(message, 'tiointerval'):
            return
        args = message.text.split(maxsplit=1)
        try:
            mn = int(args[1].strip()) if len(args) > 1 else None
        except ValueError:
            mn = None
        if mn is None or not (5 <= mn <= 60):
            await message.reply_text("❌ Número entre <b>5</b> y <b>60</b>.\nEj: <code>/tiointerval 15</code>", parse_mode=enums.ParseMode.HTML)
            return
        if message.chat.id not in _active_notifiers:
            await message.reply_text("⚠️ Usa <b>/tiostart</b> primero.", parse_mode=enums.ParseMode.HTML)
            return
        iniciar_notificador(message.chat.id, client, mn)
        await message.reply_text(f"⏱️ Intervalo actualizado a <b>{mn} minutos</b>.", parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command('tioexample'))
    async def tioexample_cmd(client, message: Message):
        args = message.text.split(maxsplit=1)
        try:
            cantidad = min(max(int(args[1].strip()), 1), 10) if len(args) > 1 else 1
        except ValueError:
            cantidad = 1
        await message.reply_text(f"🔍 Obteniendo los <b>{cantidad}</b> episodio(s) más reciente(s) de <b>TioAnime</b>...", parse_mode=enums.ParseMode.HTML)
        try:
            lista = await fetch_latest_episodes()
            if not lista:
                await message.reply_text("❌ Sin episodios de TioAnime disponibles. Intenta más tarde.")
                return
        except Exception as e:
            await message.reply_text(f"❌ Error: {e}")
            return

        seleccion = lista[:cantidad]
        if len(seleccion) > 1:
            txt = f"📋 <b>{len(seleccion)} episodios seleccionados (TioAnime):</b>\n\n" + \
                "\n".join(f"{i + 1}. <b>{e['titulo']}</b> — Ep {zero_pad(e['epNum'])}" for i, e in enumerate(seleccion)) + \
                "\n\n⏳ <i>Se enviarán de uno en uno...</i>"
            await message.reply_text(txt, parse_mode=enums.ParseMode.HTML)

        for e in seleccion:
            _episode_queue.append({'chat_id': message.chat.id, 'ep': e})
        _create_task(procesar_cola())

    @app.on_message(filters.command('latexample'))
    async def latexample_cmd(client, message: Message):
        args = message.text.split(maxsplit=1)
        try:
            cantidad = min(max(int(args[1].strip()), 1), 10) if len(args) > 1 else 1
        except ValueError:
            cantidad = 1
        await message.reply_text(f"🔍 Obteniendo los primeros <b>{cantidad}</b> episodios mostrados por <b>LatAnime</b>...", parse_mode=enums.ParseMode.HTML)
        try:
            lista = await fetch_latest_episodes_latanime()
            if not lista:
                await message.reply_text("❌ Sin episodios de LatAnime disponibles. Intenta más tarde.")
                return
        except Exception as e:
            await message.reply_text(f"❌ Error: {e}")
            return

        seleccion = lista[:cantidad]
        if len(seleccion) > 1:
            txt = f"📋 <b>Primeros {len(seleccion)} elementos de LatAnime:</b>\n\n" + \
                "\n".join(f"{i + 1}. <b>{e['titulo']}</b> — Ep {zero_pad(e['epNum'])}" for i, e in enumerate(seleccion)) + \
                "\n\n⏳ <i>Se enviarán de uno en uno...</i>"
            await message.reply_text(txt, parse_mode=enums.ParseMode.HTML)

        for e in seleccion:
            _episode_queue.append({'chat_id': message.chat.id, 'ep': e})
        _create_task(procesar_cola())

    logger.info("[tioanime-notify] Handler registrado (comandos tio*/latexample)")
