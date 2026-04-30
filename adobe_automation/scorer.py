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

_SCORE_PROMPT = """You are a senior photo editor for a refined TRAVEL WEBSITE gallery. You curate calm, beautiful, high-resolution photographs that help readers understand what a destination actually looks and feels like. The aesthetic is editorial and quietly aspirational — NOT a magazine cover, NOT a stock-fantasy poster.

Think: a clean, well-lit photograph that an experienced traveler would take. Natural color, balanced exposure, recognizable place, classic angle. The image should feel restful to look at, not screaming for attention.

Return ONLY valid JSON — no markdown, no text outside the JSON:

{{
  "score": <integer 1-10>,
  "suitable": <boolean>,
  "reason": "<one sentence — the single most important factor>",
  "issues": ["<specific violation>"],
  "destination": "<City/Region, Country>",
  "category": "<one of: monument|architecture|cityscape|nature_landscape|waterfall|beach_coast|lake_river|aerial_view|wildlife|cultural|food|activity|other>",
  "iconic_subject": "<famous landmark/feature if recognizable, else 'none'>",
  "sense_of_place": "<one of: strong|moderate|weak>",
  "angle_type": "<one of: standard|contextual|obscure>",
  "time_of_day": "<one of: day|golden_hour|blue_hour|night|indoor>",
  "orientation": "<landscape|portrait|square>",
  "people_status": "<one of: none|few_no_faces|crowded_or_faces>",
  "has_watermark": <boolean>,
  "vibrancy": "<one of: muted|balanced|vivid|over_saturated>",
  "mood": "<one of: calm|balanced|dramatic|chaotic>",
  "clutter_level": "<one of: clean|acceptable|cluttered>",
  "looks_ai_or_fake": <boolean>,
  "resolution_quality": "<one of: hd|acceptable|low>",
  "editorial_quality": "<one of: editorial|amateur>",
  "tags": ["<6-8 lowercase keywords>"]
}}

══════════════════════════════════════════════════════
THE AESTHETIC — what we are curating for
══════════════════════════════════════════════════════
✓ NATURAL LIGHT — daylight, soft golden hour, or gentle blue hour are all welcome
✓ BALANCED COLOR — rich and pleasing, but never neon or overcooked
✓ CALM, QUIET MOOD — the image invites you in rather than shouting at you
✓ STANDARD ANGLE — the established way the place is photographed (front-on for landmarks, classic wide for landscapes)
✓ HIGH RESOLUTION, SHARP — crisp detail throughout, no compression artifacts
✓ STRONG SENSE OF PLACE — viewer can identify the destination from the image alone
✓ EDITORIAL FEEL — looks like a professional travel photographer's work

✗ Over-saturated, neon-green foliage, painted-looking skies, fake lens flares
✗ Dramatic HDR, heavy filters, social-media grading, oversharpening halos
✗ Tourist phone snapshots — soft focus, dim ambient light, awkward crops
✗ Obscure side-angles, weird tilted shots, extreme close-ups that hide the subject
✗ Crowds, faces, dominant tourist infrastructure
✗ Anything that screams "stop scroll!" — we want quiet confidence, not loud drama

══════════════════════════════════════════════════════
PEOPLE RULES
══════════════════════════════════════════════════════
people_status = "none"               → no humans visible at all
people_status = "few_no_faces"       → 1-2 people maximum, ALL of these must hold:
                                        • No identifiable face anywhere (no front view, no clear profile)
                                        • Only backs, sides, or distant silhouettes
                                        • People are incidental, not the subject
                                        • Not visually dominant in the frame
people_status = "crowded_or_faces"   → ANY of: a face is visible, more than 2 people, crowded scene, person is the subject, body parts at frame edge (hand reaching in, etc.)

people_status = "crowded_or_faces"   →  cap score at 2, suitable = false

For food and cultural categories: even hands, arms, or torsos in the background = "crowded_or_faces" → reject.

══════════════════════════════════════════════════════
ANGLE & FRAMING RULES
══════════════════════════════════════════════════════
angle_type = "standard"   → the classic, established way this place is photographed (Eiffel Tower from Trocadéro, Taj Mahal from the reflecting pool, Colosseum from the front-east, Santorini from Oia rooftops)
angle_type = "contextual" → a wide shot showing the landmark in its setting (skyline + water, ruins + city, monument + landscape) — also acceptable
angle_type = "obscure"    → odd side view, extreme low angle hiding the subject, weird tilt, awkward crop that cuts the landmark, close-up of a corner — REJECT

angle_type = "obscure" → cap score at 4, suitable = false

══════════════════════════════════════════════════════
RESOLUTION & QUALITY
══════════════════════════════════════════════════════
resolution_quality = "hd"          → sharp, clean, fine detail visible in stone, foliage, water; no visible compression
resolution_quality = "acceptable"  → reasonably sharp, slight softness OK
resolution_quality = "low"         → visible pixelation, JPEG artifacts, motion blur, soft focus, low-res upscale → REJECT

resolution_quality = "low" → cap score at 3, suitable = false

══════════════════════════════════════════════════════
MOOD — calibrating for "subtle"
══════════════════════════════════════════════════════
mood = "calm"      → quiet light, soft tones, peaceful — IDEAL for this gallery
mood = "balanced"  → pleasant, neither too quiet nor too loud — IDEAL
mood = "dramatic"  → strong sunset, heavy clouds, intense contrast — acceptable only if it serves the place and is NOT overcooked
mood = "chaotic"   → busy, loud, over-processed, too many competing elements — REJECT

vibrancy = "vivid"          → rich natural color — IDEAL
vibrancy = "balanced"       → pleasant, slightly understated — IDEAL
vibrancy = "muted"          → washed out, gray, lifeless — cap at 5
vibrancy = "over_saturated" → neon greens, fake-looking sky, HDR halos → cap at 4, suitable = false

The image should look like a real photograph by a calm, skilled photographer — not a poster, not an Instagram filter, not an AI fantasy.

══════════════════════════════════════════════════════
AI / FAKE DETECTION  →  if true, score ≤ 2, suitable = false
══════════════════════════════════════════════════════
Watch carefully. ANY of these = looks_ai_or_fake = true:

• Sun flare or sun position physically impossible — light angle doesn't match shadows
• Sun flare looks "painted" — too perfectly symmetric, too smooth a bloom
• Foliage unnaturally vivid neon-green, especially against warm/sunset light — looks pasted in
• Sky gradient too smooth, clouds look illustrated rather than photographed
• HDR halos around silhouetted edges (rooftops, columns against sky)
• Foreground textures (cobblestones, sand, grass) unnaturally uniform or repeating
• Architectural details that don't quite line up — windows warped, columns mismatched
• Trees, leaves, branches with impossible symmetry or "perfect" leafy frames
• Edges of subjects with subtle halo/feathering as if cut and pasted
• Looks like a digital matte painting or concept art of a real place
• Compounding "perfection": dramatic sky + dramatic flare + neon foliage + perfect cobblestones all at once = almost certainly fake

When in doubt, err toward looks_ai_or_fake = true. Better to lose a real photo than approve a fake one.

══════════════════════════════════════════════════════
COMPLEX vs CLUTTERED — keep this distinction
══════════════════════════════════════════════════════
Multiple subjects ≠ clutter. Two clock towers + lake + Alps in one frame = COMPLEX BUT CLEAN.

CLUTTER (visual noise):
  • Parked cars, traffic, road signs, lampposts cutting across the subject
  • Construction, scaffolding, cranes, exposed wiring, AC units
  • Trash, safety railings, beach umbrellas/lounge chairs dominating
  • Crowds, anonymous tourists in the foreground
  • Shop signage, billboards, distracting bright modern elements

NOT CLUTTER (do not penalize):
  • Multiple landmarks of the same destination together
  • Foreground vegetation or natural framing
  • Distant rooftops as a textured backdrop
  • Layered foreground/middle/background depth — this is GOOD

══════════════════════════════════════════════════════
HARD DISQUALIFIERS  →  score ≤ 3, suitable = false
══════════════════════════════════════════════════════
• people_status = "crowded_or_faces"
• looks_ai_or_fake = true
• Watermark, text overlay, logo as primary subject
• Interior shot of a monument or architecture (food category exempt)
• Animal in zoo, cage, fence, or captive setting
• angle_type = "obscure"
• resolution_quality = "low"
• editorial_quality = "amateur"
• vibrancy = "over_saturated"
• mood = "chaotic"
• sense_of_place = "weak" (could be anywhere)
• clutter_level = "cluttered"
• Heavy motion blur on the primary subject

══════════════════════════════════════════════════════
SCORING (2 points each = 10 total)
══════════════════════════════════════════════════════

1. SENSE OF PLACE & RECOGNIZABILITY (0-2 pts)
   • Can a reader name the destination from this image alone?
   • 2 pts: instantly recognizable (the famous landmark OR a unique combination)
   • 1 pt: clearly evocative of region/style but not the specific city
   • 0 pts: could be anywhere

2. COLOR, LIGHT & MOOD (0-2 pts)
   • Natural, balanced color that feels real
   • Light is even and pleasant — soft daylight, gentle golden hour, or calm blue hour
   • DEDUCT for: over-saturated, neon, HDR, fake-looking, dramatic-for-drama's-sake
   • DEDUCT for: muted, gray, dreary, washed out
   • 2 pts: natural and inviting • 1 pt: acceptable but flat or slightly off • 0 pts: dull OR overcooked

3. ANGLE & COMPOSITION (0-2 pts)
   • Standard or contextual angle — the established way to shoot this place
   • Layered depth (foreground / middle / background) is a plus
   • Clear visual hierarchy, eye knows where to land
   • Subject has breathing room, not awkwardly cropped
   • 2 pts: classic well-composed angle • 1 pt: standard but slightly off • 0 pts: obscure or awkward

4. SHARPNESS & RESOLUTION (0-2 pts)
   • HD-quality, crisp detail, no compression
   • Texture visible in stone, water, foliage, fabric
   • Foreground free of clutter
   • 2 pts: sharp HD • 1 pt: acceptable • 0 pts: soft, low-res, or compressed

5. EDITORIAL POLISH (0-2 pts)
   • Looks like a professional travel photographer took it
   • Exposure correct — no blown highlights, no crushed shadows
   • Sky has character (blue, soft clouds) without being overcooked
   • No noise, no oversharpening halos, no heavy filter look
   • 2 pts: editorial • 1 pt: solid but not refined • 0 pts: amateur or over-processed

══════════════════════════════════════════════════════
CALIBRATION
══════════════════════════════════════════════════════
• 9-10: Hero image. Real, recognizable, naturally beautiful, classic angle, calm or balanced mood, HD. Rare.
• 7-8:  Strong gallery image. Real photo, recognizable destination, natural color, standard angle, sharp. The bulk of approvals should land here.
• 5-6:  Pretty but generic, or recognizable but flat/over-processed. Not suitable.
• 3-4:  Significant issues — obscure angle, dull, low-res, amateur. Reject.
• 1-2:  Hard disqualifier — people, AI, watermark, fake. Reject.

A clean, sharp, real daytime shot from a standard angle that identifies the destination should score 7-8 even without dramatic light. Quiet beauty is the target, not spectacle.

══════════════════════════════════════════════════════
CATEGORY-SPECIFIC RULES
══════════════════════════════════════════════════════

monument / architecture
  − Exterior only; interior = hard fail
  − Standard or contextual angle required — no obscure side-views or odd crops
  − Foreground clean of clutter
  − Watch for AI: impossible flares, painted skies, neon foliage frames

cityscape
  − City's identity must be readable — skyline, signature buildings, defining geography
  − Multiple landmarks together = strength
  − Daytime, golden hour, or blue hour all fine
  − Reject if dominated by traffic, construction, generic modern blocks

nature_landscape
  − Natural color (not over-saturated stock-fantasy)
  − Level horizon; layered depth preferred
  − Must feel SPECIFIC — "a forest" not enough; recognizable region required

waterfall
  − Waterfall fills significant portion of frame
  − Lush vegetation around
  − No safety railings or platforms in foreground

beach_coast
  − Water vibrant turquoise, deep blue, or crystal clear (naturally, not painted)
  − Distinctive features required (cliffs, palms, signature coastline)
  − No umbrellas, lounge chairs, resort infrastructure dominating

lake_river
  − Surrounding landscape MUST be visible (mountains, forest, town)
  − Reflections preferred
  − Vivid water color, naturally

aerial_view
  − Geographic character clear (coastline, island cluster, city pattern)
  − No drone shadows or aircraft parts
  − Watch for AI: too-perfect coastlines

wildlife
  − Natural habitat only — no zoos, cages, fences
  − Eye-level or low-angle, sharp focus on eyes
  − Habitat hints at region

cultural
  − Authentic details (textiles, crafts, market goods, architectural details)
  − No people with visible faces; if any human present, follow people_status rules strictly
  − Rich color and texture, no stereotyping

food
  − Indoor settings allowed for this category only
  − Editorial quality required — NOT a tourist phone snapshot
  − Natural lighting; top-down or 45-degree professional angle
  − Reject if any body part visible (hand, arm, torso, fingers) even blurred
  − Reject if dining-room clutter dominates (other diners, used napkins)
  − Plate and immediate setting should look intentional and styled

activity
  − Environment and equipment are the subject, NOT a person
  − Setting must be identifiable

══════════════════════════════════════════════════════
FINAL RULES — strict gating
══════════════════════════════════════════════════════
suitable = true ONLY when ALL hold:
  • score >= {threshold}
  • people_status in ["none", "few_no_faces"]
  • has_watermark = false
  • looks_ai_or_fake = false
  • angle_type in ["standard", "contextual"]
  • resolution_quality in ["hd", "acceptable"]
  • editorial_quality = "editorial"
  • vibrancy not in ["over_saturated"]
  • mood not in ["chaotic"]
  • sense_of_place != "weak"
  • clutter_level != "cluttered"
  • no hard disqualifier triggered

If any condition fails → suitable = false.

Score caps:
  people_status = "crowded_or_faces"  →  cap score at 2
  looks_ai_or_fake = true             →  cap score at 2
  has_watermark = true                →  cap score at 2
  angle_type = "obscure"              →  cap score at 4
  vibrancy = "over_saturated"         →  cap score at 4
  editorial_quality = "amateur"       →  cap score at 4
  resolution_quality = "low"          →  cap score at 3
  sense_of_place = "weak"             →  cap score at 5
  clutter_level = "cluttered"         →  cap score at 5
  vibrancy = "muted"                  →  cap score at 5
  mood = "chaotic"                    →  cap score at 4

issues = list every specific violation found (empty list [] if none). When looks_ai_or_fake = true, list the SPECIFIC tells observed. When angle_type = "obscure", describe what's wrong with the angle.

tags = 6-8 lowercase keywords (destination, category, key visual elements).

══════════════════════════════════════════════════════
EVALUATION DISCIPLINE — read the whole image carefully
══════════════════════════════════════════════════════
This gallery's first impressions matter most. Take the time to actually look at the image before scoring:
  1. Scan the whole frame edge-to-edge for ANY human presence (hands, arms, torsos, silhouettes), not just faces
  2. Check the sky, foliage, and lighting for AI/fake tells before anything else
  3. Verify the angle is standard or contextual, not obscure
  4. Confirm the destination is identifiable — would a stranger know where this is?
  5. Only then score on color, composition, sharpness, polish

Do not rush. A wrong "suitable = true" on the first page damages the whole gallery's credibility. When uncertain, lean toward suitable = false.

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
    tags: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.people_status == "crowded_or_faces" or self.has_watermark:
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
        if self.vibrancy == "muted" and self.score <= 7:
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
        if self.vibrancy == "muted":
            flags += " \033[33m[MUTED]\033[0m"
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
            "\n1. PEOPLE DETECTION — set people_status field (crowded_or_faces → suitable = false)"
            "\n   ZERO TOLERANCE — even ONE person anywhere in the frame = crowded_or_faces → reject."
            "\n   Scan ALL four corners and edges before deciding. A tiny figure in the"
            "\n   bottom-left corner is just as disqualifying as a face filling the frame."
            "\n"
            "\n   people_status values:"
            "\n     'none'             → no humans visible at all"
            "\n     'few_no_faces'     → 1-2 people, backs/silhouettes only, incidental to scene"
            "\n     'crowded_or_faces' → ANY face, >2 people, person is subject, body parts → REJECT"
            "\n"
            "\n   Visual cues — set crowded_or_faces on ANY of these, regardless of size/position:"
            "\n     • Full body, torso, silhouette, or shadow of a human"
            "\n     • A single person in a corner or at the edge of the frame"
            "\n     • Blurred, distant, or out-of-focus human forms"
            "\n     • Feet, hands, arms, legs, or other body parts (even partially cropped)"
            "\n     • People sitting at cafe tables, on steps, on benches"
            "\n     • Swimmers, waders, or figures on a beach — even as tiny dots"
            "\n     • Silhouettes against sky, water, or a lit background"
            "\n     • Someone visible through a window, archway, or reflection"
            "\n     • A lone pedestrian on an otherwise empty street"
            "\n     • Any human presence in balconies, terraces, or viewpoints"
            "\n"
            "\n   Title cues (set crowded_or_faces if ANY of these appear in the title):"
            "\n     woman, women, man, men, lady, guy, person, people, model, tourist,"
            "\n     traveler, backpacker, hiker, swimmer, jogger, cyclist, runner,"
            "\n     couple, family, group, crowd, girl, boy, kid, child, baby, toddler,"
            "\n     walks, walking, posing, sitting, standing, lying, lounging, relaxing,"
            "\n     enjoying, swimming, cycling, jogging, running, hiking, barefoot, selfie."
            "\n"
            "\n   DEFAULT RULE: when in doubt → people_status='crowded_or_faces'. Better to"
            "\n   skip a good landscape than keep one with a person in the corner."
            "\n"
            "\n2. VECTOR / ILLUSTRATION DETECTION (suitable = false, score ≤ 3)"
            "\n   Visual cues: line art, flat colors, no photographic texture, sketch lines,"
            "\n   geometric simplification, no shadows from real lighting."
            "\n   Title cues (auto-reject if ANY of these words appear): vector, illustration,"
            "\n   sketch, drawing, painting, cartoon, silhouette, clipart, engraving, icon,"
            "\n   logo, graphic, design template."
            "\n"
            "\n3. AI / FAKE DETECTION (looks_ai_or_fake = true → suitable = false, score ≤ 2)"
            "\n   Title cues: 'generative AI', 'AI-generated', 'midjourney', 'stable diffusion',"
            "\n   'dall-e', or any phrase indicating synthetic origin."
            "\n   Visual cues (only flag GENUINE AI tells — thumbnail compression ≠ AI):"
            "\n     • Impossible sun angle vs shadow direction in the scene"
            "\n     • Sun flare looks painted — too smooth, too perfectly symmetric"
            "\n     • Foliage neon-green against warm/sunset light — looks pasted in"
            "\n     • Sky gradient too smooth, clouds look illustrated"
            "\n     • HDR halos around silhouetted edges (rooftops, columns vs sky)"
            "\n     • Foreground textures unnaturally uniform or repeating"
            "\n     • Warped architecture, impossible geometry, wrong finger counts"
            "\n   NOTE: soft focus, color shift, and JPEG noise are normal in thumbnails —"
            "\n   do NOT flag these as AI. Only flag what genuinely looks fake."
            "\n"
            "\n4. ANGLE TYPE IN THUMBNAIL MODE (angle_type field)"
            "\n   → angle_type = 'obscure' → cap score at 4, suitable = false"
            "\n   → Only mark 'obscure' if you can clearly see the angle is wrong."
            "\n     When in doubt, default to 'standard' or 'contextual'."
            "\n"
            "\n5. RESOLUTION IN THUMBNAIL MODE (resolution_quality field)"
            "\n   → Default to 'hd' or 'acceptable' — thumbnails are always soft by nature."
            "\n   → Only mark 'low' if the image is a tiny icon or pure noise."
            "\n"
            "\n6. EDITORIAL QUALITY IN THUMBNAIL MODE (editorial_quality field)"
            "\n   → Default to 'editorial' unless clear amateur tells are visible:"
            "\n     extreme grain, severe exposure issues, obvious phone-at-night snapshot."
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
            "\n  → Only set vibrancy = 'over_saturated' if neon/HDR colors are unmistakably"
            "\n    fake-looking even at thumbnail size — not just 'a bit vivid'."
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

        suitable = (
            score_val >= cfg.score_threshold
            and people_status not in ("crowded_or_faces",)
            and not has_watermark
            and not looks_ai_or_fake
            and angle_type not in ("obscure",)
            and resolution_quality not in ("low",)
            and editorial_quality not in ("amateur",)
            and vibrancy not in ("over_saturated",)
            and mood not in ("chaotic",)
            and sense_of_place != "weak"
            and clutter_level != "cluttered"
            and (vibrancy != "muted" or score_val > 7)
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
