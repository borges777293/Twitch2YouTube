
import os
import re
import sys
import time
import shutil
import logging
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# CONFIGURACIÓN
# ============================================================

ACTION = os.getenv("ACTION", "").strip().lower()
VIDEO_URL = os.getenv("VIDEO_URL", "").strip()
QUALITY = os.getenv("QUALITY", "720").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
CALLBACK_URL = os.getenv("CALLBACK_URL", "").strip()
CALLBACK_SECRET = os.getenv("APPS_SCRIPT_SECRET", "").strip()

YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
YOUTUBE_REFRESH_TOKEN = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()

WORK_DIR = Path(os.getenv("RUNNER_TEMP", "/tmp")) / "twitch2youtube"
WORK_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

last_progress_time = 0
last_progress_percent = -1


# ============================================================
# VALIDACIONES
# ============================================================

def validate_environment():
    if ACTION not in ("estimate", "transfer"):
        raise ValueError("Operación no válida.")

    if not VIDEO_URL:
        raise ValueError("No se recibió la URL del vídeo.")

    parsed = urlparse(VIDEO_URL)

    if parsed.scheme != "https" or parsed.hostname not in (
        "www.twitch.tv",
        "twitch.tv"
    ):
        raise ValueError("La URL no pertenece a Twitch.")

    if not re.search(r"/videos/\d+", parsed.path):
        raise ValueError("Debes enviar el enlace de un VOD de Twitch.")

    if not CHAT_ID:
        raise ValueError("No se recibió el identificador del chat.")

    if not CALLBACK_SECRET:
        raise ValueError("Falta la clave de comunicación con Apps Script.")

    callback = urlparse(CALLBACK_URL)

    if (
        callback.scheme != "https"
        or callback.hostname != "script.google.com"
        or not callback.path.startswith("/macros/s/")
        or not callback.path.endswith("/exec")
    ):
        raise ValueError("La dirección de callback de Apps Script no es válida.")

    if ACTION == "transfer":
        if QUALITY not in ("720", "1080"):
            raise ValueError("Calidad no válida.")

        if not all((
            YOUTUBE_CLIENT_ID,
            YOUTUBE_CLIENT_SECRET,
            YOUTUBE_REFRESH_TOKEN
        )):
            raise ValueError("Faltan las credenciales de YouTube.")


# ============================================================
# COMUNICACIÓN CON APPS SCRIPT
# ============================================================

def callback(event_type, **data):
    payload = {
        "secret": CALLBACK_SECRET,
        "type": event_type,
        "action": ACTION,
        "chat_id": CHAT_ID,
        **data
    }

    for attempt in range(3):
        try:
            response = requests.post(
                CALLBACK_URL,
                json=payload,
                timeout=40
            )
            response.raise_for_status()
            logging.info("Callback enviado: %s", event_type)
            return True

        except Exception as exc:
            logging.warning(
                "Error enviando callback (%s/3): %s",
                attempt + 1,
                exc
            )
            time.sleep(2 * (attempt + 1))

    logging.error("No se pudo comunicar el evento %s.", event_type)
    return False


def report_progress(stage, percent, message):
    global last_progress_time, last_progress_percent

    percent = max(0, min(100, int(percent)))
    now = time.time()

    if (
        percent == last_progress_percent
        and now - last_progress_time < 15
    ):
        return

    if (
        percent != 100
        and percent - last_progress_percent < 5
        and now - last_progress_time < 15
    ):
        return

    last_progress_percent = percent
    last_progress_time = now

    callback(
        "progress",
        stage=stage,
        percent=percent,
        message=message
    )


# ============================================================
# INFORMACIÓN Y ESTIMACIÓN DEL VÍDEO
# ============================================================

def get_video_info():
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(VIDEO_URL, download=False)

    if not info:
        raise RuntimeError("Twitch no devolvió información del vídeo.")

    if info.get("_type") == "playlist":
        raise RuntimeError("Solo se admiten vídeos individuales.")

    return info


def get_format_height(fmt):
    height = fmt.get("height")

    if height:
        return int(height)

    resolution = str(fmt.get("resolution", ""))
    match = re.search(r"x(\d+)", resolution)

    if match:
        return int(match.group(1))

    format_id = str(fmt.get("format_id", ""))
    match = re.search(r"(\d{3,4})p", format_id)

    if match:
        return int(match.group(1))

    return 0


def estimate_format_size(fmt, duration):
    size = fmt.get("filesize") or fmt.get("filesize_approx")

    if size:
        return int(size)

    bitrate = fmt.get("tbr")

    if bitrate and duration:
        # tbr está expresado en kbit/s.
        return int(float(bitrate) * 1000 * duration / 8)

    return None


def select_format(info, maximum_height):
    formats = info.get("formats") or []

    video_formats = []

    for fmt in formats:
        if fmt.get("vcodec") == "none":
            continue

        height = get_format_height(fmt)

        if height and height <= maximum_height:
            video_formats.append(fmt)

    if not video_formats:
        return None

    video_formats.sort(
        key=lambda item: (
            get_format_height(item),
            item.get("tbr") or 0
        ),
        reverse=True
    )

    return video_formats[0]


def format_size(size):
    if size is None:
        return "No disponible"

    value = float(size)

    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024

    return "No disponible"


def estimate_video(info):
    duration = info.get("duration") or 0

    fmt720 = select_format(info, 720)
    fmt1080 = select_format(info, 1080)

    size720 = (
        estimate_format_size(fmt720, duration)
        if fmt720 else None
    )

    size1080 = (
        estimate_format_size(fmt1080, duration)
        if fmt1080 else None
    )

    return {
        "title": info.get("title") or "Vídeo de Twitch",
        "duration": int(duration),
        "size_720": format_size(size720),
        "size_1080": format_size(size1080),
        "bytes_720": size720,
        "bytes_1080": size1080,
        "available_720": fmt720 is not None,
        "available_1080": fmt1080 is not None,
    }


def run_estimate():
    logging.info("Consultando información del VOD...")

    info = get_video_info()
    result = estimate_video(info)

    logging.info("Título: %s", result["title"])
    logging.info("Estimación 720p: %s", result["size_720"])
    logging.info("Estimación 1080p: %s", result["size_1080"])

    callback(
        "estimate_result",
        video_url=VIDEO_URL,
        title=result["title"],
        duration=result["duration"],
        size_720=result["size_720"],
        size_1080=result["size_1080"],
        available_720=result["available_720"],
        available_1080=result["available_1080"]
    )


# ============================================================
# DESCARGA
# ============================================================

def download_video(info):
    global last_progress_time, last_progress_percent

    last_progress_time = 0
    last_progress_percent = -1

    selected_format = select_format(info, int(QUALITY))

    if not selected_format:
        raise RuntimeError(
            f"Twitch no ofrece un formato de vídeo de hasta {QUALITY}p."
        )

    format_id = selected_format.get("format_id")

    if not format_id:
        raise RuntimeError("No se pudo identificar el formato seleccionado.")

    estimated_size = estimate_format_size(
        selected_format,
        info.get("duration") or 0
    )

    free_space = shutil.disk_usage(WORK_DIR).free
    reserve = 1024 ** 3

    if estimated_size and estimated_size + reserve > free_space:
        raise RuntimeError(
            "No hay suficiente espacio disponible en GitHub Actions "
            "para descargar el vídeo con seguridad."
        )

    output_template = str(WORK_DIR / "twitch_video.%(ext)s")

    def download_hook(data):
        if data.get("status") == "downloading":
            downloaded = data.get("downloaded_bytes", 0)
            total = (
                data.get("total_bytes")
                or data.get("total_bytes_estimate")
            )

            if total:
                percent = downloaded * 100 / total

                report_progress(
                    "download",
                    percent,
                    f"Descargando: {percent:.1f}%"
                )

        elif data.get("status") == "finished":
            report_progress(
                "download",
                100,
                "Descarga terminada. Preparando el archivo."
            )

    options = {
        "format": format_id,
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 10,
        "fragment_retries": 10,
        "continuedl": True,
        "overwrites": True,
        "progress_hooks": [download_hook],
        "merge_output_format": "mp4",
    }

    logging.info("Descargando en calidad seleccionada: %sp", QUALITY)

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([VIDEO_URL])

    candidates = [
        path for path in WORK_DIR.iterdir()
        if path.is_file()
    ]

    if not candidates:
        raise RuntimeError("La descarga terminó sin producir ningún archivo.")

    video_file = max(candidates, key=lambda path: path.stat().st_size)

    actual_size = video_file.stat().st_size
    free_after_download = shutil.disk_usage(WORK_DIR).free

    logging.info(
        "Archivo descargado: %s (%.2f GB)",
        video_file.name,
        actual_size / (1024 ** 3)
    )

    if actual_size <= 0:
        raise RuntimeError("El archivo descargado está vacío.")

    if free_after_download < 200 * 1024 ** 2:
        raise RuntimeError(
            "Queda demasiado poco espacio libre para continuar."
        )

    return video_file


# ============================================================
# AUTENTICACIÓN Y SUBIDA A YOUTUBE
# ============================================================

def create_youtube_client():
    credentials = Credentials(
        token=None,
        refresh_token=YOUTUBE_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YOUTUBE_CLIENT_ID,
        client_secret=YOUTUBE_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload"]
    )

    return build(
        "youtube",
        "v3",
        credentials=credentials,
        cache_discovery=False
    )


def upload_to_youtube(video_file, title, description):
    global last_progress_time, last_progress_percent

    last_progress_time = 0
    last_progress_percent = -1

    youtube = create_youtube_client()

    safe_title = (title or "Vídeo de Twitch").strip()[:100]

    body = {
        "snippet": {
            "title": safe_title,
            "description": description[:5000],
            "categoryId": "20",
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": False,
        }
    }

    media = MediaFileUpload(
        str(video_file),
        mimetype="video/mp4",
        chunksize=8 * 1024 * 1024,
        resumable=True
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media
    )

    logging.info("Iniciando subida privada a YouTube...")

    response = None

    while response is None:
        status, response = request.next_chunk(num_retries=5)

        if status:
            percent = int(status.progress() * 100)

            report_progress(
                "upload",
                percent,
                f"Subiendo a YouTube: {percent}%"
            )

    video_id = response.get("id")

    if not video_id:
        raise RuntimeError("YouTube no devolvió el identificador del vídeo.")

    report_progress(
        "upload",
        100,
        "Subida terminada."
    )

    return video_id


# ============================================================
# TRANSFERENCIA COMPLETA
# ============================================================

def run_transfer():
    logging.info("Consultando el VOD antes de descargar...")
    info = get_video_info()

    title = info.get("title") or "Vídeo de Twitch"

    report_progress(
        "download",
        0,
        "Preparando la descarga."
    )

    video_file = download_video(info)

    report_progress(
        "upload",
        0,
        "Preparando la subida a YouTube."
    )

    description = (
        "Vídeo transferido desde Twitch.\n\n"
        f"VOD original: {VIDEO_URL}\n"
        "Subido automáticamente como vídeo privado."
    )

    video_id = upload_to_youtube(
        video_file,
        title,
        description
    )

    youtube_url = f"https://www.youtube.com/watch?v={video_id}"

    callback(
        "finished",
        title=title,
        youtube_url=youtube_url,
        video_id=video_id,
        quality=QUALITY,
        size_bytes=video_file.stat().st_size
    )

    logging.info("Transferencia completada: %s", youtube_url)


# ============================================================
# PROGRAMA PRINCIPAL
# ============================================================

def main():
    try:
        validate_environment()

        if ACTION == "estimate":
            run_estimate()

        elif ACTION == "transfer":
            run_transfer()

    except Exception as exc:
        logging.exception("La operación ha fallado.")

        try:
            callback(
                "error",
                message=str(exc)[:1500]
            )
        except Exception:
            logging.exception("Tampoco se pudo enviar el callback de error.")

        sys.exit(1)


if __name__ == "__main__":
    main()
