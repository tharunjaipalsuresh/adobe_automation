"""
scorer.py — AI-powered image quality filter using OpenAI's vision model.

Architecture
────────────
Each thumbnail URL is scored by an LLM (GPT-5 vision) BEFORE downloading the
full-resolution file.  This prevents wasting bandwidth and Drive quota on
images that don't meet the quality bar.

Goal: pick GREAT cover-page images for a travel app — visually striking,
recognizable destinations, real photos (not AI/illustrations), no people.

Fail-Open Policy:
  If the API call fails for any image, that image is INCLUDED rather than
  silently dropped. A scoring outage should not kill the pipeline.

Concurrency:
  Batch calls use a ThreadPoolExecutor (default 2 workers) for parallel scoring.
  Sequential mode (1 image at a time) is used from main.py's per-image loop.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
from PIL import Image as PILImage

from config import Config
from extractors import ImageResult
from utils import upgrade_adobe_image_url

log = logging.getLogger("adobe_tool.scorer")

_OPENAI_URL = "https://api.openai.com/v1/responses"
_MODEL = "gpt-5"

_SCORE_PROMPT = """You are a senior photo editor curating COVER-PAGE images for a premium travel app. The bar is high — only images that would look at home on the front page of a top travel magazine pass.

Return ONLY valid JSON (no markdown, no extra text):

{{
  "score": <integer 1-10>,
  "suitable": <boolean>,
  "reason": "<one short sentence>",
  "issues": ["<specific issue>"],
  "destination": "<City/Region, Country, or '' if unclear>",
  "category": "<monument|architecture|cityscape|nature_landscape|waterfall|beach_coast|lake_river|aerial_view|wildlife|cultural|food|activity|other>",
  "iconic_subject": "<famous landmark name, or 'none'>",
  "sense_of_place": "<strong|moderate|weak>",
  "angle_type": "<standard|contextual|obscure>",
  "time_of_day": "<day|golden_hour|blue_hour|night|indoor>",
  "orientation": "<landscape|portrait|square>",
  "people_status": "<none|few_no_faces|crowded_or_faces>",
  "has_watermark": <boolean>,
  "vibrancy": "<muted|balanced|vivid|over_saturated>",
  "mood": "<calm|balanced|dramatic|chaotic>",
  "clutter_level": "<clean|acceptable|cluttered>",
  "looks_ai_or_fake": <boolean>,
  "resolution_quality": "<hd|acceptable|low>",
  "editorial_quality": "<editorial|amateur>",
  "subject_cropped": <boolean>,
  "composition_quality": "<strong|acceptable|weak>",
  "destination_mismatch": <boolean>,
  "tags": ["<6-8 lowercase keywords>"]
}}

WHAT WE WANT (cover-page worthy):
• Real photographs of recognizable destinations with a premium, curated feel
• Clean, professional compositions — proper framing, balanced perspective, symmetry where appropriate
• The main subject (landmark, monument, landscape) is FULLY VISIBLE and not cut off at the edges
• Sharp, high resolution with well-balanced colors and strong contrast
• Standard or contextual angles — the classic way the place is photographed
• Lighting: STRONGLY PREFER bright natural daylight (clean blue skies, rich colors). Golden hour is
  acceptable ONLY when the light is genuinely beautiful and not muddy, orange-washed, or overexposed.
  Blue hour and night are acceptable for iconic skylines. Avoid images where the lighting obscures
  detail or makes the scene look dull.
• Any mood works: calm, balanced, OR dramatic — drama is GOOD for covers if it looks natural

COMPOSITION — check carefully:
• subject_cropped = true if any key architectural feature, spire, tower top, or main element is cut off
• subject_cropped = true if the framing feels accidental or the subject is awkwardly placed at an edge
• composition_quality = "strong" → well-framed, subject centered or rule-of-thirds, no awkward crops
• composition_quality = "acceptable" → minor framing issues but the subject is fully visible
• composition_quality = "weak" → random angle, off-balance, subject partially cropped → REJECT

LIGHTING BALANCE GUIDANCE:
• Daytime (bright natural light) is the default preference — score these higher when composition is equal
• Golden hour: only pass if the light is subtle and clean — soft warm tones that enhance the scene; heavy orange casts, muddy shadows, or blown highlights → deduct 2-3 pts
• Over-bright blown highlights OR flat dull overcast with no color → deduct 1-2 pts
• Night/blue-hour shots: REJECT unless the image is an unmistakably iconic skyline where city lights are the primary draw; otherwise treat as a hard reject
• AVOID images that are too dark, nighttime, or overly bright/blown-out — prioritise aesthetically pleasing daytime visuals with natural, well-balanced light

HARD REJECTS (suitable = false, score ≤ 3):
• Any visible person, face, or body part — set people_status = "crowded_or_faces"
• AI-generated images that show any detectable artificial tells — set looks_ai_or_fake = true; only pass AI-generated images that are completely indistinguishable from real photography
• Illustrations, vectors, drawings, paintings, sketches, clipart, infographics
• Main subject/landmark is cropped or partially cut out of frame — set subject_cropped = true
• Obscure angle, awkward random framing, or unrecognizable place
• Low resolution / heavy compression / soft focus / motion blur
• Cluttered with cars, signs, scaffolding, trash, beach chairs, etc.
• Interior shots (except for `food` category)
• Muddy, low-contrast, or color-cast lighting that makes the scene look unappealing

PEOPLE — strict, scan the whole frame including corners and background:
• people_status = "none" → no humans at all
• people_status = "few_no_faces" → 1-2 distant silhouettes/backs, incidental
• people_status = "crowded_or_faces" → ANY face, body part, or >2 people → REJECT
• If title contains words like person, woman, man, tourist, couple, family, swimmer, hiker, etc. → reject

DESTINATION ACCURACY (set destination_mismatch = true if ANY apply):
• Verify the image actually matches the searched destination — reject if architecture, signage, language, or landscape clearly belongs to a different city or country
• Cross-check visual cues: building style, script on signs, vegetation, terrain, and known landmarks must be consistent with the target destination
• If the image shows a famous landmark from a different city, reject it (e.g., Tokyo Tower must not appear in Berlin results)
• When uncertain, set iconic_subject to "none" and destination_mismatch = true rather than guessing
• destination_mismatch = false only when visual cues are clearly consistent with the searched destination (provided as the keyword)

AI / FAKE TELLS (set looks_ai_or_fake = true if ANY are present):
• Impossible light/shadow directions, painted-looking sun flares
• Neon-green foliage that looks pasted in
• Smooth illustrated skies, HDR halos around edges
• Warped architecture, repeating textures, unnaturally perfect symmetry
• Title mentions "generative AI", "AI-generated", "midjourney", "stable diffusion", etc.
• If the image is AI-generated but shows NONE of the above tells and is fully indistinguishable from real photography, set looks_ai_or_fake = false and evaluate on visual merit alone

SCORING (rough guide):
• 9-10: stunning, instantly recognizable, premium composition, would headline the app
• 7-8:  strong cover image — real, sharp, beautiful, recognizable place, clean framing
• 5-6:  pretty but generic OR recognizable but composition/lighting is mediocre → not suitable
• 1-4:  hard reject

suitable = true ONLY when ALL hold:
  score >= {threshold}
  people_status in ["none", "few_no_faces"]
  looks_ai_or_fake = false
  subject_cropped = false
  composition_quality in ["strong", "acceptable"]
  angle_type in ["standard", "contextual"]
  resolution_quality in ["hd", "acceptable"]
  editorial_quality = "editorial"
  vibrancy != "over_saturated"
  mood != "chaotic"
  sense_of_place != "weak"
  clutter_level != "cluttered"
  destination_mismatch = false

issues = list specific violations (empty [] if none).
tags = 6-8 lowercase keywords.

Return ONLY the JSON object."""

@dataclass
class ImageScore:
    score: float
    suitable: bool
    reason: str
    issues: list[str] = field(default_factory=list)
    destination: str = ""
    category: str = ""
    time_of_day: str = ""
    orientation: str = ""
    people_status: str = ""       # none|few_no_faces|crowded_or_faces
    has_watermark: bool = False
    sense_of_place: str = ""      # strong|moderate|weak
    clutter_level: str = ""       # clean|acceptable|cluttered
    vibrancy: str = ""            # muted|balanced|vivid|over_saturated
    angle_type: str = ""          # standard|contextual|obscure
    looks_ai_or_fake: bool = False
    resolution_quality: str = ""  # hd|acceptable|low
    editorial_quality: str = ""   # editorial|amateur
    mood: str = ""                # calm|balanced|dramatic|chaotic
    subject_cropped: bool = False
    composition_quality: str = "" # strong|acceptable|weak
    destination_mismatch: bool = False
    tags: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.people_status == "crowded_or_faces":
            self.suitable = False
        if self.looks_ai_or_fake:
            self.suitable = False
        if self.angle_type == "obscure":
            self.suitable = False
        if self.resolution_quality == "low":
            self.suitable = False
        if self.editorial_quality == "amateur":
            self.suitable = False
        if self.vibrancy == "over_saturated":
            self.suitable = False
        if self.mood == "chaotic":
            self.suitable = False
        if self.sense_of_place == "weak":
            self.suitable = False
        if self.clutter_level == "cluttered":
            self.suitable = False
        if self.subject_cropped:
            self.suitable = False
        if self.composition_quality == "weak":
            self.suitable = False
        if self.destination_mismatch:
            self.suitable = False

    def log_line(self, index: int, total: int, url: str = "") -> str:
        tag = "\033[32mPASS\033[0m" if self.suitable else "\033[31mSKIP\033[0m"
        flags = ""
        if self.people_status == "crowded_or_faces":
            flags += " \033[33m[PEOPLE]\033[0m"
        elif self.people_status == "few_no_faces":
            flags += " \033[33m[FEW-PEOPLE]\033[0m"
        if self.has_watermark:
            flags += " \033[33m[WATERMARK]\033[0m"
        if self.looks_ai_or_fake:
            flags += " \033[33m[AI/FAKE]\033[0m"
        if self.subject_cropped:
            flags += " \033[33m[CROPPED]\033[0m"
        if self.composition_quality == "weak":
            flags += " \033[33m[WEAK-COMP]\033[0m"
        if self.angle_type == "obscure":
            flags += " \033[33m[OBSCURE-ANGLE]\033[0m"
        if self.resolution_quality == "low":
            flags += " \033[33m[LOW-RES]\033[0m"
        if self.editorial_quality == "amateur":
            flags += " \033[33m[AMATEUR]\033[0m"
        if self.vibrancy == "over_saturated":
            flags += " \033[33m[OVERSATURATED]\033[0m"
        if self.mood == "chaotic":
            flags += " \033[33m[CHAOTIC]\033[0m"
        if self.sense_of_place == "weak":
            flags += " \033[33m[WEAK-PLACE]\033[0m"
        if self.clutter_level == "cluttered":
            flags += " \033[33m[CLUTTER]\033[0m"
        if self.destination_mismatch:
            flags += " \033[33m[DEST-MISMATCH]\033[0m"
        issues = f"  — {', '.join(self.issues)}" if self.issues else ""
        dest = f"  [{self.destination}]" if self.destination else ""
        url_part = f"\n        → URL sent to LLM: {url}" if url else ""
        return f"[{index:04d}/{total:04d}] {tag}  {self.score:.0f}/10{flags} — {self.reason}{dest}{issues}{url_part}"


@dataclass
class ScoreStats:
    total: int = 0
    passed: int = 0
    skipped: int = 0
    errors: int = 0

    def report(self) -> str:
        return (
            f"AI filter — Total: {self.total} | "
            f"Passed: {self.passed} | "
            f"Skipped: {self.skipped} | "
            f"API errors (included): {self.errors}"
        )


# ---------------------------------------------------------------------------
# Local file → base64 data URL for OpenAI vision input
# ---------------------------------------------------------------------------

def _file_to_data_url(file_path: Path, max_dim: int = 1280) -> str:
    """
    Read a local image, resize to max_dim on the longest side (to limit token
    cost), and return a data: URL suitable for OpenAI's input_image content type.
    """
    with PILImage.open(file_path) as img:
        w, h = img.size
        if max(w, h) > max_dim:
            ratio = max_dim / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), PILImage.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=90)
        data = buf.getvalue()
    return "data:image/jpeg;base64," + base64.b64encode(data).decode()


# ---------------------------------------------------------------------------
# Single-image scorer
# ---------------------------------------------------------------------------

def _score_one(item: ImageResult, cfg: Config, thumbnail_mode: bool = False, keyword: str = "") -> ImageScore | None:
    """
    Score one image.  Uses a base64 data URL when the image has been
    downloaded to disk; falls back to the thumbnail URL otherwise.
    Returns None on any API / parse failure (fail-open policy).

    thumbnail_mode=True: scoring a stock search-result thumbnail before download.
    Small "Adobe Stock" / agency watermarks are normal on thumbnails and are ignored.
    """
    prompt = _SCORE_PROMPT.replace("{threshold}", str(int(cfg.score_threshold)))
    if thumbnail_mode:
        prompt += (
            "\n\nTHUMBNAIL MODE — you are looking at a small, compressed Adobe Stock preview."
            "\nThe full licensed file will be 4000-6000px, sharp, and uncompressed."
            "\n• Add 1-2 points for thumbnail compression — full res will be sharper and more vivid."
            "\n• Default vibrancy to 'balanced' or 'vivid' unless the image is clearly gray."
            "\n• Default resolution_quality to 'hd' or 'acceptable' — only 'low' for tiny icons or pure noise."
            "\n• Default editorial_quality to 'editorial' unless clearly an amateur snapshot."
            "\n• has_watermark = false for the small Adobe Stock corner credit (it's expected)."
            "\n• Only flag looks_ai_or_fake = true for genuine AI tells, not for thumbnail softness."
            "\n• For PEOPLE, AI, and ILLUSTRATIONS: stay strict — when in doubt, REJECT."
            "\n• For aesthetic uncertainty (color, light, composition): lean KEEP — full res will look better."
            "\n• subject_cropped: still evaluate based on the thumbnail — if the main structure/landmark is"
            "\n  visibly cut off at the frame edge, mark subject_cropped = true even at thumbnail size."
            "\n• composition_quality: judge framing as visible in the thumbnail; default to 'acceptable'"
            "\n  if framing looks reasonable but you cannot fully confirm at this resolution."
        )
    if keyword:
        prompt += f"\n\nSearch keyword used to find this image: \"{keyword}\""
    if item.title:
        prompt += f"\nImage title provided by the site: \"{item.title}\""

    if item.file_path and item.file_path.exists():
        try:
            image_ref = _file_to_data_url(item.file_path)
        except Exception as exc:
            log.warning("Could not encode %s as base64 (%s) — falling back to URL", item.file_path.name, exc)
            image_ref = item.url
    else:
        # Fetch the thumbnail ourselves and send as base64 so OpenAI never has
        # to reach the Adobe Stock CDN (which blocks non-browser requests from
        # OpenAI's IPs, causing the scoring request to hang until ReadTimeout).
        cdn_url = upgrade_adobe_image_url(item.url, target_size=1000)
        try:
            with httpx.Client(timeout=30.0) as fetch_client:
                r = fetch_client.get(cdn_url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://stock.adobe.com/"})
                r.raise_for_status()
            image_ref = "data:image/jpeg;base64," + base64.b64encode(r.content).decode()
        except Exception as exc:
            log.warning("Could not fetch thumbnail for base64 encoding (%s) — falling back to URL", exc)
            image_ref = cdn_url

    payload = {
        "model": _MODEL,
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text",  "text": prompt},
                    {"type": "input_image", "image_url": image_ref},
                ],
            }
        ],
        "text": {"format": {"type": "json_object"}},
    }

    # Retry transient failures (rate limits, 5xx, network blips).  Without
    # retries the fail-open path drops scoring metadata entirely, leaving
    # blank rows in the final report whenever OpenAI hiccups.
    _MAX_TRIES = max(1, cfg.max_retries)
    resp = None
    for _try in range(1, _MAX_TRIES + 1):
        try:
            with httpx.Client(timeout=cfg.request_timeout) as client:
                resp = client.post(
                    _OPENAI_URL,
                    headers={
                        "Authorization": f"Bearer {cfg.openai_api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                resp.raise_for_status()
            break  # success
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # 4xx (auth, bad payload) won't fix itself — give up immediately.
            # 429 (rate-limit) + 5xx (server errors) are worth retrying.
            if status not in (429,) and status < 500:
                log.warning("Scoring API HTTP %s (no retry) for %s", status, item.url[:70])
                return None
            if _try == _MAX_TRIES:
                log.warning("Scoring API HTTP %s after %d tries for %s",
                            status, _MAX_TRIES, item.url[:70])
                return None
            if status == 429:
                # Honour the server's own Retry-After header when present.
                # OpenAI sends either 'retry-after' (seconds) or
                # 'retry-after-ms' (milliseconds).
                ra_ms  = exc.response.headers.get("retry-after-ms")
                ra_sec = exc.response.headers.get("retry-after")
                if ra_ms:
                    backoff = float(ra_ms) / 1000.0
                elif ra_sec:
                    backoff = float(ra_sec)
                else:
                    # No header — exponential backoff starting at 30 s.
                    # 30 → 60 → 120 … caps at cfg.request_timeout.
                    backoff = min(30.0 * (2 ** (_try - 1)), cfg.request_timeout)
            else:
                backoff = 1.0 * (2 ** (_try - 1))
            log.info("Scoring API HTTP %s — retry %d/%d in %.1fs",
                     status, _try, _MAX_TRIES, backoff)
            time.sleep(backoff)
        except Exception as exc:
            if _try == _MAX_TRIES:
                log.warning("Scoring request failed after %d tries: %s", _MAX_TRIES, exc)
                return None
            backoff = 1.0 * (2 ** (_try - 1))
            log.info("Scoring request failed (%s) — retry %d/%d in %.1fs",
                     type(exc).__name__, _try, _MAX_TRIES, backoff)
            time.sleep(backoff)
    if resp is None:
        return None

    # Responses API: find the message output item (skip leading reasoning items)
    try:
        raw = resp.json()
        text = None
        for out_item in raw.get("output", []):
            if out_item.get("type") == "message":
                for c in out_item.get("content", []):
                    if c.get("type") in ("output_text", "text"):
                        text = c.get("text", "")
                        break
            if text is not None:
                break
        if text is None:
            raise KeyError("no message/output_text found in output")
        parsed = json.loads(text)
        score_val          = float(parsed.get("score", 0))
        people_status      = str(parsed.get("people_status", ""))
        has_watermark      = bool(parsed.get("has_watermark", False))
        sense_of_place     = str(parsed.get("sense_of_place", ""))
        clutter_level      = str(parsed.get("clutter_level", ""))
        vibrancy           = str(parsed.get("vibrancy", ""))
        angle_type         = str(parsed.get("angle_type", ""))
        looks_ai_or_fake   = bool(parsed.get("looks_ai_or_fake", False))
        resolution_quality = str(parsed.get("resolution_quality", ""))
        editorial_quality  = str(parsed.get("editorial_quality", ""))
        mood               = str(parsed.get("mood", ""))
        subject_cropped       = bool(parsed.get("subject_cropped", False))
        composition_quality   = str(parsed.get("composition_quality", ""))
        destination_mismatch  = bool(parsed.get("destination_mismatch", False))

        suitable = (
            score_val >= cfg.score_threshold
            and people_status not in ("crowded_or_faces",)
            and not looks_ai_or_fake
            and not subject_cropped
            and composition_quality not in ("weak",)
            and angle_type not in ("obscure",)
            and resolution_quality not in ("low",)
            and editorial_quality not in ("amateur",)
            and vibrancy not in ("over_saturated",)
            and mood not in ("chaotic",)
            and sense_of_place != "weak"
            and clutter_level != "cluttered"
            and not destination_mismatch
        )

        return ImageScore(
            score=score_val,
            suitable=suitable,
            reason=str(parsed.get("reason", "")),
            issues=list(parsed.get("issues", [])),
            destination=str(parsed.get("destination", "")),
            category=str(parsed.get("category", "")),
            time_of_day=str(parsed.get("time_of_day", "")),
            orientation=str(parsed.get("orientation", "")),
            people_status=people_status,
            has_watermark=has_watermark,
            sense_of_place=sense_of_place,
            clutter_level=clutter_level,
            vibrancy=vibrancy,
            angle_type=angle_type,
            looks_ai_or_fake=looks_ai_or_fake,
            resolution_quality=resolution_quality,
            editorial_quality=editorial_quality,
            mood=mood,
            subject_cropped=subject_cropped,
            composition_quality=composition_quality,
            destination_mismatch=destination_mismatch,
            tags=list(parsed.get("tags", [])),
        )
    except (KeyError, IndexError, json.JSONDecodeError, TypeError) as exc:
        log.warning("Could not parse score response (%s) — raw: %.150s", exc, resp.text)
        return None


# ---------------------------------------------------------------------------
# Batch filter
# ---------------------------------------------------------------------------

def filter_images(
    items: list[ImageResult],
    cfg: Config,
    max_workers: int = 2,
    thumbnail_mode: bool = False,
    keyword: str = "",
) -> tuple[list[ImageResult], ScoreStats]:
    """
    Score all items concurrently and return only those meeting the threshold.

    If OPEN_API_KEY is not set, returns all items unchanged (scoring disabled).
    Items whose scoring call fails are included (fail-open).

    thumbnail_mode=True: pass through to _score_one so expected stock thumbnail
    watermarks do not trigger the watermark hard-reject.
    """
    stats = ScoreStats(total=len(items))

    if not cfg.openai_api_key:
        log.info("OPEN_API_KEY not set — AI scoring disabled, using all %d images", len(items))
        stats.passed = len(items)
        return items, stats

    log.info(
        "AI scoring %d images  (model=%s  threshold=%.0f/10  workers=%d)",
        len(items), _MODEL, cfg.score_threshold, max_workers,
    )

    passing: list[ImageResult] = []
    total = len(items)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_score_one, item, cfg, thumbnail_mode, keyword): item for item in items}

        for done_count, future in enumerate(as_completed(future_map), 1):
            item = future_map[future]
            try:
                result = future.result()
            except Exception as exc:
                log.warning("Unexpected scoring exception: %s", exc)
                result = None

            # Compute the URL actually sent to OpenAI (upgraded to 1000px when
            # it's an Adobe / Fotolia CDN URL).  Logged for traceability so the
            # exact image-input the model saw can be opened in a browser later.
            _llm_input_url = upgrade_adobe_image_url(item.url, target_size=1000)

            if result is None:
                log.warning("[----/%04d] score unavailable — including (fail-open)\n        → URL sent to LLM: %s",
                            total, _llm_input_url)
                passing.append(item)
                stats.errors += 1
            else:
                log.info(result.log_line(done_count, total, _llm_input_url))
                if result.suitable:
                    # Enrich the ImageResult with AI metadata so downloader can write sidecar
                    enriched = replace(item,
                        validation_score=result.score,
                        destination=result.destination,
                        category=result.category,
                        time_of_day=result.time_of_day,
                        orientation=result.orientation,
                        tags=result.tags,
                    )
                    passing.append(enriched)
                    stats.passed += 1
                else:
                    stats.skipped += 1

    log.info(stats.report())
    return passing, stats
