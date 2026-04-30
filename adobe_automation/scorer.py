"""
scorer.py — AI-powered image quality filter using OpenAI's vision model.

Architecture
────────────
Each thumbnail URL is scored by an LLM (GPT-5 vision) BEFORE downloading the
full-resolution file.  This prevents wasting bandwidth and Drive quota on
images that don't meet the quality bar.

Scoring Criteria (see _SCORE_PROMPT for full rubric):
  • Sense of place — can a viewer identify the destination?
  • Color & vibrancy — rich, natural, inviting
  • Composition — layered depth, clean framing
  • Subject quality — sharp, uncluttered
  • Atmosphere & technical — exposure, mood, sky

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

_SCORE_PROMPT = """You are a senior photo editor for a LUXURY travel magazine. Your job is to pick images that make a reader instantly understand WHERE this is and WHY they should go. The hero of every image is the destination — its sense of place — not just a clean composition.

Reward images that show the soul of a city or region: a recognizable landmark, AND/OR layered context (skyline + water + mountains, old town + river + hills, monument + surrounding landscape). Reject images that are technically clean but show "nothing" — a generic alley, an unidentifiable beach, an empty street that could be anywhere.

Return ONLY valid JSON — no markdown, no text outside the JSON:

{{
  "score": <integer 1-10>,
  "suitable": <boolean>,
  "reason": "<one sentence — the single most important factor>",
  "issues": ["<specific violation>"],
  "destination": "<City/Region, Country — e.g. Zurich, Switzerland>",
  "category": "<one of: monument|architecture|cityscape|nature_landscape|waterfall|beach_coast|lake_river|aerial_view|wildlife|cultural|food|activity|other>",
  "iconic_subject": "<name of the famous landmark/site/feature if recognizable, else 'none' — e.g. 'St. Peter Church and Fraumünster, Lake Zurich, Swiss Alps'>",
  "sense_of_place": "<one of: strong|moderate|weak — can a viewer identify the destination from this image alone?>",
  "time_of_day": "<one of: day|golden_hour|blue_hour|night|indoor>",
  "orientation": "<landscape|portrait|square>",
  "people_visible": <boolean — true if ANY identifiable person appears>,
  "has_watermark": <boolean — true if watermark, text overlay, or logo exists>,
  "vibrancy": "<one of: muted|balanced|vivid — describe the actual color energy>",
  "clutter_level": "<one of: clean|acceptable|cluttered — see clutter definition below>",
  "tags": ["<6-8 lowercase keywords for search indexing>"]
}}

══════════════════════════════════════════════════════
WHAT WE ARE LOOKING FOR  (positive signals — reward these)
══════════════════════════════════════════════════════
✓ STRONG SENSE OF PLACE — a viewer can name the city, region, or country from the image alone, either from a famous landmark OR from a distinctive combination of features (e.g. Zurich = clock towers + Lake Zurich + Alps; Cape Town = Table Mountain + ocean; Kyoto = pagoda + maple trees)
✓ LAYERED CONTEXT — multiple recognizable elements that work together (foreground subject + middle ground + iconic backdrop) tell a richer story than a single isolated subject
✓ Clean, well-composed framing — daylight or golden hour, sharp, vibrant, no visual junk
✓ Rich, natural color — turquoise seas, alpine blues, golden stone, lush greens, deep skies
✓ Aspirational mood — the kind of image that sells a trip
✓ Crisp clarity and depth — viewer feels they could step into the frame

A merely "correct" or "pretty" image is NOT enough — it must show what the destination IS.

══════════════════════════════════════════════════════
COMPLEX vs CLUTTERED — critical distinction
══════════════════════════════════════════════════════
A photo with multiple subjects is NOT automatically cluttered. The Zurich skyline showing two clock towers + lake + Alps is COMPLEX BUT CLEAN — every element belongs and adds to the story of place.

CLUTTER = visual noise that does NOT belong:
  • Parked cars, traffic, road signs, lampposts cutting across the subject
  • Construction, scaffolding, cranes, exposed wiring, rooftop AC units
  • Trash bins, litter, safety railings, tourist queues, beach umbrellas/lounge chairs
  • Crowds of people, anonymous tourists in the foreground
  • Random pedestrians, awkwardly cropped body parts at edges
  • Distracting bright signage, billboards, shop fronts

NOT CLUTTER (do not penalize):
  • Multiple landmarks or buildings of the same destination together
  • Foreground vegetation, trees, or natural framing
  • Distant rooftops/old town tiles forming a textured backdrop
  • Boats on water, birds in sky — atmospheric, not noisy
  • Layered depth (foreground + middle + background) — this is GOOD composition

Set clutter_level = "cluttered" only when visual NOISE (cars, construction, signage, infrastructure, crowds) actively distracts from the subject. Multiple coherent subjects = "clean" or "acceptable", never "cluttered".

══════════════════════════════════════════════════════
HARD DISQUALIFIERS  →  score ≤ 3,  suitable = false
══════════════════════════════════════════════════════
• People with visible/identifiable faces, crowds, tourists, posed subjects, or selfies
• Watermarks, text overlays, logos, or signage as the primary subject
• Interior shots of monuments or architecture (exterior view ONLY)
• Animals in visible zoo, cage, fence, or captive setting
• Heavy motion blur on the primary subject
• Heavily AI-generated, overly illustrative, or clearly fake appearance
• Severely pixelated, low-resolution, or heavily compressed image
• DULL, FLAT, OR LIFELESS — washed-out colors, gray skies dominating, no atmosphere
• NO SENSE OF PLACE — could be anywhere, viewer cannot identify the destination from the image (sense_of_place = "weak"). A clean shot of an unidentifiable street, beach, or building fails this test even if technically perfect.
• ACTIVELY CLUTTERED — clutter_level = "cluttered" (cars, construction, signage, crowds dominating)

══════════════════════════════════════════════════════
SCORING  (2 points each = 10 total)
══════════════════════════════════════════════════════

1. SENSE OF PLACE & RECOGNIZABILITY  (0-2 pts)
   • Can a reader identify the destination from this image? That is the question.
   • 2 pts: instantly recognizable — either THE famous landmark (Eiffel Tower, Taj Mahal) OR a distinctive combination unique to this place (e.g. Zurich's clock towers framed against the Alps and lake)
   • 1 pt: clearly evocative of a region/style (Tuscan hill town, Greek island, Alpine village) but not the specific city
   • 0 pts: could be anywhere — generic alley, generic beach, generic forest, generic mountain

2. COLOR & VIBRANCY  (0-2 pts)
   • Rich, saturated, INVITING colors that look natural — not over-cooked HDR
   • Daytime: blue sky, vibrant water, lush foliage — clear and crisp is preferred to dramatic-but-stormy for cityscapes
   • Golden hour: glowing warm tones (gold/peach/pink)
   • Blue hour: deep blues with warm artificial light contrast
   • DEDUCT for: muted/washed-out, gray-dominated, dreary mood, hazy without atmosphere
   • DEDUCT for: HDR halos, neon casts, fake-looking grading
   • 2 pts: vivid and natural • 1 pt: balanced but not striking • 0 pts: dull/lifeless OR garish

3. COMPOSITION  (0-2 pts)
   • Strong framing — clear visual hierarchy, the eye knows where to land
   • Layered depth (foreground / middle / background) is a major plus, not a penalty
   • Multiple iconic subjects of the same destination together = REWARD, not penalty
   • Adequate breathing room; no awkward edge-cropping of key features
   • Leading lines, natural framing, reflection, symmetry are all bonuses
   • Centered alignment is one option, not a requirement — well-balanced asymmetry is equally valid

4. SUBJECT QUALITY & CLEANLINESS  (0-2 pts)
   • Sharp focus on the primary subject
   • Foreground free of CLUTTER as defined above (cars, scaffolding, signage, crowds)
   • For buildings: facade unobstructed by construction, cranes, or wires
   • Texture and detail visible — viewer can almost touch the stone, water, foliage

5. ATMOSPHERE & TECHNICAL  (0-2 pts)
   • Mood supports the destination — clear bright daylight is GOOD for cityscapes/landscapes; golden/blue hour is bonus when present
   • Correct exposure — no blown highlights, no crushed shadows
   • Sky has character (blue, soft clouds, dramatic light) — flat featureless gray = deduction
   • No noise, compression artifacts, or technical defects

══════════════════════════════════════════════════════
CALIBRATION — what each score band looks like
══════════════════════════════════════════════════════
• 9-10: Magazine cover. Iconic AND vivid AND clean AND tells the destination's story instantly. Rare.
• 7-8:  Strong gallery image. Recognizable destination (landmark OR distinctive combo), good color, clean composition. USABLE — these are the workhorses.
• 5-6:  Pretty but generic, OR recognizable but flat/dull. NOT suitable.
• 3-4:  Significant issues — dull, cluttered, or no sense of place. Reject.
• 1-2:  Hard disqualifier triggered. Reject.

A clean, sharp, vibrant daytime shot that clearly identifies the destination through layered context (e.g. landmarks + water + mountains) should score 7–8 even without dramatic golden-hour light. Do not under-score "good clean daytime" shots.

══════════════════════════════════════════════════════
CATEGORY-SPECIFIC RULES
══════════════════════════════════════════════════════

monument / architecture
  − Exterior only; interior = hard fail
  − Iconic established angle preferred, but layered/contextual shots (monument + surroundings) are EQUALLY valid — do not require strict centering
  − Foreground clean of clutter (cars, scaffolding, construction)
  − Warm stone glow at golden hour or dramatic blue hour illumination is bonus, not required

cityscape
  − The CITY's identity must be readable — skyline silhouette, signature buildings, defining geography (river, harbor, mountains behind)
  − Multiple landmarks together is a STRENGTH, not clutter
  − Golden hour / blue hour is bonus, but clear bright daytime with vivid color is fully acceptable
  − Reject only when dominated by traffic, construction, cranes, or generic modern blocks with no identifying features

nature_landscape
  − Lush, vivid natural colors required
  − Level horizon; layered depth (foreground/middle/background) preferred
  − Atmospheric conditions (mist, sun rays) are bonus
  − Must feel SPECIFIC — "a forest" is not enough; "redwoods", "Black Forest pines", "Patagonian peaks" are
  − No human infrastructure dominating

waterfall
  − Waterfall fills a significant portion of the frame
  − Lush, healthy vegetation surrounding
  − Both long-exposure (silky) and standard shutter acceptable
  − No safety railings, viewing platforms, or signage in foreground

beach_coast
  − Water MUST be vibrant turquoise, deep blue, or crystal clear
  − Distinctive features required (cliffs, rock formations, palm-fringed shore, signature coastline) — a generic sandy beach is NOT enough
  − No beach umbrellas, lounge chairs, or resort infrastructure dominating

lake_river
  − Surrounding landscape (mountains, forest, town) MUST be visible to give context — water alone is not enough
  − Reflections strongly preferred
  − Vivid water color (alpine blue, glacial green, etc.)

aerial_view
  − Must clearly show the destination's geographic character (coastline shape, island cluster, city pattern)
  − Reward dramatic perspective, vivid water/land contrast
  − No drone shadows or aircraft parts in frame

wildlife
  − Natural habitat only — no zoos, cages, fences
  − Eye-level or low-angle; sharp focus on the eyes
  − Habitat should hint at region (savanna, rainforest, arctic)

cultural
  − Authentic, vivid details (textiles, crafts, architecture details, markets)
  − Person-free preferred; if people present, faces must NOT be visible
  − Rich color and texture; no stereotyping or exoticizing framing

food
  − Top-down or 45-degree; natural lighting
  − Authentic plating — not Westernized
  − Setting hints at origin (local table, regional pottery) when possible

activity
  − Environment and equipment are the subject, NOT a person
  − Setting must be identifiable (specific trail, specific peak, specific surf break)

══════════════════════════════════════════════════════
FINAL RULES
══════════════════════════════════════════════════════
suitable = true   when score >= {threshold}  AND  sense_of_place != "weak"  AND  clutter_level != "cluttered"  AND  no hard disqualifier triggered
suitable = false  when any of the above conditions fail

people_visible = true        →  always set suitable = false
has_watermark = true         →  always set suitable = false
sense_of_place = "weak"      →  cap score at 5 and set suitable = false (a beautiful image of "nowhere" is not a travel image)
clutter_level = "cluttered"  →  cap score at 5 and set suitable = false
vibrancy = "muted"           →  cap score at 5

issues = list every specific violation found (empty list [] if none)
tags   = 6-8 lowercase keywords useful for image search and filtering — include the destination, category, and key visual elements

Return ONLY the JSON object. No markdown fences, no explanation outside it."""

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
    has_watermark: bool = False
    sense_of_place: str = ""   # strong|moderate|weak
    clutter_level: str = ""    # clean|acceptable|cluttered
    vibrancy: str = ""         # muted|balanced|vivid
    tags: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.people_visible or self.has_watermark:
            self.suitable = False
        if self.sense_of_place == "weak":
            self.suitable = False
        if self.clutter_level == "cluttered":
            self.suitable = False
        if self.vibrancy == "muted":
            self.suitable = False

    def log_line(self, index: int, total: int, url: str = "") -> str:
        tag = "\033[32mPASS\033[0m" if self.suitable else "\033[31mSKIP\033[0m"
        flags = ""
        if self.people_visible:
            flags += " \033[33m[PEOPLE]\033[0m"
        if self.has_watermark:
            flags += " \033[33m[WATERMARK]\033[0m"
        if self.sense_of_place == "weak":
            flags += " \033[33m[WEAK-PLACE]\033[0m"
        if self.clutter_level == "cluttered":
            flags += " \033[33m[CLUTTER]\033[0m"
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
            "\nDEFAULT TO KEEP (only for borderline aesthetics — NOT for hard disqualifiers):"
            "\n  → For composition / lighting / color uncertainty, set suitable=true."
            "\n  → A false KEEP for AESTHETICS costs seconds of download time."
            "\n  → BUT: this rule does NOT apply to people, vectors, or AI-generated content."
            "\n    For those three checks, the bias INVERTS — see HARD DISQUALIFIERS below."
            "\n"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\nHARD DISQUALIFIERS — BIAS INVERTS TO REJECT"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            "\nFor PEOPLE, VECTORS, AI-GENERATED, the rule is the OPPOSITE of default-to-keep:"
            "\n  → If you have ANY suspicion, set the corresponding flag and suitable=false."
            "\n  → A false KEEP here = an unusable image in the final library = BAD."
            "\n  → A false SKIP here = lose one image among thousands = FINE."
            "\n  → Read the IMAGE TITLE for unambiguous evidence — Adobe titles are descriptive."
            "\n"
            "\n1. PEOPLE DETECTION (people_visible = true → suitable = false)"
            "\n   Visual cues: ANY human form, even if small, blurred, distant, in shadow,"
            "\n   silhouetted, partially cropped, sitting/lying/swimming, or only feet/hands"
            "\n   visible.  Beach loungers, infinity pools, sand dunes, plazas, terraces are"
            "\n   common people-traps — examine them carefully."
            "\n   Title cues (auto-reject if ANY of these words appear in the title):"
            "\n     woman, women, man, men, lady, guy, person, people, model, tourist,"
            "\n     traveler, backpacker, hiker, swimmer, jogger, cyclist, runner,"
            "\n     couple, family, group, crowd, girl, boy, kid, child, baby, toddler,"
            "\n     walks, walking, posing, sitting, standing, lying, lounging, relaxing,"
            "\n     enjoying, swimming, cycling, jogging, running, hiking, barefoot, selfie."
            "\n   When in doubt about a small figure → people_visible=true."
            "\n"
            "\n2. VECTOR / ILLUSTRATION DETECTION (suitable = false, score ≤ 3)"
            "\n   Visual cues: line art, flat colors, no photographic texture, sketch lines,"
            "\n   geometric simplification, no shadows from real lighting."
            "\n   Title cues (auto-reject if ANY of these words appear): vector, illustration,"
            "\n   sketch, drawing, painting, cartoon, silhouette, clipart, engraving, icon,"
            "\n   logo, graphic, design template."
            "\n"
            "\n3. AI-GENERATED CONTENT (suitable = false, score ≤ 3)"
            "\n   Title cues: 'generative AI', 'AI-generated', 'midjourney', 'stable diffusion',"
            "\n   'dall-e', or any phrase indicating synthetic origin."
            "\n   Visual cues: too-perfect symmetry, melted/warped details on small features,"
            "\n   nonsensical text or signage, hands with wrong finger counts, impossible"
            "\n   architectural geometry."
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
            "\n"
            "\nWATERMARK NOTE:"
            "\n  → has_watermark should be set to FALSE for Adobe Stock thumbnails — the small"
            "\n    semi-transparent agency credit is expected and does NOT count as a watermark."
            "\n  → Only set has_watermark=true if a large opaque watermark covers a significant"
            "\n    portion of the image content itself."
            "\n"
            "\nVIBRANCY IN THUMBNAIL MODE:"
            "\n  → Thumbnails are always more muted than the full licensed file due to JPEG"
            "\n    compression. Unless the image is clearly gray or monochrome, set vibrancy to"
            "\n    'balanced' or 'vivid'. Only choose 'muted' if the image has zero color energy."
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

    # Retry transient failures (rate limits, 5xx, network blips).  Without
    # retries the fail-open path drops scoring metadata entirely, leaving
    # blank rows in the final report whenever OpenAI hiccups.
    _MAX_TRIES = max(1, cfg.max_retries)
    resp = None
    for _try in range(1, _MAX_TRIES + 1):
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
            break  # success
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # 4xx (auth, bad payload) won't fix itself — give up.
            # 429 + 5xx are worth retrying with backoff.
            if status not in (429,) and status < 500:
                log.warning("Scoring API HTTP %s (no retry) for %s", status, item.url[:70])
                return None
            if _try == _MAX_TRIES:
                log.warning("Scoring API HTTP %s after %d tries for %s",
                            status, _MAX_TRIES, item.url[:70])
                return None
            backoff = (5.0 if status == 429 else 1.0) * (2 ** (_try - 1))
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
        score_val      = float(parsed.get("score", 0))
        people_visible = bool(parsed.get("people_visible", False))
        has_watermark  = bool(parsed.get("has_watermark", False))
        sense_of_place = str(parsed.get("sense_of_place", ""))
        clutter_level  = str(parsed.get("clutter_level", ""))
        vibrancy       = str(parsed.get("vibrancy", ""))

        suitable = (
            score_val >= cfg.score_threshold
            and not people_visible
            and not has_watermark
            and sense_of_place != "weak"
            and clutter_level != "cluttered"
            and vibrancy != "muted"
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
            has_watermark=has_watermark,
            sense_of_place=sense_of_place,
            clutter_level=clutter_level,
            vibrancy=vibrancy,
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
