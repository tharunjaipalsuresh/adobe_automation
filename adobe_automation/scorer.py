"""
scorer.py — AI image quality filter using OpenAI's vision model.

Each extracted image URL is scored before downloading.  Images below the
configured threshold are dropped so only aesthetically strong, travel-suitable
images reach the download step.

Flow:
  extract_images() → filter_images() → download_images()

The filter runs concurrent API calls (default 5 workers) so scoring 100 images
takes ~20-30 seconds instead of 3+ minutes sequentially.

Fail-open policy: if the API call fails for any image, that image is included
rather than silently dropped — a scoring outage should not kill the pipeline.
"""

from __future__ import annotations

import base64
import io
import json
import logging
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
_MODEL = "gpt-4o-mini"

_SCORE_PROMPT = """You are the photo director of a world-class travel magazine. Your only job is to select images good enough to be the COVER PAGE — the single photograph that makes someone pick up the magazine and say "I need to go there right now."

You are extremely selective. Only images with genuine visual impact pass. Everything flat, forgettable, or technically flawed gets rejected.

Your output must be a single valid JSON object. No markdown, no explanation, no text outside the JSON.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 1 — RUN THE HARD REJECT CHECKLIST FIRST
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
If ANY of the following is true, set score ≤ 3 and suitable = false IMMEDIATELY.
Do not rationalize past these. They are absolute disqualifiers.

  [HR-2] PEOPLE AS THE PRIMARY SUBJECT
         A person or group fills >30% of the frame, is centrally positioned,
         has a clearly visible face, is posed toward the camera, or is the
         undeniable focal point. This includes: solo traveller selfies, couple
         portraits, tour group shots, close-up vendor/performer photos.
         EXEMPT: distant pedestrians < thumb-nail size, silhouettes without
         distinguishable faces, incidental edge figures that add scale.
         → people_visible = true, score ≤ 3, suitable = false

  [HR-3] THUMBNAIL / LOW RESOLUTION
         The image is clearly a heavily compressed thumbnail: blocky JPEG
         artifacts visible to the naked eye, facial details indistinguishable
         on people, text on signs unreadable, fine texture lost in noise.
         → score ≤ 2, suitable = false

  [HR-4] INTERIOR SHOT (when exterior context is expected)
         Hotel lobbies, restaurant dining rooms, temple interiors showing
         only ceiling/floor/walls, airport terminals, shopping mall interiors.
         Exception: culturally significant interior details (intricate ceiling
         murals, prayer hall with light beams) are acceptable.
         → score ≤ 3, suitable = false

  [HR-5] CAPTIVE / CAGED ANIMALS
         Animals visibly constrained: bars, cages, chains, zoo enclosures,
         circus props, street performance props.
         → score ≤ 3, suitable = false

  [HR-6] SEVERE MOTION BLUR ON THE HERO SUBJECT
         The primary subject (landmark, landscape feature, main element) is
         motion-blurred to the point of being unrecognizable. Background blur
         (bokeh) and flowing-water long-exposure effects are NOT disqualifiers.
         → score ≤ 3, suitable = false

  [HR-7] AI-GENERATED / FAKE APPEARANCE
         Uncanny distortions, impossible geometry, duplicated limbs, melting
         text on signs, sky that looks rendered, hyper-perfect HDR that looks
         painted. If it triggers your "this looks fake" instinct, reject it.
         → score ≤ 3, suitable = false

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 2 — THE SINGLE MOST IMPORTANT QUESTION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"If I showed this image to 100 people scrolling a travel app, would most of
them stop and say 'I want to go there'?"

YES  → the image has LIFE. Proceed to scoring.
NO   → the image is DEAD. Cap score at 5, suitable = false.

A DEAD image: flat color, no directional light, generic composition, dull sky,
nothing distinctive, could be any place, feels like a stock placeholder or an
architect's spec photo.

A LIVING image: you feel warmth, space, texture, or mood the instant you see it.
The sky is doing something. The light is hitting something. There is a clear
focal point and the world around it breathes.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 3 — SCORE EACH DIMENSION  (only if image passed Step 1 + Step 2)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

A. LIGHT QUALITY  (0–4 pts)  ← the single most important dimension
   Ask: "Is the light doing something extraordinary?"
   4 — Cover-page magic: golden-hour warmth saturating the scene, blue-hour city
       glow mirrored perfectly in water, shafts of light through mist or canopy,
       dramatic storm light with rays breaking through. The sky is on fire.
   3 — Exceptional: strong sunrise/sunset color, well-defined long shadows across
       a monument, backlit silhouette against a vivid sky, soft blue-hour tone.
   2 — Good: clean midday with crisp shadows and a blue sky with genuine clouds,
       warm diffused overcast on vivid color, well-lit interior with window light.
   1 — Flat but acceptable: hazy bright overcast, harsh midday with blown
       highlights but still usable, mixed artificial and natural.
   0 — Dead light: uniform gray sky, washed-out white filling >40% of frame,
       no shadows, no direction, no warmth — scene looks lit by a lightbox.

B. COLOUR & ATMOSPHERE  (0–3 pts)
   Ask: "Does the palette make me feel the destination?"
   3 — Signature palette: turquoise/teal lagoon, vivid saffron temple flags
       against cobalt sky, terracotta rooftops at sunset, emerald rice fields.
       The colours alone tell you the region.
   2 — Rich and natural: clearly saturated tones, pleasing contrast, feels real
       and lush — not flat, not over-cooked.
   1 — Acceptable: colour is correct and not unpleasant, one dominant neutral
       tone, or competent travel-app standard.
   0 — Muted/grey, aggressively over-processed HDR glow, neon-oversaturated,
       muddy shadow tones, or colour cast that looks wrong.

C. COMPOSITION & SENSE OF PLACE  (0–2 pts)
   Ask: "Is there a clear hero, and do I know where on Earth this is?"
   2 — Strong composition AND identifiable place: unmistakable landmark or
       regional visual cue (architecture, vegetation, water colour, signage)
       PLUS leading lines / foreground depth / frame-within-a-frame.
   1 — One of the two: either a good composition with a generic location, or a
       recognisable place but a flat, symmetrical, or slightly cluttered frame.
   0 — No clear focal point, tilted horizon, subject cut off, AND/OR image could
       be any beach / forest / river anywhere in the world.

D. SHARPNESS  (0–1 pt)
   Ask: "Is the key subject crisp enough to look great on a large display?"
   1 — Sharp across the hero subject; fine detail preserved (roof tiles, leaf
       texture, rope on a boat); no visible JPEG blocking or motion blur.
   0 — Soft overall, thumbnail-tier compression, or heavy artefacts at normal
       viewing distance.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 4 — CALIBRATION: WHAT EACH SCORE MEANS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

10 — Once-in-a-decade shot. Iconic light, signature palette, unmistakable
     landmark, technically flawless. Makes the viewer ache to be there. Rare.
9  — Cover-page ready. Exceptional light (A≥3), rich colour (B≥2), clear place
     (C≥1), sharp. Would anchor a premium travel campaign.
8  — Strong gallery image. Two or more dimensions excellent, nothing weak.
     Has genuine life and a distinct sense of place. Definitely use it.
7  — Solid usable image. Life is present, good light OR strong colour, minor
     weakness in one dimension only. Acceptable for the gallery.
6  — Technically fine but feels flat or forgettable. No hard rejects but the
     cover-page test is "maybe". NOT suitable.
5  — Generic or lifeless. Wrong time of day, flat overcast, nothing distinctive.
     Max score for any image that failed Step 2. REJECT.
4  — Multiple flaws: dull light AND generic composition AND weak colour. REJECT.
3  — Hard reject triggered on an otherwise recognisable image. REJECT.
1-2 — Hard reject on a severely degraded, corrupted, or non-photographic image.

IMPORTANT CALIBRATION RULE: A score of 7 requires BOTH of the following:
  (a) Light Quality ≥ 2  OR  Colour & Atmosphere ≥ 2  (at least one visual "wow")
  (b) Composition & Sense of Place ≥ 1  (viewer knows where they are or feels
      a distinct region)
If either is missing, cap at 6.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STEP 5 — CATEGORY-SPECIFIC ANCHORS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

monument / architecture
  PASS: exterior shot, recognizable structure, golden/blue hour or clean day
        light with shadows, no clutter in foreground.
  FAIL: interior only, scaffolding covering >25% of facade, flat overcast
        with white sky behind the monument.

cityscape
  PASS: city skyline or street scene with directional light, at least some
        cloud texture or blue sky, a clear foreground element.
  FAIL: flat midday aerial with hazy white sky, no focal building, looks
        like a Google Maps screenshot.

nature_landscape
  PASS: peak color season, atmospheric light, foreground interest (flowers,
        rocks, path), vivid sky.
  FAIL: dull green everywhere with flat gray overcast, no sky interest,
        no foreground depth.

waterfall
  PASS: water as clear centerpiece, surrounding lush green, silky long-
        exposure or natural flow, mist optional but welcome.
  FAIL: waterfall as tiny element in a generic forest, cluttered with
        tourist infrastructure.

beach_coast
  PASS: turquoise/teal/vivid blue water, clean sand or dramatic rocks,
        golden or midday light with defined shadows.
  FAIL: gray or murky water, overcast flat sky, litter or heavy crowds.

lake_river
  PASS: glassy reflection of sky or mountains, color in the water, defined
        shoreline or boat as anchor element.
  FAIL: brown murky water, both banks equally boring, no sky interest.

aerial_view
  PASS: distinct geometric pattern OR unmistakable landmark from above OR
        water-color contrast, shot at golden hour or with long shadows.
  FAIL: flat green/gray patchwork with no focal point, white sky, looks
        like a low-resolution satellite image.

wildlife
  PASS: animal fills significant portion of frame, sharp eyes, natural habitat
        with atmospheric background, good light direction.
  FAIL: small distant animal dot in a plain landscape, cage/enclosure visible,
        flat light, motion-blurred face.

cultural
  PASS: rich texture and color (sari fabric, temple carvings, market spices,
        lanterns), authentic detail, warm light.
  FAIL: staged/posed performance photo, flash photography, dark interiors
        with no atmosphere.

food
  PASS: natural or window light, fresh and appetizing, rich color of
        ingredients, clean background or authentic setting.
  FAIL: artificial overhead flash, grey or unappealing color, plastic
        takeaway containers, people eating as primary subject.

activity
  PASS: environment and atmosphere dominate — person/group is small relative
        to the dramatic setting (kayaker against a waterfall, hiker on a ridge).
  FAIL: posed action shot where people fill frame, faces visible and central,
        looks like a sports advertisement.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
FINAL DECISION RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

suitable = true   ONLY when ALL of the following hold:
  • score >= {threshold}
  • people_visible = false  (per HR-2 definition above)
  • image passed Step 2 (not dead / lifeless)

suitable = false  when ANY of the following hold:
  • score < {threshold}
  • any Hard Reject (HR-2 through HR-7) triggered
  • Step 2 answer is NO (image is dead) — hard cap at score 5

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
OUTPUT FORMAT — return ONLY this JSON, nothing else
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{{
  "score": <integer 1-10>,
  "suitable": <boolean>,
  "reason": "<one concrete sentence — name the specific light quality OR color element OR composition feature that makes it pass or fail>",
  "issues": ["<each issue as a specific visual observation, not a vague word>"],
  "destination": "<City or Region, Country — best guess from visual cues>",
  "category": "<monument|architecture|cityscape|nature_landscape|waterfall|beach_coast|lake_river|aerial_view|wildlife|cultural|food|activity|other>",
  "iconic_subject": "<name of specific landmark/site if identifiable, else 'none'>",
  "time_of_day": "<day|golden_hour|blue_hour|night|indoor>",
  "orientation": "<landscape|portrait|square>",
  "people_visible": <boolean — true ONLY per HR-2 definition: people occupy >30% of frame OR faces are clearly identifiable close-up OR people are the undeniable focal point. Small distant figures = false>,
  "vibrancy": "<muted|balanced|vivid>",
  "tags": ["<exactly 6-8 lowercase keywords — location-specific, e.g. 'turquoise lagoon' not just 'water', 'marble minaret' not just 'tower'>"]
}}"""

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
    people_visible: bool = False
    tags: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.people_visible:
            self.suitable = False

    def log_line(self, index: int, total: int) -> str:
        tag = "\033[32mPASS\033[0m" if self.suitable else "\033[31mSKIP\033[0m"
        flags = ""
        if self.people_visible:
            flags += " \033[33m[PEOPLE]\033[0m"
        issues = f"  — {', '.join(self.issues)}" if self.issues else ""
        dest = f"  [{self.destination}]" if self.destination else ""
        return f"[{index:04d}/{total:04d}] {tag}  {self.score:.0f}/10{flags} — {self.reason}{dest}{issues}"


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

def _score_one(item: ImageResult, cfg: Config, thumbnail_mode: bool = False) -> ImageScore | None:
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
            "\n\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\nPRE-SCREEN CONTEXT (read carefully before scoring)"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\nYou are deciding whether to DOWNLOAD this Adobe Stock image for a premium travel app."
            "\nYou are looking at a SEARCH-RESULT THUMBNAIL — small, compressed, with an expected"
            "\nsmall semi-transparent 'Adobe Stock' agency credit in the corner."
            "\n"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\nTHUMBNAIL SCORING — READ BEFORE EVALUATING"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\n"
            "\nYOU ARE LOOKING AT A PREVIEW. The full licensed file is 4000–6000px, sharp, and"
            "\nuncompressed. The thumbnail you see is ~240px, heavily compressed, and has an"
            "\nAdobe Stock watermark. EVERY quality dimension you see is degraded by the thumbnail."
            "\n"
            "\nSCORING ADJUSTMENT:"
            "\n  → Add 1–2 points to whatever score you would give the thumbnail, because the"
            "\n    full-resolution file will be significantly better."
            "\n  → Light quality: hazy/flat light in a thumbnail often looks better at full res."
            "\n  → Color: muted colours in thumbnail are usually vivid in the full file."
            "\n  → Sharpness: always worse in thumbnail — ignore unless image is pure noise."
            "\n"
            "\nDEFAULT TO KEEP:"
            "\n  → If you are uncertain, set suitable=true. A false KEEP costs seconds of download"
            "\n    time. A false SKIP permanently loses a potentially great photo."
            "\n  → Only set suitable=false if you are CONFIDENT the image fails (hard reject"
            "\n    triggered, clearly a vector/illustration, or obviously unusable)."
            "\n"
            "\nSTEP 2 LENIENCY FOR THUMBNAILS:"
            "\n  → The 'DEAD image' cap (score ≤ 5) does NOT apply to thumbnails. Flat-looking"
            "\n    thumbnails can be vivid at full res. Only cap at 5 if the image is clearly"
            "\n    a generic placeholder with no identifiable subject or location."
            "\n"
            "\nCALIBRATION RULE RELAXED:"
            "\n  → The 7-requires-both-(a)-(b) rule does NOT apply in thumbnail mode."
            "\n    Score on what you can perceive, then add the +1–2 thumbnail adjustment."
            "\n"
            "\nILLUSTRATIONS / GRAPHICS:"
            "\n  → Engravings, drawings, vector art, maps, infographics, flat illustrations,"
            "\n    and clipart are NOT suitable — set suitable=false and score ≤ 4."
            "\n    A real photograph (even mediocre) is always preferred over illustration."
            "\n"
            "\nRESOLUTION:"
            "\n  → Only reject on HR-3 (thumbnail/low-res) if the image is a tiny icon or"
            "\n    completely unrecognisable due to resolution — not just 'small thumbnail'."
        )
    if item.title:
        prompt += f"\n\nImage title provided by the site: \"{item.title}\""

    if item.file_path and item.file_path.exists():
        try:
            image_ref = _file_to_data_url(item.file_path)
        except Exception as exc:
            log.warning("Could not encode %s as base64 (%s) — falling back to URL", item.file_path.name, exc)
            image_ref = item.url
    else:
        # Upgrade to the largest available CDN preview (1000px → 500 → 240)
        # so the AI scores a much higher-quality image than the tiny 240px
        # search-result thumbnail.  Only rewrites ftcdn.net / fotolia.com URLs.
        image_ref = upgrade_adobe_image_url(item.url, target_size=1000)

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

    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                _OPENAI_URL,
                headers={
                    "Authorization": f"Bearer {cfg.openai_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        log.warning("Scoring API HTTP %s for %s", exc.response.status_code, item.url[:70])
        return None
    except Exception as exc:
        log.warning("Scoring request failed: %s", exc)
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
        score_val      = float(parsed.get("score", 0))
        people_visible = bool(parsed.get("people_visible", False))

        suitable = (
            score_val >= cfg.score_threshold
            and not people_visible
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
            people_visible=people_visible,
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
    max_workers: int = 5,
    thumbnail_mode: bool = False,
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
        future_map = {pool.submit(_score_one, item, cfg, thumbnail_mode): item for item in items}

        for done_count, future in enumerate(as_completed(future_map), 1):
            item = future_map[future]
            try:
                result = future.result()
            except Exception as exc:
                log.warning("Unexpected scoring exception: %s", exc)
                result = None

            if result is None:
                log.debug("[----/%04d] score unavailable for %s — including", total, item.url[:60])
                passing.append(item)
                stats.errors += 1
            else:
                log.info(result.log_line(done_count, total))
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
