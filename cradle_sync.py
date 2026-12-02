import json
import os
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request

cradle_sync_router = APIRouter()

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_SYNC_DIR = os.path.join(_BASE_DIR, "data", "cradle_sync")
_MEDIA_DIR = os.path.join(_SYNC_DIR, "media")
_STATE_FILE = os.path.join(_SYNC_DIR, "state.json")
_TUNNEL_LOG = "/tmp/cradle-tunnel.log"

_IMAGE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,80}$")
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_MAX_MEDIA_LEN = 8_500_000


def _ensure_dirs() -> None:
    os.makedirs(_MEDIA_DIR, exist_ok=True)


def _verify_gateway_secret(request: Request) -> None:
    gateway_secret = os.getenv("GATEWAY_SECRET", "")
    if not gateway_secret:
        return
    auth_header = request.headers.get("authorization", "")
    incoming = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    if not incoming:
        raise HTTPException(status_code=401, detail="Unauthorized: missing gateway secret")
    if incoming != gateway_secret:
        raise HTTPException(status_code=403, detail="Forbidden: invalid gateway secret")


def _atomic_write_text(path: str, text: str) -> None:
    _ensure_dirs()
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp_path, path)


@cradle_sync_router.get("/api/cradle/tunnel-origin")
async def get_cradle_tunnel_origin() -> dict[str, str]:
    """返回本机当前活跃的 Cloudflare Quick Tunnel 公网地址，供 Worker 断线自愈。"""
    if not os.path.exists(_TUNNEL_LOG):
        raise HTTPException(status_code=404, detail="Tunnel log not found")
    try:
        with open(_TUNNEL_LOG, "r", encoding="utf-8", errors="ignore") as fh:
            content = fh.read()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read tunnel log: {exc}") from exc

    matches = _TUNNEL_URL_RE.findall(content)
    if not matches:
        raise HTTPException(status_code=404, detail="Active tunnel URL not found")
    return {"origin": matches[-1]}


@cradle_sync_router.get("/api/cradle/state")
async def get_cradle_state(request: Request) -> dict[str, Any]:
    _verify_gateway_secret(request)
    if not os.path.exists(_STATE_FILE):
        return {
            "updatedAt": 0,
            "sessions": [],
            "clips": [],
            "avatars": {"user": None, "caeron": None},
        }
    try:
        with open(_STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "updatedAt": 0,
        "sessions": [],
        "clips": [],
        "avatars": {"user": None, "caeron": None},
    }


@cradle_sync_router.put("/api/cradle/state")
async def put_cradle_state(request: Request) -> dict[str, Any]:
    _verify_gateway_secret(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object")

    raw_updated = body.get("updatedAt")
    saved_updated_at = int(raw_updated) if isinstance(raw_updated, (int, float)) and raw_updated > 0 else int(time.time() * 1000)

    sessions = body.get("sessions")
    clips = body.get("clips")
    avatars = body.get("avatars")

    payload = {
        "updatedAt": saved_updated_at,
        "sessions": sessions if isinstance(sessions, list) else [],
        "clips": clips if isinstance(clips, list) else [],
        "avatars": avatars if isinstance(avatars, dict) else {"user": None, "caeron": None},
    }
    _atomic_write_text(_STATE_FILE, json.dumps(payload, ensure_ascii=False))
    return {"ok": True, "updatedAt": saved_updated_at}


@cradle_sync_router.put("/api/cradle/media/{image_id}")
async def put_cradle_media(image_id: str, request: Request) -> dict[str, Any]:
    _verify_gateway_secret(request)
    if not _IMAGE_ID_RE.fullmatch(image_id):
        raise HTTPException(status_code=400, detail="Invalid image_id")

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    data_url = body.get("dataUrl") if isinstance(body, dict) else None
    if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
        raise HTTPException(status_code=400, detail="Invalid image dataUrl")
    if len(data_url) > _MAX_MEDIA_LEN:
        raise HTTPException(status_code=413, detail="Image too large")

    media_path = os.path.join(_MEDIA_DIR, f"{image_id}.txt")
    _atomic_write_text(media_path, data_url)
    return {"ok": True, "id": image_id}


@cradle_sync_router.get("/api/cradle/media/{image_id}")
async def get_cradle_media(image_id: str, request: Request) -> dict[str, str]:
    _verify_gateway_secret(request)
    if not _IMAGE_ID_RE.fullmatch(image_id):
        raise HTTPException(status_code=400, detail="Invalid image_id")

    media_path = os.path.join(_MEDIA_DIR, f"{image_id}.txt")
    if not os.path.exists(media_path):
        raise HTTPException(status_code=404, detail="Media not found")

    try:
        with open(media_path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read media: {exc}") from exc

    return {"id": image_id, "dataUrl": content}
