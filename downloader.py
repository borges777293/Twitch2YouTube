
import os
import re
import sys
import time
import math
import shutil
import logging
import json
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp
from yt_dlp.utils import download_range_func

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# CONFIGURACION
# ============================================================

ACTION = os.getenv("ACTION", "").strip().lower()
VIDEO_URL = os.getenv("VIDEO_URL", "").strip()
QUALITY = os.getenv("QUALITY", "720").strip()
MODE = os.getenv("MODE", "full").strip().lower()
START_SECONDS = os.getenv("START_SECONDS", "").strip()
END_SECONDS = os.getenv("END_SECONDS", "").strip()
MAX_PART_GB = os.getenv("MAX_PART_GB", "6").strip()

CHAT_ID = os.getenv("CHAT_ID", "").strip()
CALLBACK_URL = os.getenv("CALLBACK_URL", "").strip()
CALLBACK_SECRET = os.getenv("APPS_SCRIPT_SECRET", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "borges777293/Twitch2YouTube").strip()
GITHUB_REF = os.getenv("GITHUB_REF_NAME", "main").strip() or "main"
QUEUE_JSON = os.getenv("QUEUE_JSON", "").strip()
VIDEOS_JSON = os.getenv("VIDEOS_JSON", "").strip()
PART_NUMBER = int(os.getenv("PART_NUMBER", "1") or "1")

YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
YOUTUBE_REFRESH_TOKEN = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()

GIB = 1024 ** 3
WORK_DIR = Path(os.getenv("RUNNER_TEMP", "/tmp")) / "twitch2youtube"
WORK_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

last_progress_time = 0
last_progress_percent = -1

class PartTooLarge(RuntimeError):
    pass


# ============================================================
# VALIDACIONES Y UTILIDADES
# ============================================================

def validate_environment():
    if ACTION not in ("estimate", "transfer"):
        raise ValueError("Operacion no valida.")

    if not VIDEO_URL:
        raise ValueError("No se recibio la URL del VOD.")

    parsed = urlparse(VIDEO_URL)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ("www.twitch.tv", "twitch.tv")
        or not re.search(r"/videos/\d+", parsed.path)
    ):
        raise ValueError("Debes enviar un enlace https de un VOD de Twitch.")

    if not CHAT_ID:
        raise ValueError("No se recibio el identificador del chat.")

    if not CALLBACK_SECRET:
        raise ValueError("Falta APPS_SCRIPT_SECRET.")

    callback_url = urlparse(CALLBACK_URL)
    if (
        callback_url.scheme != "https"
        or callback_url.hostname != "script.google.com"
        or not callback_url.path.startswith("/macros/s/")
        or not callback_url.path.endswith("/exec")
    ):
        raise ValueError("La URL de callback de Apps Script no es valida.")

    if ACTION == "transfer":
        if QUALITY not in ("720", "1080"):
            raise ValueError("La calidad debe ser 720 o 1080.")

        if MODE not in ("full", "segment"):
            raise ValueError("La modalidad debe ser full o segment.")

        try:
            part_gb = float(MAX_PART_GB)
        except ValueError:
            raise ValueError("MAX_PART_GB debe ser un numero.")

        if not 0.5 <= part_gb <= 15:
            raise ValueError("El objetivo por parte debe estar entre 0.5 y 15 GB.")

        if MODE == "segment":
            start = parse_seconds(START_SECONDS)
            end = parse_seconds(END_SECONDS)
            if start < 0 or end <= start:
                raise ValueError("El intervalo del segmento no es valido.")


def parse_seconds(value):
    text = str(value or "").strip()
    if not text:
        raise ValueError("Falta una hora de inicio o final.")

    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)

    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("Usa HH:MM:SS o MM:SS para indicar el tiempo.")

    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        raise ValueError("El tiempo contiene caracteres no validos.")

    if any(number < 0 for number in numbers):
        raise ValueError("El tiempo no puede ser negativo.")

    if len(numbers) == 2:
        minutes, seconds = numbers
        if seconds >= 60:
            raise ValueError("Los segundos deben ser menores que 60.")
        return minutes * 60 + seconds

    hours, minutes, seconds = numbers
    if minutes >= 60 or seconds >= 60:
        raise ValueError("Minutos y segundos deben ser menores que 60.")
    return hours * 3600 + minutes * 60 + seconds


def timestamp(seconds):
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_size(size):
    if size is None:
        return "No disponible"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return "No disponible"


# ============================================================
# COMUNICACION CON APPS SCRIPT
# ============================================================

def callback(event_type, **data):
    payload = {
        "secret": CALLBACK_SECRET,
        "type": event_type,
        "action": ACTION,
        "chat_id": CHAT_ID,
        "video_url": VIDEO_URL,
        **data
    }

    for attempt in range(3):
        try:
            response = requests.post(CALLBACK_URL, json=payload, timeout=40)
            response.raise_for_status()
            logging.info("Callback enviado: %s", event_type)
            return True
        except Exception as exc:
            logging.warning("Callback fallido (%s/3): %s", attempt + 1, exc)
            time.sleep(2 * (attempt + 1))

    logging.error("No se pudo enviar callback: %s", event_type)
    return False


def report_progress(stage, percent, message, part_number=None, total_parts=None):
    global last_progress_time, last_progress_percent

    percent = max(0, min(100, int(percent)))
    now = time.time()

    if (
        percent == last_progress_percent
        and now - last_progress_time < 12
    ):
        return

    if (
        percent != 100
        and percent - last_progress_percent < 3
        and now - last_progress_time < 8
    ):
        return

    last_progress_percent = percent
    last_progress_time = now

    if part_number is not None and total_parts is not None:
        message = f"Archivo {part_number} de {total_parts} · {message}"

    callback(
        "progress",
        stage=stage,
        percent=percent,
        message=message,
        part_number=part_number,
        total_parts=total_parts
    )


# ============================================================
# INFORMACION DEL VOD Y ESTIMACIONES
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
        raise RuntimeError("Twitch no devolvio informacion del VOD.")
    if info.get("_type") == "playlist":
        raise RuntimeError("Solo se admiten VOD individuales.")
    return info


def format_height(fmt):
    height = fmt.get("height")
    if height:
        return int(height)
    match = re.search(r"x(\d+)", str(fmt.get("resolution", "")))
    return int(match.group(1)) if match else 0


def combined_formats(info, max_height):
    candidates = []
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            continue
        if fmt.get("acodec") in (None, "none"):
            continue
        height = format_height(fmt)
        if height and height <= max_height:
            candidates.append(fmt)

    candidates.sort(
        key=lambda item: (
            format_height(item),
            float(item.get("tbr") or 0)
        ),
        reverse=True
    )
    return candidates


def selected_format(info, max_height):
    candidates = combined_formats(info, max_height)
    if candidates:
        return candidates[0]

    # Algunos extractores no exponen por separado todos los codecs.
    fallback = []
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            continue
        height = format_height(fmt)
        if height and height <= max_height:
            fallback.append(fmt)

    fallback.sort(
        key=lambda item: (
            format_height(item),
            float(item.get("tbr") or 0)
        ),
        reverse=True
    )
    return fallback[0] if fallback else None


def estimate_size(fmt, duration):
    if not fmt:
        return None

    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return int(size)

    bitrate = fmt.get("tbr")
    if bitrate and duration:
        return int(float(bitrate) * 1000 * duration / 8)

    return None


def estimate_video(info):
    duration = int(info.get("duration") or 0)
    fmt720 = selected_format(info, 720)
    fmt1080 = selected_format(info, 1080)
    size720 = estimate_size(fmt720, duration)
    size1080 = estimate_size(fmt1080, duration)

    return {
        "title": info.get("title") or "Video de Twitch",
        "duration": duration,
        "size_720": format_size(size720),
        "size_1080": format_size(size1080),
        "size_720_bytes": size720,
        "size_1080_bytes": size1080,
        "available_720": fmt720 is not None,
        "available_1080": fmt1080 is not None,
    }


def run_estimate():
    info = get_video_info()
    result = estimate_video(info)

    logging.info("VOD: %s", result["title"])
    logging.info("720p estimado: %s", result["size_720"])
    logging.info("1080p estimado: %s", result["size_1080"])

    callback(
        "estimate_result",
        title=result["title"],
        duration=result["duration"],
        size_720=result["size_720"],
        size_1080=result["size_1080"],
        size_720_bytes=result["size_720_bytes"],
        size_1080_bytes=result["size_1080_bytes"],
        available_720=result["available_720"],
        available_1080=result["available_1080"],
        estimated=True
    )


# ============================================================
# PLANIFICACION DE PARTES
# ============================================================

def make_intervals(info):
    duration = float(info.get("duration") or 0)
    if duration <= 0:
        raise RuntimeError("Twitch no informo la duracion del VOD.")

    if MODE == "segment":
        start = parse_seconds(START_SECONDS)
        end = parse_seconds(END_SECONDS)
        if end > duration:
            raise ValueError(
                f"El final indicado ({timestamp(end)}) supera la duracion "
                f"del VOD ({timestamp(duration)})."
            )
        return [(start, end)]

    fmt = selected_format(info, int(QUALITY))
    if not fmt:
        raise RuntimeError(f"No hay formato disponible de hasta {QUALITY}p.")

    estimated_total = estimate_size(fmt, duration)
    target_bytes = float(MAX_PART_GB) * GIB * 0.82

    if estimated_total and estimated_total > target_bytes:
        part_duration = duration * target_bytes / estimated_total
    else:
        part_duration = duration

    # Evita partes demasiado pequenas por estimaciones de bitrate anomalas.
    part_duration = max(60.0, min(duration, part_duration))

    intervals = []
    start = 0.0
    while start < duration:
        end = min(duration, start + part_duration)
        intervals.append((start, end))
        start = end

    return intervals


# ============================================================
# DESCARGA DE UN INTERVALO
# ============================================================

def download_interval(info, start, end, part_number, total_parts):
    global last_progress_time, last_progress_percent

    free_space = shutil.disk_usage(WORK_DIR).free
    reserve = int(1.0 * GIB)
    if free_space < reserve + 300 * 1024 ** 2:
        raise RuntimeError(
            "No queda espacio suficiente en el runner para descargar otra parte."
        )

    part_dir = WORK_DIR / f"part_{part_number:03d}"
    part_dir.mkdir(parents=True, exist_ok=True)

    output_template = str(part_dir / "video.%(ext)s")

    def progress_hook(data):
        if data.get("status") == "downloading":
            downloaded = int(data.get("downloaded_bytes") or 0)
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            percent = downloaded * 100 / total if total else 0
            report_progress(
                "download",
                percent,
                f"Descargando {timestamp(start)}–{timestamp(end)}: {percent:.1f}%",
                part_number,
                total_parts
            )
        elif data.get("status") == "finished":
            report_progress(
                "download_finished",
                100,
                "Descarga terminada; preparando el archivo.",
                part_number,
                total_parts
            )

    # "best" selecciona un formato combinado cuando Twitch lo ofrece,
    # evitando generar deliberadamente archivos sin pista de audio.
    format_selector = f"best[height<={QUALITY}]/best"

    options = {
        "format": format_selector,
        "outtmpl": output_template,
        "paths": {"home": str(part_dir), "temp": str(part_dir)},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 10,
        "fragment_retries": 10,
        "continuedl": False,
        "overwrites": True,
        "progress_hooks": [progress_hook],
        "merge_output_format": "mp4",
        "download_ranges": download_range_func(None, [(start, end)]),
        "force_keyframes_at_cuts": True,
    }

    logging.info(
        "Descargando parte %s/%s: %s - %s",
        part_number, total_parts, timestamp(start), timestamp(end)
    )

    last_progress_time = 0
    last_progress_percent = -1

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([VIDEO_URL])

    candidates = [
        path for path in part_dir.iterdir()
        if path.is_file() and path.suffix.lower() in (
            ".mp4", ".mkv", ".webm", ".mov"
        )
    ]
    if not candidates:
        raise RuntimeError(
            f"No se genero el archivo de la parte {part_number}. "
            "Revisa si Twitch permite descargar ese intervalo."
        )

    video_file = max(candidates, key=lambda path: path.stat().st_size)
    actual_size = video_file.stat().st_size

    if actual_size <= 0:
        raise RuntimeError(f"La parte {part_number} esta vacia.")

    max_bytes = float(MAX_PART_GB) * GIB
    if actual_size > max_bytes:
        raise PartTooLarge(
            f"La parte ocupa {actual_size / GIB:.2f} GB; se dividira en dos."
        )

    return video_file, part_dir, actual_size


# ============================================================
# YOUTUBE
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


def upload_to_youtube(video_file, title, description, part_number, total_parts):
    global last_progress_time, last_progress_percent

    youtube = create_youtube_client()
    safe_title = (title or "Video de Twitch").strip()

    if total_parts > 1:
        safe_title = f"{safe_title} - Parte {part_number}/{total_parts}"
    elif MODE == "segment":
        safe_title = f"{safe_title} - {timestamp(parse_seconds(START_SECONDS))}"

    safe_title = safe_title[:100]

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

    response = None
    last_progress_time = 0
    last_progress_percent = -1

    while response is None:
        status, response = request.next_chunk(num_retries=5)
        if status:
            percent = int(status.progress() * 100)
            report_progress(
                "upload",
                percent,
                f"Subiendo a YouTube: {percent}%",
                part_number,
                total_parts
            )

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube no devolvio el identificador del video.")

    report_progress(
        "upload",
        100,
        "Subida terminada.",
        part_number,
        total_parts
    )
    return video_id


# ============================================================
# TRANSFERENCIA SECUENCIAL: DESCARGAR, SUBIR Y BORRAR
# ============================================================

def dispatch_next(queue, videos, next_part_number, title):
    if not GITHUB_TOKEN:
        raise RuntimeError("Falta el token interno de GitHub Actions para continuar la siguiente parte.")

    payload = {
        "ref": GITHUB_REF,
        "inputs": {
            "action": "transfer",
            "video_url": VIDEO_URL,
            "quality": QUALITY,
            "chat_id": CHAT_ID,
            "callback_url": CALLBACK_URL,
            "mode": MODE,
            "start_seconds": START_SECONDS if MODE == "segment" else "",
            "end_seconds": END_SECONDS if MODE == "segment" else "",
            "max_part_gb": MAX_PART_GB,
            "queue_json": json.dumps(queue, separators=(",", ":")),
            "videos_json": json.dumps(videos, separators=(",", ":")),
            "part_number": str(next_part_number)
        }
    }

    url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/actions/workflows/download.yml/dispatches"
    response = requests.post(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "X-GitHub-Api-Version": "2022-11-28"
        },
        json=payload,
        timeout=40
    )
    if response.status_code not in (201, 204):
        raise RuntimeError(
            f"No se pudo iniciar la siguiente parte en GitHub Actions "
            f"(HTTP {response.status_code}): {response.text[:800]}"
        )
    logging.info("Siguiente ejecución iniciada para la parte %s.", next_part_number)


def finish_transfer(title, videos, total_uploaded_bytes):
    links = "\n".join(
        f"Parte {item['part_number']}: {item['youtube_url']}"
        for item in videos
    )
    final_message = (
        f"Transferencia completada. {len(videos)} archivo(s) subido(s) "
        "como privado(s).\n\n" + links
    )
    callback(
        "finished",
        title=title,
        quality=QUALITY,
        mode=MODE,
        size_bytes=total_uploaded_bytes,
        file_size=total_uploaded_bytes,
        youtube_video_id=videos[0]["video_id"] if videos else "",
        youtube_url=videos[0]["youtube_url"] if videos else "",
        videos=videos,
        privacy="private",
        message=final_message
    )
    logging.info("Transferencia finalizada: %s archivo(s).", len(videos))


def run_transfer():
    logging.info("Consultando el VOD...")
    info = get_video_info()
    title = info.get("title") or "Video de Twitch"

    if QUEUE_JSON:
        try:
            queue = [(float(item[0]), float(item[1])) for item in json.loads(QUEUE_JSON)]
            videos = json.loads(VIDEOS_JSON) if VIDEOS_JSON else []
            if not isinstance(videos, list):
                raise ValueError("El historial de videos no es una lista.")
        except Exception as exc:
            raise RuntimeError(f"No se pudo recuperar el estado de la transferencia: {exc}")
    else:
        queue = list(make_intervals(info))
        videos = []

    if not queue:
        finish_transfer(title, videos, sum(int(item.get("size_bytes", 0)) for item in videos))
        return

    # Una ejecución de Actions procesa una sola parte. Si el tamaño real
    # supera el objetivo, divide el intervalo y vuelve a intentar aquí.
    minimum_part_seconds = 60
    start, end = queue.pop(0)
    part_number = max(1, PART_NUMBER)
    while True:
        total_parts = len(videos) + 1 + len(queue)
        report_progress(
            "starting", 0,
            f"Preparando archivo {part_number} de al menos {total_parts}.",
            part_number, total_parts
        )

        part_dir = WORK_DIR / f"part_{part_number:03d}"
        try:
            video_file, part_dir, actual_size = download_interval(
                info, start, end, part_number, total_parts
            )
            break
        except PartTooLarge:
            shutil.rmtree(part_dir, ignore_errors=True)
            midpoint = (start + end) / 2
            if end - start <= minimum_part_seconds:
                raise RuntimeError(
                    "Una parte supera el objetivo incluso con una duración "
                    "mínima de 60 segundos. Reduce MAX_PART_GB."
                )
            # Mantiene el orden cronológico: primera mitad y luego segunda.
            queue.insert(0, [midpoint, end])
            start, end = start, midpoint
            logging.warning(
                "Intervalo demasiado grande; se subdivide en %s-%s y %s-%s.",
                timestamp(start), timestamp(midpoint),
                timestamp(midpoint), timestamp(queue[0][1])
            )
            continue

    total_parts = len(videos) + 1 + len(queue)
    description = (
        "Video transferido desde Twitch.\n\n"
        f"VOD original: {VIDEO_URL}\n"
        f"Intervalo: {timestamp(start)} - {timestamp(end)}\n"
        f"Archivo procesado: {part_number}\n"
        "Subido automáticamente como video privado."
    )

    report_progress(
        "upload", 0, "Preparando subida a YouTube.",
        part_number, total_parts
    )
    video_id = upload_to_youtube(
        video_file, title, description, part_number, total_parts
    )
    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    videos.append({
        "title": title,
        "youtube_url": youtube_url,
        "video_id": video_id,
        "size_bytes": actual_size,
        "start_seconds": int(start),
        "end_seconds": int(end),
        "part_number": part_number,
        "total_parts": total_parts
    })

    # Solo borrar después de que YouTube confirme la subida.
    shutil.rmtree(part_dir, ignore_errors=True)
    logging.info("Archivo %s subido y eliminado: %s", part_number, youtube_url)

    if queue:
        callback(
            "progress",
            stage="queued",
            percent=100,
            message=f"Archivo {part_number} de al menos {part_number + len(queue)} subido. Preparando el siguiente.",
            part_number=part_number,
            total_parts=part_number + len(queue)
        )
        dispatch_next(
            queue,
            videos,
            part_number + 1,
            title
        )
    else:
        total_uploaded_bytes = sum(int(item.get("size_bytes", 0)) for item in videos)
        finish_transfer(title, videos, total_uploaded_bytes)


# ============================================================
# INICIO
# ============================================================

def main():
    try:
        validate_environment()

        if ACTION == "estimate":
            run_estimate()
        else:
            run_transfer()

    except Exception as exc:
        logging.exception("La operacion ha fallado.")
        callback("error", message=str(exc)[:1500])
        sys.exit(1)


if __name__ == "__main__":
    main()
