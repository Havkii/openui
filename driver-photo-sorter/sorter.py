"""Core logic: find photos, read vehicle numbers, match drivers, copy into folders.

Original photos are only ever read. Sorting always copies into a brand-new folder.
"""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps
from pydantic import BaseModel

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

VIEWABLE = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp"}
RAW = {".arw", ".cr2", ".cr3", ".nef", ".nrw", ".raf", ".orf", ".rw2", ".dng", ".pef"}
SIDECAR = {".xmp"}
REVIEW_FOLDER = "_Needs review"

# Dollars per million tokens (input, output), used only for the on-screen estimate.
MODELS = {
    "claude-opus-5-6": ("Most accurate", 4.00, 20.00),
    "claude-haiku-5-5": ("Cheapest", 0.10, 0.50),
}
EST_INPUT_TOKENS = 3200
EST_OUTPUT_TOKENS = 250
PREVIEW_EDGE = 1600
THUMB_EDGE = 480
WORKERS = 4


# ---------- entry list ----------


@dataclass(frozen=True)
class Driver:
    number: str
    name: str

    @property
    def folder(self) -> str:
        return safe_name(f"{self.number} - {self.name}" if self.name else f"No. {self.number}")


def safe_name(text: str) -> str:
    """Make text usable as a folder name on Windows, macOS and Linux."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", text):
        text += "_"
    return text[:120].rstrip(" .") or "Unnamed"


def clean_number(text: str) -> str:
    return text.strip().lstrip("#").strip().upper()


def parse_roster(text: str) -> list[Driver]:
    """One driver per line: "23, Alex Smith", "23<tab>Alex Smith" or "23 Alex Smith"."""
    drivers = []
    for line in text.splitlines():
        match = re.match(r"\s*#?\s*([0-9]+[A-Za-z]?|[A-Za-z][0-9]+)(?:\s*[,;\t]\s*|\s+-\s+|\s+|$)(.*)", line)
        if match:
            driver = Driver(clean_number(match[1]), match[2].strip(' ,;\t"'))
            if driver not in drivers:
                drivers.append(driver)
    return drivers


def with_number(number: str, roster: list[Driver]) -> list[Driver]:
    exact = [d for d in roster if d.number == number]
    # "07" and "7" can be different entries, so only ignore zeros when nothing matches exactly.
    return exact or [d for d in roster if d.number.lstrip("0") == number.lstrip("0")]


def match_typed(text: str, roster: list[Driver]) -> tuple[str, str]:
    """Match what a person typed. Returns (folder, problem); problem is "" when it is settled."""
    wanted = text.strip().casefold()
    for driver in roster:
        if wanted in (driver.folder.casefold(), driver.name.casefold()):
            return driver.folder, ""
    found = with_number(clean_number(text), roster)
    if len(found) == 1:
        return found[0].folder, ""
    if found:
        return text.strip(), f"{len(found)} drivers use number {clean_number(text)}: pick one"
    if re.fullmatch(r"[0-9]+[A-Za-z]?|[A-Za-z][0-9]+", clean_number(text)):
        return Driver(clean_number(text), "").folder, ""
    return safe_name(text), ""


# ---------- photos ----------


@dataclass
class Photo:
    key: str
    files: list[Path]  # every file that travels together: JPEG, RAW, sidecar
    source: Path  # the one we look at
    reading: list[dict] | None = None
    typed: list[str] | None = None
    error: str = ""

    def result(self, roster: list[Driver]) -> tuple[list[str], str]:
        """Returns (folders, reason it needs review or "")."""
        folders: list[str] = []
        problem = ""
        if self.typed is not None:
            for text in self.typed:
                folder, issue = match_typed(text, roster)
                folders.append(folder)
                problem = problem or issue
            if not folders:
                problem = "No driver"
        elif self.error:
            problem = self.error
        elif self.reading is None:
            problem = "Not read yet"
        else:
            for vehicle in self.reading:
                number = clean_number(vehicle["number"])
                if not number:
                    problem = problem or "A number can't be read"
                    continue
                found = with_number(number, roster)
                if len(found) > 1:
                    named = [d for d in found if d.name and d.name.casefold() == vehicle["driver"].casefold()]
                    found = named if len(named) == 1 else found
                if len(found) == 1:
                    folders.append(found[0].folder)
                else:
                    folders.append(Driver(number, "").folder)
                    if found:
                        problem = problem or f"{len(found)} drivers use number {number}"
                    elif roster:
                        problem = problem or f"{number} isn't on your list"
                if vehicle["confidence"] != "high":
                    problem = problem or "Not sure of the number"
            if not self.reading:
                problem = "No driver found"
        return list(dict.fromkeys(folders)), problem


def find_photos(folder: Path) -> list[Photo]:
    groups: dict[tuple[str, str], list[Path]] = {}
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            path = Path(root, name)
            if name.startswith(".") or path.suffix.lower() not in VIEWABLE | RAW | SIDECAR:
                continue
            stem = path.stem
            if path.suffix.lower() in SIDECAR and Path(stem).suffix.lower() in VIEWABLE | RAW:
                stem = Path(stem).stem  # IMG_1.CR3.xmp belongs with IMG_1.CR3
            groups.setdefault((root, stem.casefold()), []).append(path)
    photos = []
    for files in groups.values():
        source = next((f for f in files if f.suffix.lower() in VIEWABLE), None)
        source = source or next((f for f in files if f.suffix.lower() in RAW), None)
        if source:
            info = source.stat()
            identity = f"{source.relative_to(folder)}|{info.st_size}|{info.st_mtime_ns}"
            photos.append(Photo(hashlib.sha256(identity.encode()).hexdigest()[:24], files, source))
    return photos


def open_image(path: Path, edge: int) -> Image.Image:
    if path.suffix.lower() in RAW:
        import rawpy

        with rawpy.imread(str(path)) as raw:
            flip = raw.sizes.flip
            thumb = raw.extract_thumb()
        if thumb.format == rawpy.ThumbFormat.JPEG:
            image = Image.open(io.BytesIO(thumb.data))
        else:
            image = Image.fromarray(thumb.data)
        if image.getexif().get(0x0112, 1) == 1 and image.width > image.height:
            turn = {3: 180, 5: 90, 6: 270}.get(flip)
            image = image.rotate(turn, expand=True) if turn else image
    else:
        image = Image.open(path)
    image.draft("RGB", (edge, edge))
    image = ImageOps.exif_transpose(image)
    image.thumbnail((edge, edge))
    return image.convert("RGB")


def jpeg_bytes(path: Path, edge: int) -> bytes:
    out = io.BytesIO()
    open_image(path, edge).save(out, "JPEG", quality=85)
    return out.getvalue()


# ---------- reading numbers ----------


class Vehicle(BaseModel):
    number: str
    driver: str
    confidence: Literal["high", "low"]


class Reading(BaseModel):
    vehicles: list[Vehicle]


class StopReading(Exception):
    """A problem that would hit every photo, so there is no point in carrying on."""


PROMPT = """You are sorting event photos so each driver receives the photos they are in.

List every vehicle or driver that is a clear subject of this photo. Leave out blurred, tiny or \
cut-off ones in the background.

For each one, return:
- number: the entry number painted on the vehicle, or on the helmet, suit or bib. Copy it exactly, \
keeping leading zeros and any letter. Sponsor text, phone numbers, class names and timing displays \
are not entry numbers. Use "" if a clear subject's number can't be seen.
- driver: the matching name from the entry list, copied exactly, or "" if there is no clear match. \
When two entries share a number, fill this in only if something visible, such as a name on the \
vehicle or suit, tells them apart.
- confidence: "high" only if every digit is plainly legible. Use "low" if any digit is blurred, \
hidden, at a steep angle, or if you are leaning on the entry list to guess it. A photo sent to the \
wrong driver is worse than one a person has to check.

Return an empty list if there is no such vehicle or driver."""


def make_client(api_key: str = ""):
    import anthropic

    return anthropic.Anthropic(api_key=api_key, max_retries=4) if api_key else anthropic.Anthropic(max_retries=4)


def read_numbers(client, model: str, image: bytes, roster: list[Driver]) -> list[dict]:
    import anthropic

    entries = "\n".join(f"{d.number}, {d.name}" for d in roster) or "(none supplied)"
    extra = {}
    if model != "claude-haiku-5-5":  # Haiku has no server-side fallback
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        response = client.beta.messages.parse(
            model=model,
            max_tokens=4000,
            system=f"{PROMPT}\n\nEntry list (number, name):\n{entries}",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": base64.b64encode(image).decode(),
                            },
                        },
                        {"type": "text", "text": "Which entries are in this photo?"},
                    ],
                }
            ],
            output_config={"effort": "low"},
            output_format=Reading,
            **extra,
        )
    except (anthropic.AuthenticationError, anthropic.CredentialsError) as error:
        raise StopReading("The API key wasn't accepted. Check it and try again.") from error
    except (anthropic.PermissionDeniedError, anthropic.PaymentRequiredError, anthropic.NotFoundError) as error:
        raise StopReading(f"Claude refused the request: {error.message}") from error
    except anthropic.BadRequestError as error:
        if "credit balance" in str(error).lower():
            raise StopReading("Your API account is out of credit.") from error
        raise
    except anthropic.APIConnectionError as error:
        raise StopReading("Couldn't reach Claude. Check your internet connection.") from error
    except TypeError as error:  # raised by the SDK when no credentials are configured
        if "authentication" in str(error).lower():
            raise StopReading("Add your API key first.") from error
        raise
    if response.stop_reason != "end_turn" or response.parsed_output is None:
        raise ValueError(f"no usable answer ({response.stop_reason})")
    return [v.model_dump() for v in response.parsed_output.vehicles]


# ---------- one folder of photos ----------


@dataclass
class Session:
    folder: Path
    store: Path
    photos: list[Photo] = field(default_factory=list)
    roster_text: str = ""
    running: bool = False
    stop: bool = False
    message: str = ""
    lock: threading.RLock = field(default_factory=threading.RLock)

    @classmethod
    def open(cls, folder: Path, app_dir: Path) -> "Session":
        folder = folder.resolve()
        store = app_dir / hashlib.sha256(str(folder).encode()).hexdigest()[:16]
        store.mkdir(parents=True, exist_ok=True)
        session = cls(folder, store, find_photos(folder))
        try:
            saved = json.loads((store / "state.json").read_text("utf-8"))
        except (OSError, ValueError):
            saved = {}
        session.roster_text = saved.get("roster", "")
        for photo in session.photos:
            old = saved.get("photos", {}).get(photo.key, {})
            photo.reading, photo.typed = old.get("reading"), old.get("typed")
        return session

    @property
    def roster(self) -> list[Driver]:
        return parse_roster(self.roster_text)

    def save(self) -> None:
        with self.lock:
            data = {
                "roster": self.roster_text,
                "photos": {
                    p.key: {"reading": p.reading, "typed": p.typed}
                    for p in self.photos
                    if p.reading is not None or p.typed is not None
                },
            }
            temp = self.store / "state.tmp"
            temp.write_text(json.dumps(data), "utf-8")
            temp.replace(self.store / "state.json")

    def picture(self, index: int, edge: int) -> bytes:
        photo = self.photos[index]
        cached = self.store / f"{photo.key}-{edge}.jpg"
        if edge == THUMB_EDGE and cached.exists():
            return cached.read_bytes()
        data = jpeg_bytes(photo.source, edge)
        if edge == THUMB_EDGE:
            temp = cached.with_suffix(f".{threading.get_ident()}")
            temp.write_bytes(data)
            temp.replace(cached)
        return data

    def unread(self) -> list[Photo]:
        return [p for p in self.photos if p.reading is None and p.typed is None]

    def start_reading(self, client, model: str) -> None:
        with self.lock:
            if self.running:
                return
            self.running, self.stop, self.message = True, False, ""
        threading.Thread(target=self.read_all, args=(client, model), daemon=True).start()

    def read_all(self, client, model: str) -> None:
        roster = self.roster
        done = 0

        def work(photo: Photo) -> None:
            nonlocal done
            if self.stop:
                return
            try:
                image = jpeg_bytes(photo.source, PREVIEW_EDGE)
            except Exception:
                photo.error = "Can't open this photo"
                return
            try:
                photo.reading = read_numbers(client, model, image, roster)
                photo.error = ""
            except StopReading as error:
                self.stop, self.message = True, str(error)
            except Exception as error:
                photo.error = f"Couldn't read it: {error}"[:160]
            with self.lock:
                done += 1
                if done % 10 == 0:
                    self.save()

        try:
            with ThreadPoolExecutor(WORKERS) as pool:
                list(pool.map(work, self.unread()))
        finally:
            self.running = False
            self.save()

    def sort(self, zips: bool = False) -> dict:
        """Copy every photo into a new folder next to the original one."""
        roster = self.roster
        plan: list[tuple[str, Photo]] = []
        for photo in self.photos:
            folders, problem = photo.result(roster)
            for folder in [REVIEW_FOLDER] if problem else folders:
                plan.append((folder, photo))
        needed = sum(f.stat().st_size for _, p in plan for f in p.files) * (2 if zips else 1)
        free = shutil.disk_usage(self.folder.parent).free
        if needed > free:
            raise ValueError(f"Not enough disk space: needs {needed / 1e9:.1f} GB, {free / 1e9:.1f} GB free.")

        base = self.folder.parent / f"{self.folder.name or 'Photos'} - Sorted"
        target, n = base, 2
        while True:
            try:
                target.mkdir()
                break
            except FileExistsError:
                target, n = Path(f"{base} {n}"), n + 1

        counts: dict[str, int] = {}
        used: set[str] = set()
        for folder, photo in plan:
            place = target / folder
            place.mkdir(exist_ok=True)
            # Cameras restart numbering, so two cards can both hold IMG_0001.
            suffix, n = "", 2
            while any(f"{folder}/{f.stem}{suffix}{f.suffix}".casefold() in used for f in photo.files):
                suffix, n = f"_{n}", n + 1
            for file in photo.files:
                name = f"{file.stem}{suffix}{file.suffix}"
                used.add(f"{folder}/{name}".casefold())
                shutil.copy2(file, place / name)
            counts[folder] = counts.get(folder, 0) + 1
        if zips:
            for folder in counts:
                if folder != REVIEW_FOLDER:
                    with zipfile.ZipFile(target / f"{folder}.zip", "w", zipfile.ZIP_STORED, strict_timestamps=False) as z:
                        for file in sorted((target / folder).iterdir()):
                            z.write(file, f"{folder}/{file.name}")
        return {"path": str(target), "folders": dict(sorted(counts.items()))}
