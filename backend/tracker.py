"""Subject tracking keyframes.

Task-based routing consistent with the hybrid AI setup: the vision-capable
free-tier models we already have (Gemini Flash, then Groq's Llama-4 Scout)
look at sampled frames and locate the main subject; when no key is configured
or the vision call fails, the on-device OpenCV tracker (faces + motion) takes
over. Both paths return the same keyframe format, so preview and export
follow the subject identically regardless of which tracker produced them.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import List, Optional, Tuple

import httpx

from models import AppSettings, Project

GEMINI_VISION_MODEL = "gemini-2.5-flash"
GROQ_VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"
SAMPLE_COUNT = 10
MAX_FRAME_W = 384

_TRACK_PROMPT = (
    "You are a video reframing assistant. The images are frames sampled in time "
    "order from one video clip. For each frame, estimate the horizontal center "
    "(0 = left edge, 1 = right edge) of the MAIN subject a viewer watches — a "
    "speaker, a person reacting, or the focal action. Respond with ONLY a JSON "
    'object like {"x": [0.5, ...]} containing exactly one number per frame, in order.'
)


def _sample_frames(video_path: Path, clip_start: float, clip_end: float) -> List[Tuple[float, bytes]]:
    """Return (clip-relative time, JPEG bytes) for evenly spaced frames."""
    try:
        import cv2
    except ImportError:
        return []
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        capture.release()
        return []
    try:
        duration = max(0.0, clip_end - clip_start)
        if duration <= 0:
            return []
        frames: List[Tuple[float, bytes]] = []
        for index in range(SAMPLE_COUNT):
            relative_time = duration * index / max(1, SAMPLE_COUNT - 1)
            capture.set(cv2.CAP_PROP_POS_MSEC, (clip_start + relative_time) * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            height, width = frame.shape[:2]
            if width > MAX_FRAME_W:
                frame = cv2.resize(frame, (MAX_FRAME_W, max(1, int(height * MAX_FRAME_W / width))))
            ok_jpg, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            if ok_jpg:
                frames.append((float(relative_time), buffer.tobytes()))
        return frames
    finally:
        capture.release()


def _parse_x_values(raw: str, expected: int) -> Optional[List[float]]:
    """Parse the model's {"x": [...]} response into clamped floats."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    values = None
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            values = data.get("x")
        elif isinstance(data, list):
            values = data
    except Exception:
        match = re.search(r"\[[^\[\]]*\]", cleaned)
        if match:
            try:
                values = json.loads(match.group(0))
            except Exception:
                values = None
    if not isinstance(values, list):
        return None
    floats: List[float] = []
    for value in values:
        try:
            floats.append(max(0.0, min(1.0, float(value))))
        except (TypeError, ValueError):
            continue
    if len(floats) < 3:
        return None
    return floats[:expected]


def _gemini_track(api_key: str, frames: List[Tuple[float, bytes]]) -> Optional[List[float]]:
    parts: List[dict] = [{"text": _TRACK_PROMPT}]
    for _relative_time, jpeg in frames:
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(jpeg).decode("ascii"),
            }
        })
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_VISION_MODEL}:generateContent"
    resp = httpx.post(
        url,
        params={"key": api_key},
        json={
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        },
        timeout=60.0,
    )
    resp.raise_for_status()
    raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    return _parse_x_values(raw, len(frames))


def _groq_track(api_key: str, frames: List[Tuple[float, bytes]]) -> Optional[List[float]]:
    content: List[dict] = [{"type": "text", "text": _TRACK_PROMPT}]
    for _relative_time, jpeg in frames:
        b64 = base64.b64encode(jpeg).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    resp = httpx.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": GROQ_VISION_MODEL, "temperature": 0.1, "messages": [{"role": "user", "content": content}]},
        timeout=60.0,
    )
    resp.raise_for_status()
    raw = resp.json()["choices"][0]["message"]["content"]
    return _parse_x_values(raw, len(frames))


def _to_keyframes(
    frames: List[Tuple[float, bytes]], xs: List[float], src_w: int, crop_w: int
) -> List[Tuple[float, float]]:
    """Convert subject centers (0..1 of source width) to (t, crop-x-pixels) keyframes."""
    count = min(len(frames), len(xs))
    if count == 0:
        return []
    max_x = max(1.0, float(src_w - crop_w))
    keyframes: List[Tuple[float, float]] = []
    for index in range(count):
        relative_time = frames[index][0]
        center_px = xs[index] * src_w
        crop_x = max(0.0, min(max_x, center_px - crop_w / 2.0))
        keyframes.append((float(relative_time), crop_x))
    smoothed: List[Tuple[float, float]] = []
    for index, (timestamp, x_value) in enumerate(keyframes):
        neighbors = [keyframes[j][1] for j in range(max(0, index - 1), min(count, index + 2))]
        smoothed.append((timestamp, sum(neighbors) / len(neighbors)))
    return smoothed


def subject_keyframes(
    video_path: Path, clip_start: float, clip_end: float, src_w: int, crop_w: int, settings: AppSettings
) -> Tuple[List[Tuple[float, float]], str]:
    """Track the clip's main subject. Returns (keyframes in crop-x pixels, engine).

    AI vision first (Gemini then Groq — the free keys already configured),
    on-device OpenCV (faces + motion) as the always-free fallback.
    """
    from analyzer import _llm_candidates

    frames = _sample_frames(Path(video_path), clip_start, clip_end)
    if frames:
        for provider, api_key in _llm_candidates(settings):
            try:
                if provider == "gemini":
                    xs = _gemini_track(api_key, frames)
                    engine = "gemini_vision"
                elif provider == "groq":
                    xs = _groq_track(api_key, frames)
                    engine = "groq_vision"
                else:
                    continue
            except Exception:
                continue
            if xs:
                return _to_keyframes(frames, xs, src_w, crop_w), engine

    from exporter import _detect_face_keyframes

    local = _detect_face_keyframes(Path(video_path), clip_start, clip_end, src_w, crop_w)
    return local, ("local_opencv" if local else "")


def _crop_w_for(src_w: int, src_h: int) -> int:
    """9:16 crop window width for a source — mirrors the face-track route."""
    target_ratio = 9.0 / 16.0
    src_ratio = src_w / max(1, src_h)
    if src_ratio > target_ratio:
        crop_h = src_h - (src_h % 2)
        crop_w = int(round(crop_h * target_ratio))
        crop_w -= crop_w % 2
        return crop_w
    return 0


def auto_track_clips(project: Project, settings: AppSettings) -> None:
    """Best-effort automatic subject tracking for freshly analyzed clips.

    Skips blur-fill clips (the full frame is visible — reframing does nothing
    there) and any clip that already has keyframes. Never raises: tracking is
    a bonus, not a gate on analysis.
    """
    if not settings.auto_subject_tracking:
        return
    video_path = Path(project.video_path)
    if not video_path.is_file() or project.width <= 0 or project.height <= 0:
        return
    crop_w = _crop_w_for(project.width, project.height)
    if crop_w <= 0:
        return
    max_x = max(1, project.width - crop_w)
    for clip in project.clips:
        if clip.style.layout == "blur_fill" or clip.style.reframe_keyframes:
            continue
        try:
            keyframes, engine = subject_keyframes(video_path, clip.start, clip.end, project.width, crop_w, settings)
        except Exception:
            continue
        if keyframes:
            clip.style.reframe_keyframes = [
                [round(float(t), 3), round(max(0.0, min(1.0, x / max_x)), 4)] for t, x in keyframes
            ]
            clip.style.reframe_mode = "face_follow"
            clip.style.reframe_engine = engine
