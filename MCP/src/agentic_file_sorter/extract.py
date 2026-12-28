"""Extraction backends.

Xberg is the workhorse: one call per file yields content, metadata, keywords,
detected languages and tables across 107 formats, auto-OCRs scanned PDFs and
images, and caches by file+config so re-extraction is free. That makes text a
cheap commodity here and changes the economics of the whole pipeline.

Division of labour:

  xberg      anything with a text layer, or that OCR can give one to:
             PDFs, Office, email (.eml/.msg/.pst), HTML, notebooks, archives,
             ebooks, data files, scans, photographed pages.
  vision LLM images xberg returns no usable text for: photographs, UI
             screenshots, artwork, renders, unlabelled diagrams.
  exiftool   metadata across the whole tree, including files neither of the
             above can parse. Persistent -stay_open process, tag whitelist.

Rules that survive from the first cut:

* Raw file text never leaves this module. Tools return structured evidence.
* The model is never asked what a file belongs with.
* Where xberg has already produced text, the LLM is prompted with that text
  rather than rendered page images -- a page of plain text costs a fraction of
  a 1024px render for a 4b model, and it reads better.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx

from .config import CONFIG
from .schemas import DocType, FileEvidence

# --------------------------------------------------------------- constants

EXIF_TAGS = [
    "-FileType", "-MIMEType", "-FileSize#", "-FileModifyDate", "-FileCreateDate",
    "-Title", "-Subject", "-Keywords", "-Author", "-Creator", "-Producer",
    "-CreateDate", "-ModifyDate", "-PageCount", "-DocumentID",
    "-ImageWidth", "-ImageHeight", "-Make", "-Model", "-LensModel",
    "-GPSLatitude", "-GPSLongitude", "-Software", "-Duration", "-Encoder",
    "-Artist", "-Album", "-Comment", "-UserComment",
]

IMAGE_EXT = {
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "tiff", "tif", "heic", "heif",
    "avif", "jp2", "j2k", "svg",
}

# Extensions xberg parses. Anything outside this goes metadata-only; there is
# no point paying for an extraction attempt that will fail.
# For images, also what the photographer or a cataloguing tool wrote: MWG
# reconciles EXIF ImageDescription, IPTC Caption and XMP dc:description (and
# IPTC Keywords with XMP dc:subject) into one Description and one Keywords.
IMAGE_TEXT_TAGS = ["-use", "MWG", "-MWG:Description", "-MWG:Keywords", "-Headline"]

# Captions cameras write by themselves, which say nothing about the picture.
_CAMERA_WORDS = set("""olympus sony nikon canon kodak fujifilm fuji panasonic pentax minolta
samsung leica ricoh casio sigma apple iphone huawei xiaomi google pixel digital camera dsc
picture image photo jpeg jpg exif default untitled corel camera""".split())


def described_by_metadata(tags: dict[str, Any]) -> tuple[str, list[str]] | None:
    """(subject, keywords) when an image's own metadata says what it shows:
    a real description or title, or at least two keywords. None otherwise;
    'OLYMPUS DIGITAL CAMERA' is not a description."""
    flat = {k.split(":")[-1]: v for k, v in tags.items()}

    def real(text: Any) -> bool:
        words = re.findall(r"[a-z]{3,}", str(text).lower())
        return len([w for w in words if w not in _CAMERA_WORDS]) >= 2

    subject = next((str(flat[k]).strip() for k in ("Description", "Title", "Headline")
                    if flat.get(k) and real(flat[k])), "")
    kw = flat.get("Keywords") or []
    kws = [str(k).strip() for k in (kw if isinstance(kw, list) else str(kw).split(","))]
    kws = [k for k in kws if re.search(r"[A-Za-z]{2,}", k)]
    if not subject and len(kws) < 2:
        return None
    return subject or ", ".join(kws[:5]), kws[:8]


# Images the model is shown. Not SVG: that is XML, and its text says what it is.
VISION_EXT = IMAGE_EXT - {"svg"}

XBERG_EXT = IMAGE_EXT | {
    "pdf",
    "docx", "docm", "doc", "dotx", "odt", "pages", "rtf", "wpd", "hwp",
    "xlsx", "xlsm", "xlsb", "xls", "ods", "numbers",
    "pptx", "pptm", "ppt", "odp", "key", "potx",
    "epub", "fb2",
    "html", "htm", "xhtml", "xml", "kml",
    "json", "geojson", "jsonl", "ndjson", "yaml", "yml", "toml", "csv", "tsv",
    "dbf", "sqlite", "sqlite3", "db", "gpkg",
    "txt", "adoc", "asciidoc", "vtt", "md", "markdown", "qmd", "rmd", "mdx",
    "rst", "org", "djot",
    "eml", "msg", "pst",
    "zip", "tar", "tgz", "gz", "7z",
    "mp3", "m4a", "wav", "webm", "mp4", "m4v", "mpeg", "mpg",
    "bib", "ris", "nbib", "enw", "tex", "latex", "typ", "jats", "nxml", "ipynb",
}

CODE_EXT = {
    "py", "js", "ts", "jsx", "tsx", "c", "h", "cpp", "hpp", "cs", "java",
    "go", "rs", "rb", "php", "sh", "ps1", "sql", "lua", "r", "swift",
}


# --------------------------------------------------------------- exiftool


class ExifTool:
    """Persistent exiftool process. One spawn for the whole session."""

    def __init__(self, binary: str = CONFIG.exiftool):
        self.binary = binary
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            [self.binary, "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )

    def tags(self, path: str, tags: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            self._start()
            assert self._proc and self._proc.stdin and self._proc.stdout
            args = ["-json", "-n", "-charset", "filename=utf8"]
            args += tags if tags is not None else EXIF_TAGS
            args += [path, "-execute\n"]
            self._proc.stdin.write("\n".join(args))
            self._proc.stdin.flush()
            chunks: list[str] = []
            while True:
                line = self._proc.stdout.readline()
                if not line or line.strip() == "{ready}":
                    break
                chunks.append(line)
        raw = "".join(chunks).strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            out = data[0] if isinstance(data, list) and data else {}
            return {k: v for k, v in out.items() if k != "SourceFile" and v not in (None, "")}
        except json.JSONDecodeError:
            return {"_parse_error": raw[:200]}

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None and self._proc.stdin:
                try:
                    self._proc.stdin.write("-stay_open\nFalse\n")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=5)
                except Exception:
                    self._proc.kill()
            self._proc = None


EXIFTOOL = ExifTool()


# ------------------------------------------------------------------ xberg


class XbergUnavailable(RuntimeError):
    pass


def _xberg_config(keywords: bool, language: bool, force_ocr: bool) -> Any:
    from xberg import ExtractionConfig, KeywordAlgorithm, KeywordConfig  # type: ignore

    cfg: dict[str, Any] = {"output_format": "plain"}
    if keywords:
        cfg["keywords"] = KeywordConfig(
            algorithm=(
                KeywordAlgorithm.RAKE
                if CONFIG.keyword_algorithm == "rake"
                else KeywordAlgorithm.YAKE
            ),
            max_keywords=CONFIG.max_keywords,
            language=CONFIG.keyword_language,
        )
    if force_ocr:
        cfg["force_ocr"] = True
    if language:
        cfg["language_detection"] = {"enabled": True, "min_confidence": 0.8}
    return ExtractionConfig(**cfg)


def _as_dict(obj: Any) -> dict[str, Any]:
    """Xberg returns metadata as a compiled `Metadata` object, not a mapping.

    It is not iterable, so `dict(obj)` raises TypeError and takes the whole
    extraction down with it. Try the mapping protocols it might support, in
    order, and fall back to attribute scraping.
    """
    if not obj:
        return {}
    if isinstance(obj, dict):
        return obj
    for attr in ("to_dict", "model_dump", "dict", "as_dict", "_asdict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                out = fn()
                if isinstance(out, dict):
                    return out
            except Exception:
                pass
    try:
        return dict(obj)
    except Exception:
        pass
    try:
        return {
            k: v for k, v in vars(obj).items()
            if not k.startswith("_") and v not in (None, "", [], {})
        }
    except TypeError:
        return {
            k: v for k in dir(obj)
            if not k.startswith("_") and not callable(v := getattr(obj, k, None))
            and v not in (None, "", [], {})
        }


def _as_list(obj: Any) -> list[Any]:
    """Same defence for the list-shaped fields."""
    if not obj:
        return []
    if isinstance(obj, (list, tuple)):
        return list(obj)
    try:
        return list(obj)
    except TypeError:
        return [obj]


def _as_text(item: Any) -> str:
    """Keywords come back either as plain strings or as (keyword, score) pairs
    depending on the algorithm. The column is TEXT[]; flatten either shape."""
    if isinstance(item, str):
        return item
    if isinstance(item, (list, tuple)) and item:
        return str(item[0])
    for attr in ("keyword", "text", "term", "value"):
        v = getattr(item, attr, None)
        if isinstance(v, str):
            return v
    return str(item)


async def xberg_batch(
    paths: list[str],
    *,
    keywords: bool = True,
    language: bool = False,
    force_ocr: bool = False,
) -> dict[str, dict[str, Any]]:
    """Extract a batch. One call yields content, keywords, metadata, languages.

    `content` is included for internal use only -- callers strip it before
    anything crosses the tool boundary.
    """
    try:
        from xberg import ExtractInput, extract_batch  # type: ignore
    except ImportError as e:  # pragma: no cover
        raise XbergUnavailable(
            "xberg is not installed. Run `uv sync` in the server directory."
        ) from e

    cfg = _xberg_config(keywords, language, force_ocr)
    envelope = await extract_batch([ExtractInput(uri=p) for p in paths], cfg)

    out: dict[str, dict[str, Any]] = {}
    # results come back in input order; per-input failures are non-fatal
    for path, doc in zip(paths, getattr(envelope, "results", None) or []):
        if doc is None:
            continue
        out[path] = {
            "content": getattr(doc, "content", "") or "",
            "keywords": [_as_text(k) for k in _as_list(getattr(doc, "extracted_keywords", None))],
            "metadata": _as_dict(getattr(doc, "metadata", None)),
            "languages": [str(x) for x in _as_list(getattr(doc, "detected_languages", None))],
            "mime_type": getattr(doc, "mime_type", None),
            "n_tables": len(_as_list(getattr(doc, "tables", None))),
        }
    for err in getattr(envelope, "errors", None) or []:
        msg = str(err)
        for p in paths:
            if p in msg and p not in out:
                out[p] = {"error": msg[:200]}
    for p in paths:
        out.setdefault(p, {"error": "no result returned"})
    return out


async def xberg_with_ocr_retry(paths: list[str], **kw: Any) -> dict[str, dict[str, Any]]:
    """Extract, then re-run with force_ocr on anything that came back empty.

    A PDF with a bogus zero-width text layer extracts to nothing and looks
    like a corrupt file. It is not; it is a scan. Xberg caches, so the first
    pass is not wasted.
    """
    res = await xberg_batch(paths, **kw)
    retry = [
        p for p, r in res.items()
        if not r.get("error")
        and len((r.get("content") or "").strip()) < 20
        and Path(p).suffix.lower().lstrip(".") not in IMAGE_EXT
    ]
    if retry:
        second = await xberg_batch(retry, force_ocr=True, **{k: v for k, v in kw.items()
                                                            if k != "force_ocr"})
        for p, r in second.items():
            if len((r.get("content") or "").strip()) >= 20:
                r["ocr_forced"] = True
                res[p] = r
    return res


async def xberg_chunked(paths: list[str], **kw: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Extract in small chunks, each under its own timeout.

    One unextractable file must not cost the whole call. Everything that
    finished is kept and returned; a chunk that runs over the timeout is
    reported per file and the next chunk still runs.
    """
    size = max(1, CONFIG.extract_chunk)
    results: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    for start in range(0, len(paths), size):
        group = paths[start:start + size]
        try:
            results.update(
                await asyncio.wait_for(xberg_with_ocr_retry(group, **kw), CONFIG.extract_timeout)
            )
        except (asyncio.TimeoutError, TimeoutError):
            for path in group:
                results[path] = {"error": f"extraction timed out after {CONFIG.extract_timeout}s"}
            notes.append(
                f"{len(group)} file(s) timed out and were skipped; the rest of the sample "
                "still ran. Raise FIDX_EXTRACT_TIMEOUT if this is routine."
            )
    return results, notes


def run_async(coro: Any) -> Any:
    """Bridge for sync tool bodies."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    raise RuntimeError("run_async called from inside an event loop; await instead")


# ------------------------------------------------------------- embeddings


def embed_texts(texts: list[str], preset: str | None = None) -> list[list[float]]:
    """Vectors via `xberg embed`. Local ONNX preset, no API key.

    Shelled out rather than called in-process: embed is a CLI command, and one
    subprocess per batch is cheap. Pre-warm with
    `xberg cache warm --embedding-model balanced` or the first call pays for
    the model download.
    """
    if not texts:
        return []
    args = [CONFIG.xberg_cli, "embed", "--preset", preset or CONFIG.embed_preset,
            "--format", "json"]
    for t in texts:
        args += ["--text", " ".join(t.split())[: CONFIG.embed_chars]]
    r = subprocess.run(args, capture_output=True, text=True, timeout=900,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"xberg embed failed: {r.stderr[:300]}")
    data = json.loads(r.stdout)
    if isinstance(data, dict):
        data = data.get("embeddings") or data.get("results") or []
    vecs: list[list[float]] = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("embedding") or item.get("vector") or []
        vecs.append([float(x) for x in item])
    return vecs


def cosine_clusters(vectors: list[list[float]], threshold: float = 0.72) -> list[int]:
    """Single-link clustering over cosine similarity. No sklearn dependency.

    Returns one label per vector; -1 means the point joined nothing. "No
    cluster" being a real outcome matters -- forcing every stray file into a
    group is how you get a taxonomy nobody trusts.
    """
    n = len(vectors)
    if n == 0:
        return []
    norms = [math.sqrt(sum(x * x for x in v)) or 1.0 for v in vectors]
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    linked = [False] * n
    for i in range(n):
        vi, ni = vectors[i], norms[i]
        for j in range(i + 1, n):
            sim = sum(a * b for a, b in zip(vi, vectors[j])) / (ni * norms[j])
            if sim >= threshold:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
                linked[i] = linked[j] = True

    labels, seen = [], {}
    for i in range(n):
        if not linked[i]:
            labels.append(-1)
            continue
        labels.append(seen.setdefault(find(i), len(seen)))
    return labels


# ---------------------------------------------------------------- the LLM

SYSTEM = (
    "You identify files for a filesystem index. Report only what you can "
    "observe. Do NOT decide which folder or group the file belongs to -- that "
    "judgement belongs to the coordinator, which can see the whole tree and "
    "you cannot. Report adjacency as observation ('page 3 of 12', 'letterhead "
    "reads ACME'), never as conclusion. Reply with JSON matching the schema, "
    "nothing else."
)


def _strlist(desc: str, maxi: int = 8) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string", "maxLength": 80},
            "maxItems": maxi, "description": desc}


def _schema() -> dict[str, Any]:
    """Hand-written rather than `FileEvidence.model_json_schema()`.

    Pydantic emits the DocType enum as a `$ref` into `$defs`, and llama.cpp's
    JSON-schema-to-GBNF converter does not resolve refs. Flat, inline enum.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["doc_type", "subject", "keywords", "confidence"],
        "properties": {
            "doc_type": {"type": "string", "enum": [d.value for d in DocType]},
            "subject": {"type": "string", "maxLength": CONFIG.max_subject_chars,
                        "minLength": 20,
                        "description": "One sentence on what this file is about, "
                                       "describing its content. Never restate the "
                                       "filename -- the coordinator already has it."},
            "keywords": _strlist("Salient terms, specific over generic."),
            "entities": _strlist(
                "Proper nouns that could link this file to siblings: brands, model "
                "numbers, case numbers, authors, project names.", 6),
            "dates_mentioned": _strlist("Dates visible in the document itself.", 4),
            "adjacency_signals": _strlist(
                "Observable facts only: 'page 3 of 12', 'references Binder1.pdf'. "
                "Never a conclusion about which group it belongs to.", 5),
            "anomalies": _strlist(
                "Anything truncated, blank, corrupt, or contradicting its folder.", 4),
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        },
    }


_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _call_llm(content: list[dict[str, Any]]) -> FileEvidence:
    body: dict[str, Any] = {
        "model": CONFIG.vision_model,
        "temperature": 0.5,
        "max_tokens": CONFIG.llm_max_tokens,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": content},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "FileEvidence", "strict": True, "schema": _schema()},
        },
    }
    if not CONFIG.llm_thinking:
        # Qwen3-class models reason before answering. llama.cpp routes the chain
        # of thought to `reasoning_content` and leaves `content` empty until the
        # think block closes -- and the JSON grammar is not applied while it is
        # open, so the model is unconstrained exactly where it is most verbose.
        # A 2b model asked to identify one file will happily burn the entire
        # token budget deliberating and return finish_reason='length' with an
        # empty string. Identification is a one-shot classification; there is
        # nothing here worth thinking about. Turned off, the same request
        # answers in ~75 tokens and satisfies the schema first try.
        body["chat_template_kwargs"] = {"enable_thinking": False}

    with httpx.Client(timeout=CONFIG.vision_timeout) as client:
        r = client.post(
            f"{CONFIG.vision_base_url.rstrip('/')}/chat/completions", json=body,
            headers={"Authorization": f"Bearer {CONFIG.vision_api_key}"},
        )
        r.raise_for_status()
        payload = r.json()

    choice = (payload.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    txt = (msg.get("content") or "").strip()

    if not txt:
        # Last resort: a server that ignores enable_thinking may still have put
        # a complete JSON object at the end of the reasoning trace.
        m = _JSON_BLOCK.search(msg.get("reasoning_content") or "")
        if m:
            txt = m.group(0)
    if not txt:
        raise RuntimeError(
            f"model returned empty content (finish_reason="
            f"{choice.get('finish_reason')!r}, "
            f"{(payload.get('usage') or {}).get('completion_tokens')} completion "
            "tokens). If finish_reason is 'length' the model is reasoning instead "
            "of answering: check FIDX_LLM_THINKING=0 and raise FIDX_LLM_MAX_TOKENS."
        )

    txt = txt.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return FileEvidence.model_validate_json(txt)


def evidence_from_text(
    path: str, text: str, keywords: list[str] | None = None, hint: str = ""
) -> FileEvidence:
    """Identify a file from text xberg already extracted. The default path."""
    parts = [f"Filename: {Path(path).name}"]
    if keywords:
        parts.append("Extracted keywords: " + ", ".join(keywords))
    if hint:
        parts.append("Context: " + hint)
    parts.append(
        "--- document text (truncated) ---\n"
        + " ".join(text.split())[: CONFIG.llm_text_chars]
    )
    return _call_llm([{"type": "text", "text": "\n".join(parts)}])


def _downscale(path: str, px: int) -> bytes | None:
    """Shrink before sending, always as PNG. A 4000px JPEG costs the model a
    great many image tokens and tells it nothing extra about what the file is.
    Formats Pillow can't open (HEIC, camera raw) are read through the preview
    exiftool finds embedded in them. None if there is no picture to send."""
    import io

    from PIL import Image  # type: ignore

    def shrink(src: Any) -> bytes:
        with Image.open(src) as im:
            im = im.convert("RGB")
            if max(im.size) > px:
                im.thumbnail((px, px))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

    try:
        return shrink(path)
    except Exception:
        pass
    for tag in ("PreviewImage", "JpgFromRaw", "ThumbnailImage"):
        try:
            r = subprocess.run([CONFIG.exiftool, "-b", f"-{tag}", path], capture_output=True,
                               timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0 and len(r.stdout) > 100:
                return shrink(io.BytesIO(r.stdout))
        except Exception:
            continue
    return None


def evidence_from_image(path: str, hint: str = "") -> FileEvidence:
    """Vision path: every image is shown to the model; none is OCR'd."""
    png = _downscale(path, CONFIG.vision_image_px)
    if png is None:
        raise ValueError("no picture could be read from this file")
    b64 = base64.b64encode(png).decode()
    return _call_llm([
        {"type": "text",
         "text": f"Filename: {Path(path).name}\n"
                 f"{('Context: ' + hint) if hint else ''}\nDescribe this."},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
    ])


# ------------------------------------------------------------- cheap guess


def guess_doc_type(path: str) -> DocType:
    """Zero-cost first guess from the name alone. Resolves a large share of a
    dump directory before any extraction is involved."""
    ext = Path(path).suffix.lower().lstrip(".")
    name = Path(path).name.lower()
    if ext in CODE_EXT:
        return DocType.source_code
    if name in {
        "package.json", "requirements.txt", "pyproject.toml", "cargo.toml",
        "go.mod", "gemfile", "dockerfile", ".gitignore", "makefile",
        "package-lock.json", "yarn.lock", "uv.lock", "setup.py",
    }:
        return DocType.config_or_manifest
    if ext in {"zip", "7z", "rar", "tar", "gz", "tgz", "exe", "msi", "dmg", "iso"}:
        return DocType.archive_or_installer
    if ext in {"npz", "npy", "pkl", "bin", "safetensors", "idx", "pyc", "o", "so"}:
        return DocType.machine_artifact
    if ext == "log":
        return DocType.log_or_output
    if ext in {"html", "htm", "mhtml"}:
        return DocType.web_page_capture
    if ext in {"csv", "tsv", "xlsx", "xls", "parquet", "ods"}:
        return DocType.spreadsheet_data
    if ext in {"pptx", "ppt", "key", "odp"}:
        return DocType.presentation
    if ext in {"eml", "msg", "pst"}:
        return DocType.correspondence
    if ext in {"mp3", "wav", "flac", "mp4", "mkv", "mov", "avi", "m4a", "webm"}:
        return DocType.audio_video
    if ext in {"epub", "mobi", "azw3", "fb2"}:
        return DocType.ebook
    if ext in IMAGE_EXT:
        if any(t in name for t in ("screenshot", "capture", "snip", "screen shot")):
            return DocType.screenshot
        return DocType.photograph
    return DocType.other
