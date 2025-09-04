from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, validator
from typing import List, Optional
import base64, io, time, os, asyncio
import pytesseract
from PIL import Image, UnidentifiedImageError, Image as PILImage

app = FastAPI(title="OCR Service", version="1.1.0")

# -------- Security & resource limits --------
MAX_B64_BYTES = int(os.getenv("MAX_B64_BYTES", 10_000_000))  # ~10 MB base64 string
MAX_IMAGE_PIXELS = int(os.getenv("MAX_IMAGE_PIXELS", 40_000_000))  # 40MP guardrail
OCR_TIMEOUT_SEC = int(os.getenv("OCR_TIMEOUT_SEC", 15))  # per-call timeout
MAX_CONCURRENCY = int(os.getenv("MAX_CONCURRENCY", 4))   # in-flight OCR calls
ALLOWED_LANGS = set((os.getenv("ALLOWED_LANGS", "eng")).split("+"))  # e.g. "eng+spa+deu"
ALLOWED_PSM = {0,1,2,3,4,5,6,7,8,9,10,11,12,13}
ALLOWED_OEM = {0,1,2,3}

sem = asyncio.Semaphore(MAX_CONCURRENCY)

# Pillow decompression-bomb limit
PILImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# CORS is OFF by default; enable only if you need browser access
if os.getenv("ENABLE_CORS", "0") == "1":
    app.add_middleware(
        CORSMiddleware,
        allow_origins=os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if os.getenv("CORS_ALLOW_ORIGINS") else [],
        allow_credentials=False,
        allow_methods=["POST","GET"],
        allow_headers=["Content-Type"],
    )

class OCRRequest(BaseModel):
    image_b64: str = Field(..., description="Base64-encoded image or data URL")
    lang: str = Field("eng", description="Tesseract languages, '+'-joined, must be allowed")
    psm: Optional[int] = Field(None, description="Page segmentation mode")
    oem: Optional[int] = Field(None, description="OCR engine mode (0-3)")

    @validator("image_b64")
    def limit_b64_size(cls, v: str):
        if len(v) > MAX_B64_BYTES:
            raise ValueError("image_b64 too large")
        return v

    @validator("lang")
    def validate_langs(cls, v: str):
        # e.g. "eng+spa"
        parts = [p.strip() for p in v.split("+") if p.strip()]
        if not parts:
            raise ValueError("lang is empty")
        # All requested langs must be in ALLOWED_LANGS; allow wildcard '*' to skip check
        if "*" not in ALLOWED_LANGS:
            for p in parts:
                if p not in ALLOWED_LANGS:
                    raise ValueError(f"language '{p}' not allowed")
        return "+".join(parts)

    @validator("psm")
    def validate_psm(cls, v):
        if v is None: return v
        if v not in ALLOWED_PSM:
            raise ValueError("invalid psm")
        return v

    @validator("oem")
    def validate_oem(cls, v):
        if v is None: return v
        if v not in ALLOWED_OEM:
            raise ValueError("invalid oem")
        return v

class OCRWord(BaseModel):
    text: str
    conf: float
    left: int
    top: int
    width: int
    height: int

class OCRResponse(BaseModel):
    text: str
    words: List[OCRWord]
    lang: str
    duration_ms: int

@app.get("/health")
def health():
    # Liveness probe: process is up & tesseract discoverable
    try:
        ver = pytesseract.get_tesseract_version()
        return {"ok": True, "tesseract_version": str(ver)}
    except Exception as e:
        return {"ok": False, "error": "tesseract_unavailable"}

@app.get("/ready")
def ready():
    # Readiness (lightweight self-check; extend to verify langs exist)
    return {"ready": True, "max_concurrency": MAX_CONCURRENCY}

def _strip_data_url(b64: str) -> str:
    if ";base64," in b64:
        return b64.split(";base64,", 1)[1]
    return b64

def _decode_image(b64: str) -> Image.Image:
    try:
        raw = base64.b64decode(_strip_data_url(b64), validate=False)
    except Exception as e:
        raise HTTPException(status_code=400, detail="invalid_base64")

    # Quick precheck on raw length after decode (defense-in-depth)
    if len(raw) > (MAX_B64_BYTES * 3 // 4) + 1024:
        raise HTTPException(status_code=413, detail="image_too_large")

    try:
        # Verify without fully decoding all frames
        with Image.open(io.BytesIO(raw)) as im:
            im.verify()
        # Reopen to actual image object
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        # Pixel limit enforced via PILImage.MAX_IMAGE_PIXELS; simple sanity check too
        if img.width * img.height > MAX_IMAGE_PIXELS:
            raise HTTPException(status_code=413, detail="image_too_many_pixels")
        return img
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="unsupported_or_corrupt_image")
    except Image.DecompressionBombError:
        raise HTTPException(status_code=413, detail="image_too_many_pixels")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="image_decode_failed")

def _build_config(psm: Optional[int], oem: Optional[int]) -> str:
    parts = []
    if oem is not None:
        parts.append(f"--oem {oem}")
    if psm is not None:
        parts.append(f"--psm {psm}")
    return " ".join(parts)

@app.post("/ocr", response_model=OCRResponse)
async def ocr(req: OCRRequest):
    img = _decode_image(req.image_b64)
    config = _build_config(req.psm, req.oem)
    start = time.time()

    async with sem:
        try:
            # pytesseract supports timeouts (raises TesseractError on timeout)
            loop = asyncio.get_running_loop()
            # Run the blocking OCR in a thread to keep the event loop responsive
            def run_ocr():
                text = pytesseract.image_to_string(img, lang=req.lang, config=config, timeout=OCR_TIMEOUT_SEC)
                data = pytesseract.image_to_data(img, lang=req.lang, config=config,
                                                 output_type=pytesseract.Output.DICT,
                                                 timeout=OCR_TIMEOUT_SEC)
                return text, data

            text, data = await loop.run_in_executor(None, run_ocr)

            words: List[OCRWord] = []
            n = len(data.get("text", []))
            for i in range(n):
                t = (data["text"][i] or "").strip()
                conf_raw = data["conf"][i]
                conf = float(conf_raw) if conf_raw not in ("", "-1") else -1.0
                if t:
                    words.append(OCRWord(
                        text=t,
                        conf=conf,
                        left=int(data["left"][i]),
                        top=int(data["top"][i]),
                        width=int(data["width"][i]),
                        height=int(data["height"][i]),
                    ))

            dur = int((time.time() - start) * 1000)
            return OCRResponse(text=text, words=words, lang=req.lang, duration_ms=dur)

        except pytesseract.TesseractNotFoundError:
            raise HTTPException(status_code=500, detail="tesseract_not_found")
        except pytesseract.TesseractError as e:
            # Includes timeout or engine errors
            if "TIMEOUT" in str(e).upper():
                raise HTTPException(status_code=504, detail="ocr_timeout")
            raise HTTPException(status_code=500, detail="ocr_failed")
        except Exception:
            raise HTTPException(status_code=500, detail="internal_error")