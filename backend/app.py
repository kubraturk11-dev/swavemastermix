"""
Sensywave API

Çalıştırma (geliştirme):
    uvicorn app:app --reload --port 8000
Sonra tarayıcıda: http://localhost:8000
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import mixer

BASE = Path(__file__).resolve().parent
FRONTEND = BASE.parent / "frontend"
JOBS = Path(os.environ.get("SENSYWAVE_JOBS", tempfile.gettempdir())) / "sensywave_jobs"
JOBS.mkdir(parents=True, exist_ok=True)

MAX_MB = int(os.environ.get("SENSYWAVE_MAX_MB", "80"))
KEEP_MINUTES = int(os.environ.get("SENSYWAVE_KEEP_MINUTES", "60"))
ALLOWED = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".aif", ".aiff"}

app = FastAPI(title="Sensywave AI Mix & Master")


def cleanup_old_jobs():
    limit = time.time() - KEEP_MINUTES * 60
    for d in JOBS.iterdir():
        if d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)


async def save_upload(up: UploadFile, dest: Path) -> Path:
    ext = Path(up.filename or "").suffix.lower()
    if ext not in ALLOWED:
        raise HTTPException(400, f"Desteklenmeyen dosya türü: {ext or 'bilinmiyor'}. WAV, MP3, FLAC, M4A yükleyin.")
    path = dest.with_suffix(ext)
    size = 0
    with open(path, "wb") as f:
        while chunk := await up.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_MB * 1024 * 1024:
                raise HTTPException(413, f"Dosya {MAX_MB} MB sınırını aşıyor.")
            f.write(chunk)
    return path


@app.get("/api/presets")
def presets():
    return {"presets": mixer.PRESETS, "defaults": mixer.settings_from(None).__dict__}


@app.post("/api/mix")
async def mix(
    vocal: UploadFile = File(...),
    beat: UploadFile = File(...),
    preset: str = Form("pop"),
    target_lufs: float = Form(-14.0),
    vocal_offset_db: float | None = Form(None),
    reverb: float | None = Form(None),
    delay: float | None = Form(None),
    presence_db: float | None = Form(None),
    air_db: float | None = Form(None),
    deess: float | None = Form(None),
    duck_db: float | None = Form(None),
    bpm: float | None = Form(None),
    vocal_offset_ms: float | None = Form(None),
):
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex[:12]
    job = JOBS / job_id
    job.mkdir()

    try:
        vpath = await save_upload(vocal, job / "in_vocal")
        bpath = await save_upload(beat, job / "in_beat")

        s = mixer.settings_from(
            preset,
            target_lufs=max(-20.0, min(-7.0, target_lufs)),
            vocal_offset_db=vocal_offset_db, reverb=reverb, delay=delay,
            presence_db=presence_db, air_db=air_db, deess=deess, duck_db=duck_db,
            bpm=bpm if bpm and 40 <= bpm <= 220 else None,
            vocal_offset_ms=vocal_offset_ms,
        )
        # Ses işleme CPU-yoğun: sunucunun diğer isteklere cevap verebilmesi için ayrı thread'de
        result = await run_in_threadpool(mixer.mix_and_master, str(vpath), str(bpath), s)

        await run_in_threadpool(mixer.save_wav, str(job / "sensywave_master.wav"), result["final"])
        await run_in_threadpool(mixer.save_mp3, str(job / "sensywave_master.mp3"), result["final"])
        await run_in_threadpool(mixer.save_mp3, str(job / "before.mp3"), result["before"], "192k")
        vpath.unlink(missing_ok=True)
        bpath.unlink(missing_ok=True)
    except HTTPException:
        shutil.rmtree(job, ignore_errors=True)
        raise
    except ValueError as e:  # okunamayan / çok kısa dosya
        shutil.rmtree(job, ignore_errors=True)
        raise HTTPException(422, str(e))
    except Exception:
        shutil.rmtree(job, ignore_errors=True)
        raise HTTPException(500, "Ses işlenirken beklenmeyen bir hata oluştu.")

    base = f"/api/files/{job_id}"
    return {
        "id": job_id,
        "stats": result["stats"],
        "files": {
            "before": f"{base}/before.mp3",
            "mp3": f"{base}/sensywave_master.mp3",
            "wav": f"{base}/sensywave_master.wav",
        },
    }


@app.get("/api/files/{job_id}/{name}")
def get_file(job_id: str, name: str):
    if not job_id.isalnum() or name not in {"before.mp3", "sensywave_master.mp3", "sensywave_master.wav"}:
        raise HTTPException(404)
    path = JOBS / job_id / name
    if not path.exists():
        raise HTTPException(404, "Dosya bulunamadı ya da süresi doldu.")
    media = "audio/wav" if name.endswith(".wav") else "audio/mpeg"
    return FileResponse(path, media_type=media, filename=name)


# Site (frontend/index.html) aynı sunucudan servis edilir
app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="site")
