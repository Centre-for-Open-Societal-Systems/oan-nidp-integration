"""Audit land-certificate images without changing Odoo data.

Run from the Odoo source directory, for example:

    AUDIT_OUTPUT_DIR=/tmp/land-certificate-audit \
    ./odoo-bin shell -c debian/odoo.conf -d odoo_dev --no-http \
    < custom_addons/openg2p-farmer-profile-dedup/scripts/audit_land_certificates.py

The script creates a CSV report and, when AUDIT_COPY=1, copies images into
good/, medium/, bad/, and errors/ folders. It never writes to Odoo records.

Dependencies in the Odoo Python environment:
    pip install opencv-python-headless pillow

Optional OCR:
    sudo apt-get install tesseract-ocr
    AUDIT_OCR=1 AUDIT_OCR_LANG=eng

Optional logo matching requires a small, tightly cropped reference image:
    AUDIT_LOGO_TEMPLATE=/path/to/logo.png
"""

import base64
import csv
import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path

try:
    import cv2
    import numpy as np
    from PIL import Image
except ImportError as error:
    raise RuntimeError(
        "Install opencv-python-headless, numpy, and pillow in the Odoo Python environment"
    ) from error


OUTPUT_DIR = Path(os.getenv("AUDIT_OUTPUT_DIR", "/tmp/land-certificate-audit"))
COPY_IMAGES = os.getenv("AUDIT_COPY", "1").lower() not in {"0", "false", "no"}
OCR_ENABLED = os.getenv("AUDIT_OCR", "0").lower() in {"1", "true", "yes"}
OCR_LANG = os.getenv("AUDIT_OCR_LANG", "eng")
LIMIT = int(os.getenv("AUDIT_LIMIT", "0")) or None
LOGO_TEMPLATE_PATH = os.getenv("AUDIT_LOGO_TEMPLATE")
CHECK_PHOTO = os.getenv("AUDIT_CHECK_PHOTO", "1").lower() in {"1", "true", "yes"}

# These are intentionally conservative starting points. Recalibrate after
# reviewing a sample of the generated CSV and folders.
MIN_WIDTH = int(os.getenv("AUDIT_MIN_WIDTH", "800"))
MIN_HEIGHT = int(os.getenv("AUDIT_MIN_HEIGHT", "600"))
BLUR_BAD = float(os.getenv("AUDIT_BLUR_BAD", "35"))
BLUR_MEDIUM = float(os.getenv("AUDIT_BLUR_MEDIUM", "90"))


def decode_file(storage_file):
    value = storage_file.data
    if not value:
        return None
    if isinstance(value, str):
        value = value.encode()
    return base64.b64decode(value)


def document_boundary_score(gray):
    """Estimate how much of the image is occupied by a paper boundary.

    This is a signal, not proof. A paper photographed without a visible border
    is reported as uncertain rather than automatically rejected.
    """
    edges = cv2.Canny(gray, 50, 150)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    image_area = gray.shape[0] * gray.shape[1]
    best_ratio = 0.0
    rectangular = False
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:20]:
        area = cv2.contourArea(contour)
        if area < image_area * 0.10:
            continue
        perimeter = cv2.arcLength(contour, True)
        approximation = cv2.approxPolyDP(contour, 0.03 * perimeter, True)
        x, y, width, height = cv2.boundingRect(contour)
        ratio = (width * height) / image_area
        if ratio > best_ratio:
            best_ratio = ratio
            rectangular = 4 <= len(approximation) <= 6
    return best_ratio, rectangular


def logo_match(image, template_path):
    if not template_path:
        return None
    template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
    if template is None:
        return None
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    scale = min(1.0, 500 / max(template.shape))
    if scale != 1.0:
        template = cv2.resize(template, None, fx=scale, fy=scale)
    if template.shape[0] > gray.shape[0] or template.shape[1] > gray.shape[1]:
        return 0.0
    return float(cv2.minMaxLoc(cv2.matchTemplate(gray, template, cv2.TM_CCOEFF_NORMED))[1])


def detect_photo(image):
    """Detect a face-like photo using OpenCV's bundled classical detector."""
    cascade_path = getattr(cv2, "data", None)
    if not cascade_path:
        return None
    cascade = cv2.CascadeClassifier(
        str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
    )
    if cascade.empty():
        return None
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(35, 35))
    return len(faces) > 0


def ocr_text(path):
    if not OCR_ENABLED:
        return "", None
    try:
        result = subprocess.run(
            ["tesseract", str(path), "stdout", "-l", OCR_LANG, "--psm", "6"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", None
    text = " ".join(result.stdout.split())
    return text, len(text)


def inspect(storage_file):
    raw = decode_file(storage_file)
    if not raw:
        return {"status": "invalid_file", "reason": "empty_data"}

    try:
        pil_image = Image.open(io.BytesIO(raw))
        pil_image.verify()
        image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("OpenCV could not decode image")
    except Exception as error:
        return {"status": "invalid_file", "reason": str(error)}

    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blur = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    brightness = float(gray.mean())
    contrast = float(gray.std())
    boundary_ratio, rectangular = document_boundary_score(gray)
    dark_ratio = float(np.mean(gray < 25))
    bright_ratio = float(np.mean(gray > 245))

    score = 100.0
    reasons = []
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        score -= 30
        reasons.append("low_resolution")
    if blur < BLUR_BAD:
        score -= 35
        reasons.append("very_blurry")
    elif blur < BLUR_MEDIUM:
        score -= 18
        reasons.append("blurry")
    if brightness < 45 or brightness > 220:
        score -= 15
        reasons.append("poor_exposure")
    if contrast < 25:
        score -= 12
        reasons.append("low_contrast")
    if dark_ratio > 0.35:
        score -= 10
        reasons.append("mostly_dark")
    if bright_ratio > 0.65:
        score -= 10
        reasons.append("mostly_blank_or_overexposed")
    if boundary_ratio and boundary_ratio < 0.55:
        score -= 15
        reasons.append("possible_cropped_or_partial_paper")
    elif boundary_ratio == 0:
        reasons.append("paper_boundary_uncertain")
    if not rectangular and boundary_ratio > 0.70:
        reasons.append("paper_boundary_uncertain")

    logo_score = logo_match(image, LOGO_TEMPLATE_PATH)
    if LOGO_TEMPLATE_PATH and (logo_score is None or logo_score < 0.55):
        reasons.append("logo_not_detected")

    photo_detected = detect_photo(image) if CHECK_PHOTO else None
    if CHECK_PHOTO and photo_detected is False:
        reasons.append("photo_not_detected")

    if score >= 70:
        status = "good"
    elif score >= 45:
        status = "medium"
    else:
        status = "bad"

    return {
        "status": status,
        "score": round(max(0, min(100, score)), 2),
        "width": width,
        "height": height,
        "blur_score": round(blur, 2),
        "brightness": round(brightness, 2),
        "contrast": round(contrast, 2),
        "paper_boundary_ratio": round(boundary_ratio, 4),
        "logo_match_score": None if logo_score is None else round(logo_score, 4),
        "photo_detected": photo_detected,
        "reasons": ";".join(dict.fromkeys(reasons)),
    }


def copy_image(storage_file, result, raw):
    if not COPY_IMAGES or result["status"] not in {"good", "medium", "bad"}:
        return ""
    digest = hashlib.sha1(raw).hexdigest()[:12]
    filename = f"land_{storage_file.id}_{digest}_{storage_file.name or 'image'}"
    destination = OUTPUT_DIR / result["status"] / filename
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(raw)
    return str(destination)


OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
for bucket in ("good", "medium", "bad", "errors"):
    (OUTPUT_DIR / bucket).mkdir(exist_ok=True)

rows = []
land_model = env["g2p.land.information"].sudo()
lands = land_model.search([("land_certificate", "!=", False)], order="id")
if LIMIT:
    lands = lands[:LIMIT]

for land in lands:
    storage_file = land.land_certificate
    raw = decode_file(storage_file)
    result = inspect(storage_file)
    result.update(
        land_information_id=land.id,
        partner_id=land.partner_id.id,
        farmer_id=land.farmer_id or "",
        certificate_id=storage_file.id,
        certificate_name=storage_file.name or "",
        copied_path="",
    )
    if raw and result["status"] in {"good", "medium", "bad"}:
        result["copied_path"] = copy_image(storage_file, result, raw)
    rows.append(result)

fieldnames = [
    "land_information_id", "partner_id", "farmer_id", "certificate_id",
    "certificate_name", "status", "score", "width", "height", "blur_score",
    "brightness", "contrast", "paper_boundary_ratio", "logo_match_score",
    "photo_detected", "reasons", "copied_path", "reason",
]
with (OUTPUT_DIR / "land_certificate_audit.csv").open("w", newline="", encoding="utf-8") as output:
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)

from collections import Counter
counts = Counter(row["status"] for row in rows)
print(f"output_dir={OUTPUT_DIR}")
print(f"processed={len(rows)}")
print("counts=" + ",".join(f"{key}:{counts[key]}" for key in ("good", "medium", "bad", "invalid_file")))
print(f"report={OUTPUT_DIR / 'land_certificate_audit.csv'}")
