#!/usr/bin/env python3
"""Convert georeferenced satellite images / orthophotos (JPG + world file) to MBTiles.

The output is a standard raster MBTiles file (Web Mercator, 256 px XYZ tiles stored
in TMS row order) that can be imported as an offline / custom base map, e.g. in
DJI Pilot 2 on the DJI RC Plus / RC Pro.

Pipeline
    1. find JPGs and their world files (.jgw / .jpgw / .wld)
    2. determine the source CRS (--src-crs, sidecar .prj/.aux.xml, or a guess)
    3. stage every image once as a tiled GeoTIFF (fast random access)
    4. render the highest zoom level from the sources (reprojected to EPSG:3857)
    5. build every lower zoom level by downsampling the four child tiles
    6. write everything into an MBTiles (SQLite) file

Run with --help for all options.
"""

from __future__ import annotations

import argparse
import io
import math
import multiprocessing.util
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import warnings
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path

import mercantile
import numpy as np
import rasterio
from affine import Affine
from PIL import Image, JpegImagePlugin
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
from rasterio.windows import Window

TILE_SIZE = 256
WEB_MERCATOR = CRS.from_epsg(3857)
WGS84 = CRS.from_epsg(4326)
EARTH_CIRCUMFERENCE = 2 * math.pi * 6378137.0
IMAGE_SUFFIXES = (".jpg", ".jpeg")
WORLD_FILE_SUFFIXES = (".jgw", ".jpgw", ".jpegw", ".wld")
MAX_ZOOM_LIMIT = 23
PYRAMID_BATCH = 2000  # parent tiles processed per batch when building lower zooms
WORKER_GDAL_CACHE_MB = 128  # GDAL block cache per worker process (GDAL default: 5 % of RAM each)
WORKER_BASE_MB = 140  # worker memory besides the GDAL cache (measured peak 258 MB with 128 MB cache)
WORKER_MEMORY_MARGIN = 1.15
MAIN_PROCESS_RESERVE_MB = 600  # main process: staging strips, pyramid batches, SQLite
USABLE_MEMORY_FRACTION = 0.7  # leave headroom for the OS and other programs

warnings.filterwarnings("ignore", category=NotGeoreferencedWarning)


# --------------------------------------------------------------------------------------
# Discovery and georeferencing
# --------------------------------------------------------------------------------------

@dataclass
class SourceImage:
    image: Path
    world_file: Path
    transform: Affine  # pixel-corner based (GDAL convention)
    width: int
    height: int
    bands: int

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """(left, bottom, right, top) in source CRS units (assumes north-up)."""
        xs, ys = [], []
        for col, row in ((0, 0), (self.width, 0), (0, self.height), (self.width, self.height)):
            x, y = self.transform @ (col, row)
            xs.append(x)
            ys.append(y)
        return min(xs), min(ys), max(xs), max(ys)


def read_world_file(path: Path) -> Affine:
    """Parse a world file (6 lines: A, D, B, E, C, F; C/F refer to the pixel centre)."""
    values = [float(v) for v in path.read_text(encoding="utf-8", errors="replace").split()[:6]]
    if len(values) != 6:
        raise ValueError(f"{path.name}: world file needs 6 numbers, found {len(values)}")
    a, d, b, e, c, f = values
    # Shift from pixel centre to pixel corner (what GDAL / rasterio expect).
    return Affine(a, b, c - 0.5 * a - 0.5 * b, d, e, f - 0.5 * d - 0.5 * e)


def find_world_file(image: Path) -> Path | None:
    candidates = [image.with_suffix(s) for s in WORLD_FILE_SUFFIXES]
    candidates += [image.with_suffix(s.upper()) for s in WORLD_FILE_SUFFIXES]
    candidates.append(Path(str(image) + ".wld"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _find_images(root: Path, recursive: bool) -> list[Path]:
    def is_image(p: Path) -> bool:
        return p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES

    if not recursive:
        return sorted(p for p in root.iterdir() if is_image(p))
    # Skip hidden folders (.git, .venv, ...) anywhere below the root.
    return sorted(
        p for p in root.rglob("*")
        if is_image(p) and not any(part.startswith(".") for part in p.relative_to(root).parts[:-1])
    )


def discover_sources(folder: Path, recursive: bool = False) -> list[SourceImage]:
    if not folder.is_dir():
        raise SystemExit(f"Input folder not found: {folder}")
    root = folder.resolve()
    images = _find_images(root, recursive)
    if not images:
        if not recursive and _find_images(root, True):
            raise SystemExit(
                f"No .jpg/.jpeg images directly in {folder}, but its subfolders contain some.\n"
                f"Use -r (merge everything into one file) or --per-folder (one file per subfolder)."
            )
        raise SystemExit(f"No .jpg/.jpeg images found in {folder}")

    sources: list[SourceImage] = []
    for image in images:
        rel = image.relative_to(root)
        world = find_world_file(image)
        if world is None:
            print(f"  WARNING: no world file (.jgw/.wld) for {rel} - skipped")
            continue
        transform = read_world_file(world)
        if transform.b != 0 or transform.d != 0:
            print(f"  NOTE: {rel} is rotated/sheared; it will be warped accordingly")
        with rasterio.open(image) as ds:
            sources.append(SourceImage(image, world, transform, ds.width, ds.height, ds.count))
    if not sources:
        raise SystemExit("No georeferenced images (image + world file) found.")
    return sources


def group_sources(sources: list[SourceImage], folder: Path,
                  per_folder: bool) -> list[tuple[str, list[SourceImage]]]:
    """Split sources into output jobs: one group, or one per image folder."""
    root = folder.resolve()
    root_label = root.name or "output"
    if not per_folder:
        return [(root_label, sources)]
    by_folder: dict[Path, list[SourceImage]] = {}
    for src in sources:
        by_folder.setdefault(src.image.parent, []).append(src)
    groups: list[tuple[str, list[SourceImage]]] = []
    seen: dict[str, Path] = {}
    for sub in sorted(by_folder):
        rel = sub.relative_to(root)
        label = "_".join(rel.parts) if rel.parts else root_label
        if label.lower() in seen:
            raise SystemExit(f"Folders '{seen[label.lower()]}' and '{sub}' would both be written "
                             f"as '{label}.mbtiles'. Rename one of them.")
        seen[label.lower()] = sub
        groups.append((label, by_folder[sub]))
    return groups


def crs_from_sidecars(sources: list[SourceImage]) -> CRS | None:
    """Look for a .prj file or a CRS GDAL can read (e.g. from .aux.xml)."""
    for src in sources:
        for prj in (src.image.with_suffix(".prj"), Path(str(src.image) + ".prj")):
            if prj.is_file():
                try:
                    return CRS.from_wkt(prj.read_text(encoding="utf-8", errors="replace"))
                except Exception:  # noqa: BLE001 - try user input as any CRS string
                    try:
                        return CRS.from_user_input(prj.read_text().strip())
                    except Exception:  # noqa: BLE001
                        print(f"  WARNING: could not parse {prj.name}")
        with rasterio.open(src.image) as ds:
            if ds.crs is not None:
                return ds.crs
    return None


def guess_crs(bounds: tuple[float, float, float, float]) -> tuple[CRS | None, list[str]]:
    """Guess the CRS from the coordinate range.

    Returns (crs, candidates). crs is only set when the guess is unambiguous;
    otherwise candidates holds human readable suggestions.
    """
    left, bottom, right, top = bounds
    if -180 <= left <= right <= 180 and -90 <= bottom <= top <= 90:
        return WGS84, []

    def inside(x0, x1, y0, y1):
        return x0 <= left and right <= x1 and y0 <= bottom and top <= y1

    candidates: list[str] = []
    # Austrian Gauss-Krueger, false northing -5 000 000 (y ~ 250 km .. 420 km in Austria)
    if inside(-170_000, 170_000, 150_000, 450_000):
        candidates += [
            "EPSG:31254  MGI / Austria GK West (M28: Vorarlberg, Tirol west)",
            "EPSG:31255  MGI / Austria GK Central (M31: Tirol east, Sbg, OOe, Ktn, Stmk west)",
            "EPSG:31256  MGI / Austria GK East (M34: NOe, Wien, Bgld, Stmk east)",
        ]
    if inside(0, 900_000, 150_000, 450_000):
        candidates += [
            "EPSG:31257  MGI / Austria GK M28 (BMN, false easting 150 km)",
            "EPSG:31258  MGI / Austria GK M31 (BMN, false easting 450 km)",
            "EPSG:31259  MGI / Austria GK M34 (BMN, false easting 750 km)",
        ]
    # Austria Lambert (false easting/northing 400 km)
    if inside(50_000, 750_000, 250_000, 650_000):
        candidates += [
            "EPSG:31287  MGI / Austria Lambert",
            "EPSG:3416   ETRS89 / Austria Lambert",
        ]
    # UTM (northern hemisphere) and Austrian BMN without false northing
    if inside(100_000, 900_000, 0, 9_400_000):
        candidates += [
            "EPSG:258xx  ETRS89 / UTM zone xx N (e.g. EPSG:25832, EPSG:25833)",
            "EPSG:326xx  WGS 84 / UTM zone xx N (e.g. EPSG:32632, EPSG:32633)",
        ]
        if inside(100_000, 900_000, 5_000_000, 5_500_000):
            candidates += [
                "EPSG:31284  MGI / Austria M28 (BMN, false easting 150 km, no false northing)",
                "EPSG:31285  MGI / Austria M31 (BMN, false easting 450 km, no false northing)",
                "EPSG:31286  MGI / Austria M34 (BMN, false easting 750 km, no false northing)",
            ]
    if not candidates and max(abs(left), abs(right)) <= 20_037_509 and max(abs(bottom), abs(top)) <= 20_048_967:
        candidates.append("EPSG:3857   WGS 84 / Pseudo-Mercator (Web Mercator)")
    return None, candidates


def union_bounds(sources: list[SourceImage]) -> tuple[float, float, float, float]:
    all_bounds = [s.bounds for s in sources]
    return (
        min(b[0] for b in all_bounds),
        min(b[1] for b in all_bounds),
        max(b[2] for b in all_bounds),
        max(b[3] for b in all_bounds),
    )


def resolve_crs(sources: list[SourceImage], user_crs: str | None) -> CRS:
    if user_crs:
        try:
            crs = CRS.from_user_input(user_crs)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"Invalid --src-crs '{user_crs}': {exc}") from exc
        print(f"Source CRS (from --src-crs): {crs.to_string()}")
        return crs

    crs = crs_from_sidecars(sources)
    if crs is not None:
        print(f"Source CRS (from sidecar file): {crs.to_string()}")
        return crs

    bounds = union_bounds(sources)
    crs, candidates = guess_crs(bounds)
    if crs is not None:
        print(f"Source CRS (guessed from coordinate range): {crs.to_string()}")
        return crs

    lines = [
        "Could not determine the coordinate system of the images.",
        "World files contain no CRS information, and no .prj/.aux.xml sidecar was found.",
        f"Coordinate range of the images: x {bounds[0]:.1f} .. {bounds[2]:.1f}, "
        f"y {bounds[1]:.1f} .. {bounds[3]:.1f}",
    ]
    if candidates:
        lines.append("Likely candidates:")
        lines += [f"    {c}" for c in candidates]
    lines.append("Re-run with --src-crs EPSG:xxxx (check the metadata of the data provider).")
    lines.append("Tip: use --info to check the resulting location before converting.")
    raise SystemExit("\n".join(lines))


# --------------------------------------------------------------------------------------
# Staging: convert each JPG once into a tiled GeoTIFF with CRS + transform
# --------------------------------------------------------------------------------------

def stage_source(src: SourceImage, crs: CRS, out_dir: Path) -> Path:
    """JPEG has no random access; a tiled GeoTIFF makes per-tile reads fast."""
    out = out_dir / (src.image.stem + ".tif")
    n = 1
    while out.exists():
        out = out_dir / f"{src.image.stem}_{n}.tif"
        n += 1
    bands = 3 if src.bands >= 3 else 1
    profile = {
        "driver": "GTiff",
        "width": src.width,
        "height": src.height,
        "count": bands,
        "dtype": "uint8",
        "crs": crs,
        "transform": src.transform,
        "tiled": True,
        "blockxsize": 512,
        "blockysize": 512,
        "compress": "deflate",
        "zlevel": 1,
        "predictor": 2,
        "BIGTIFF": "IF_SAFER",
    }
    strip = 512
    with rasterio.open(src.image) as ds, rasterio.open(out, "w", **profile) as dst:
        for row in range(0, src.height, strip):
            h = min(strip, src.height - row)
            window = Window(0, row, src.width, h)
            data = ds.read(list(range(1, bands + 1)), window=window)
            dst.write(data, window=window)
    return out


# --------------------------------------------------------------------------------------
# Source JPEG quality detection
# --------------------------------------------------------------------------------------

# Standard JPEG quantization tables (ITU-T T.81 Annex K), natural (row-major) order,
# as Pillow reports them in Image.quantization.
STD_LUMA = [
    16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99,
]
STD_CHROMA = [
    17, 18, 24, 47, 99, 99, 99, 99, 18, 21, 26, 66, 99, 99, 99, 99,
    24, 26, 56, 99, 99, 99, 99, 99, 47, 66, 99, 99, 99, 99, 99, 99,
] + [99] * 32
SUBSAMPLING_NAMES = {0: "4:4:4", 1: "4:2:2", 2: "4:2:0"}
DEFAULT_QUALITY = 85


@dataclass(frozen=True)
class JpegProfile:
    qtables: tuple[tuple[int, ...], ...]
    subsampling: int  # Pillow convention: 0 = 4:4:4, 1 = 4:2:2, 2 = 4:2:0, -1 = unknown
    est_quality: int

    @property
    def subsampling_name(self) -> str:
        return SUBSAMPLING_NAMES.get(self.subsampling, "unknown subsampling")


def ijg_table(std: list[int], quality: int) -> list[int]:
    """Quantization table libjpeg/Pillow generate for a quality setting (baseline, 1..255)."""
    scale = 5000 / quality if quality < 50 else 200 - 2 * quality
    return [min(255, max(1, int((v * scale + 50) // 100))) for v in std]


def estimate_ijg_quality(qtables: list[list[int]]) -> int:
    """Quality 1..100 whose IJG tables are closest to the given ones (exact for libjpeg output)."""
    def error(q: int) -> float:
        err = sum(abs(a - b) for a, b in zip(qtables[0], ijg_table(STD_LUMA, q)))
        if len(qtables) > 1:
            err += 0.5 * sum(abs(a - b) for a, b in zip(qtables[1], ijg_table(STD_CHROMA, q)))
        return err
    return min(range(1, 101), key=lambda q: (error(q), -q))


def detect_jpeg_profile(path: Path) -> JpegProfile | None:
    """Read quantization tables and chroma subsampling from a JPEG header."""
    try:
        with Image.open(path) as im:
            if im.format != "JPEG" or not getattr(im, "quantization", None):
                return None
            tables = [list(im.quantization[k]) for k in sorted(im.quantization)]
            sampling = JpegImagePlugin.get_sampling(im)
    except OSError:
        return None
    if any(len(t) != 64 for t in tables):
        return None
    return JpegProfile(tuple(tuple(t) for t in tables), sampling, estimate_ijg_quality(tables))


def choose_encoding(sources: list[SourceImage], fmt: str,
                    quality: int | str) -> tuple[tuple, int, str]:
    """Return (encoding for encode_tile, effective quality for estimates, description)."""
    profiles: dict[JpegProfile, int] = {}
    for src in sources:
        prof = detect_jpeg_profile(src.image)
        if prof is not None:
            profiles[prof] = profiles.get(prof, 0) + 1
    best = min(profiles, key=lambda pr: sum(map(sum, pr.qtables))) if profiles else None

    if best is None:
        src_txt = "Source JPEG quality: not detectable"
    else:
        src_txt = f"Source JPEG quality: ~{best.est_quality} ({best.subsampling_name})"
        if len(profiles) > 1:
            qs = sorted(p.est_quality for p in profiles)
            src_txt += (f"\n  WARNING: the source images use {len(profiles)} different quantization "
                        f"tables (quality ~{qs[0]}-{qs[-1]}); using the finest (~{best.est_quality})")

    if fmt == "png":
        return ("quality", DEFAULT_QUALITY), DEFAULT_QUALITY, src_txt + "; tiles are stored as PNG"
    if quality != "source":
        return ("quality", quality), int(quality), src_txt + f"; tiles re-encoded at --quality {quality}"
    if best is None or best.subsampling < 0:
        return (("quality", DEFAULT_QUALITY), DEFAULT_QUALITY,
                src_txt + f"; falling back to --quality {DEFAULT_QUALITY}")
    encoding = ("tables", [list(t) for t in best.qtables], best.subsampling)
    return encoding, best.est_quality, src_txt + "; tiles re-encoded with the source quantization tables (1:1)"


# --------------------------------------------------------------------------------------
# Tile rendering (runs in worker processes)
# --------------------------------------------------------------------------------------

_WORKER: dict = {}


def _init_worker(staged: list[tuple[str, tuple[float, float, float, float]]], resampling: str,
                 fmt: str, encoding: tuple, background: tuple[int, int, int]) -> None:
    _WORKER["sources"] = [(path, bounds) for path, bounds in staged]
    _WORKER["datasets"] = {}
    # Close GDAL datasets before the worker interpreter shuts down (avoids noisy
    # "Error in sys.excepthook" messages when objects are torn down too late).
    multiprocessing.util.Finalize(None, _close_worker_datasets, exitpriority=100)
    _WORKER["resampling"] = Resampling[resampling]
    _WORKER["fmt"] = fmt
    _WORKER["encoding"] = encoding
    _WORKER["background"] = background


def _close_worker_datasets() -> None:
    for ds in _WORKER.get("datasets", {}).values():
        ds.close()
    _WORKER.clear()


def _dataset(path: str):
    ds = _WORKER["datasets"].get(path)
    if ds is None:
        ds = rasterio.open(path)
        _WORKER["datasets"][path] = ds
    return ds


def encode_tile(rgba: np.ndarray, fmt: str, encoding: tuple, background: tuple[int, int, int]) -> bytes:
    """rgba: (256, 256, 4) uint8 array.

    encoding: ("tables", qtables, subsampling) to reuse the source JPEG quantization 1:1,
    or ("quality", n) for a fixed JPEG quality. Ignored for PNG.
    """
    img = Image.fromarray(rgba, "RGBA")
    buf = io.BytesIO()
    if fmt == "png":
        if rgba[..., 3].min() == 255:
            img = img.convert("RGB")
        img.save(buf, "PNG", optimize=True)
    else:
        base = Image.new("RGB", img.size, background)
        base.paste(img, mask=img.getchannel("A"))
        if encoding[0] == "tables":
            base.save(buf, "JPEG", qtables=encoding[1], subsampling=encoding[2], optimize=True)
        else:
            base.save(buf, "JPEG", quality=encoding[1], optimize=True)
    return buf.getvalue()


def decode_tile(data: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(data)) as img:
        return np.asarray(img.convert("RGBA"))


def render_tile(tile: tuple[int, int, int]) -> tuple[int, int, int, bytes | None]:
    """Render one tile of the highest zoom level directly from the sources."""
    x, y, z = tile
    left, bottom, right, top = mercantile.xy_bounds(x, y, z)
    dst_transform = from_bounds(left, bottom, right, top, TILE_SIZE, TILE_SIZE)
    out = np.zeros((TILE_SIZE, TILE_SIZE, 4), dtype=np.uint8)
    filled = np.zeros((TILE_SIZE, TILE_SIZE), dtype=bool)

    for path, (sl, sb, sr, st) in _WORKER["sources"]:
        if sl >= right or sr <= left or sb >= top or st <= bottom:
            continue
        ds = _dataset(path)
        with WarpedVRT(ds, crs=WEB_MERCATOR, transform=dst_transform, width=TILE_SIZE,
                       height=TILE_SIZE, resampling=_WORKER["resampling"], add_alpha=True) as vrt:
            data = vrt.read()  # (bands + alpha, 256, 256)
        rgb = data[:-1]
        alpha = data[-1]
        if rgb.shape[0] == 1:
            rgb = np.repeat(rgb, 3, axis=0)
        take = (alpha > 0) & ~filled
        if not take.any():
            continue
        out[..., :3][take] = np.moveaxis(rgb, 0, -1)[take]
        out[..., 3][take] = alpha[take]
        filled |= take
        if filled.all():
            break

    if not filled.any():
        return x, y, z, None
    return x, y, z, encode_tile(out, _WORKER["fmt"], _WORKER["encoding"], _WORKER["background"])


def build_parent(job: tuple[int, int, int, list[bytes | None]]) -> tuple[int, int, int, bytes]:
    """Build a tile from its four children (order: top-left, top-right, bottom-left, bottom-right)."""
    x, y, z, children = job
    canvas = np.zeros((TILE_SIZE * 2, TILE_SIZE * 2, 4), dtype=np.uint8)
    for i, data in enumerate(children):
        if data is None:
            continue
        r, c = divmod(i, 2)
        canvas[r * TILE_SIZE:(r + 1) * TILE_SIZE, c * TILE_SIZE:(c + 1) * TILE_SIZE] = decode_tile(data)
    # Premultiply alpha so transparent pixels don't bleed colour into the result.
    rgb = canvas[..., :3].astype(np.float32)
    a = canvas[..., 3:4].astype(np.float32) / 255.0
    premult = np.concatenate([rgb * a, canvas[..., 3:4].astype(np.float32)], axis=-1)
    small = premult.reshape(TILE_SIZE, 2, TILE_SIZE, 2, 4).mean(axis=(1, 3))
    alpha = small[..., 3:4]
    with np.errstate(divide="ignore", invalid="ignore"):
        colour = np.where(alpha > 0, small[..., :3] / (alpha / 255.0), 0)
    out = np.concatenate([colour, alpha], axis=-1).round().clip(0, 255).astype(np.uint8)
    return x, y, z, encode_tile(out, _WORKER["fmt"], _WORKER["encoding"], _WORKER["background"])


# --------------------------------------------------------------------------------------
# MBTiles writer
# --------------------------------------------------------------------------------------

class MBTilesWriter:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            CREATE TABLE metadata (name TEXT, value TEXT);
            CREATE UNIQUE INDEX metadata_name ON metadata (name);
            CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB);
            CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_column, tile_row);
            """
        )
        self.pending = 0

    @staticmethod
    def tms_row(y: int, z: int) -> int:
        return (1 << z) - 1 - y

    def put(self, x: int, y: int, z: int, data: bytes) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO tiles VALUES (?, ?, ?, ?)", (z, x, self.tms_row(y, z), data)
        )
        self.pending += 1
        if self.pending >= 1000:
            self.conn.commit()
            self.pending = 0

    def get(self, x: int, y: int, z: int) -> bytes | None:
        row = self.conn.execute(
            "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
            (z, x, self.tms_row(y, z)),
        ).fetchone()
        return row[0] if row else None

    def tiles_at(self, z: int) -> list[tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT tile_column, tile_row FROM tiles WHERE zoom_level=?", (z,)
        ).fetchall()
        return [(col, self.tms_row(row, z)) for col, row in rows]

    def set_metadata(self, meta: dict[str, str]) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)", list(meta.items()))

    def close(self) -> None:
        self.conn.commit()
        self.conn.execute("PRAGMA journal_mode = DELETE")
        self.conn.execute("VACUUM")
        self.conn.close()


# --------------------------------------------------------------------------------------
# Main conversion
# --------------------------------------------------------------------------------------

def native_max_zoom(sources: list[SourceImage], crs: CRS) -> int:
    """Smallest zoom whose tile resolution is at least as fine as the finest source."""
    best = math.inf
    for src in sources:
        l, b, r, t = transform_bounds(crs, WEB_MERCATOR, *src.bounds, densify_pts=21)
        res = min((r - l) / src.width, (t - b) / src.height)
        best = min(best, res)
    z = math.ceil(math.log2(EARTH_CIRCUMFERENCE / (TILE_SIZE * best)))
    return max(0, min(MAX_ZOOM_LIMIT, z))


def parse_background(value: str) -> tuple[int, int, int]:
    named = {"white": (255, 255, 255), "black": (0, 0, 0)}
    if value.lower() in named:
        return named[value.lower()]
    v = value.lstrip("#")
    if len(v) == 6:
        return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)
    raise argparse.ArgumentTypeError("background must be white, black or a hex colour like #808080")


def parse_quality(value: str) -> int | str:
    if value.lower() == "source":
        return "source"
    try:
        q = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be 'source' or a number 1-95") from None
    if not 1 <= q <= 95:
        raise argparse.ArgumentTypeError("must be 'source' or a number 1-95")
    return q


def progress(label: str, done: int, total: int, started: float) -> None:
    elapsed = time.time() - started
    rate = done / elapsed if elapsed > 0 else 0
    eta = (total - done) / rate if rate > 0 else 0
    pct = 100 * done / total if total else 100
    print(f"\r  {label}: {done}/{total} ({pct:5.1f}%)  {rate:6.1f} tiles/s  ETA {eta:5.0f}s ",
          end="", flush=True)


# --------------------------------------------------------------------------------------
# Output path, write checks and disk space estimate (run before any heavy work)
# --------------------------------------------------------------------------------------

def resolve_output_path(input_dir: Path, output_dir: str, filename: str | None) -> Path:
    if filename is None:
        filename = input_dir.resolve().name or "output"
    if "/" in filename or "\\" in filename or (len(filename) > 1 and filename[1] == ":"):
        raise SystemExit(f"--filename '{filename}' contains a path; use -o/--output-dir for the folder.")
    if not filename.lower().endswith(".mbtiles"):
        filename += ".mbtiles"
    return Path(output_dir) / filename


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def bytes_per_tile(fmt: str, quality: int) -> int:
    """Conservative average tile size (a real 20 cm orthophoto at q85 averaged ~12 KB)."""
    if fmt == "png":
        return 120 * 1024
    return (16 if quality <= 85 else 24) * 1024


def estimate_space(sources: list[SourceImage], crs: CRS, minzoom: int, maxzoom: int,
                   counts: dict[int, int], fmt: str, quality: int) -> tuple[int, int, int]:
    """Return (estimated output bytes, estimated staging bytes, estimated tile count)."""
    staging = sum(s.width * s.height * (3 if s.bands >= 3 else 1) for s in sources)
    half = EARTH_CIRCUMFERENCE / 2
    merc = [transform_bounds(crs, WEB_MERCATOR, *s.bounds, densify_pts=21) for s in sources]
    tiles = 0
    for z in range(minzoom, maxzoom + 1):
        side = EARTH_CIRCUMFERENCE / (1 << z)
        # Tiles touched by each source's bounding box (upper bound; overlaps count twice).
        per_source = sum(
            (math.floor((r + half) / side) - math.floor((l + half) / side) + 1)
            * (math.floor((half - b) / side) - math.floor((half - t) / side) + 1)
            for l, b, r, t in merc
        )
        tiles += min(counts[z], per_source)
    output = int(tiles * bytes_per_tile(fmt, quality) * 1.2) + 1024 * 1024
    return output, staging, tiles


def existing_ancestor(path: Path) -> Path:
    path = path.resolve()
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def probe_writable(folder: Path, what: str) -> None:
    if folder.exists() and not folder.is_dir():
        raise SystemExit(f"The {what} '{folder}' exists but is a file, not a folder.")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".satimg2mbtiles_write_test"
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as exc:
        raise SystemExit(f"The {what} '{folder}' is not writable: {exc}") from exc


def check_target_file(target: Path) -> None:
    if target.is_dir():
        raise SystemExit(f"Output path '{target}' is a folder, not a file. "
                         f"Remove/rename it or choose another name with -f/--filename.")
    if target.exists():
        if not os.access(target, os.W_OK):
            raise SystemExit(f"Output file '{target}' is read-only. "
                             f"Remove the read-only flag or choose another name with -f.")
        # On Windows a file held open by another program (QGIS, a map viewer) cannot be renamed.
        probe = target.with_name(target.name + ".lockcheck")
        try:
            os.replace(target, probe)
        except OSError as exc:
            raise SystemExit(f"Output file '{target}' cannot be replaced - is it open in another "
                             f"program (e.g. QGIS)? Close it or choose another name with -f. ({exc})") from exc
        try:
            os.replace(probe, target)
        except OSError as exc:
            raise SystemExit(f"Could not restore '{target}' from '{probe}': {exc}") from exc
    part = target.with_name(target.name + ".part")
    if part.exists():
        try:
            part.unlink()
        except OSError as exc:
            raise SystemExit(f"Leftover '{part}' cannot be deleted: {exc}") from exc


def same_drive(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return a.anchor.lower() == b.anchor.lower()


def preflight(jobs: list["Job"], temp_dir: Path, check_space: bool, dry_run: bool) -> None:
    """Verify (before any heavy work) that output/temp are writable and have enough space."""
    targets: dict[str, Path] = {}
    for job in jobs:
        key = os.path.normcase(str(job.output.resolve()))
        if key in targets:
            raise SystemExit(f"Two jobs would write the same file: {job.output}")
        targets[key] = job.output

    if not dry_run:
        for parent in sorted({job.output.parent for job in jobs}):
            probe_writable(parent, "output folder")
        for job in jobs:
            check_target_file(job.output)
        probe_writable(temp_dir, "temp folder")
    else:
        for job in jobs:
            if job.output.is_dir():
                print(f"  WARNING: output path '{job.output}' is a folder - the conversion would fail.")

    # All outputs go to the same folder (-o); the temp folder is emptied after each job.
    output_bytes = sum(job.output_bytes for job in jobs)
    staging_bytes = max(job.staging_bytes for job in jobs)
    out_root = existing_ancestor(jobs[0].output.parent)
    tmp_root = existing_ancestor(temp_dir)
    out_free = shutil.disk_usage(out_root).free
    tmp_free = shutil.disk_usage(tmp_root).free
    shared = same_drive(out_root, tmp_root)
    print()
    if len(jobs) == 1:
        print(f"Output: {jobs[0].output}  est. ~{format_bytes(output_bytes)} "
              f"(free {format_bytes(out_free)})")
    else:
        print(f"Output ({len(jobs)} files):")
        for job in jobs:
            print(f"  {job.output}  est. ~{format_bytes(job.output_bytes)}")
        print(f"  total est. ~{format_bytes(output_bytes)} (free {format_bytes(out_free)})")
    print(f"Temp:   {temp_dir}  est. ~{format_bytes(staging_bytes)} (free {format_bytes(tmp_free)})"
          + ("  [same drive as output]" if shared else ""))

    needs = [(out_root, output_bytes + (staging_bytes if shared else 0), out_free, "output")]
    if not shared:
        needs.append((tmp_root, staging_bytes, tmp_free, "temp"))
    problems, warnings_ = [], []
    for root, need, free, label in needs:
        if need > free:
            problems.append(f"{label} drive {root.anchor or root}: needs ~{format_bytes(need)}, "
                            f"only {format_bytes(free)} free")
        elif need * 1.5 > free:
            warnings_.append(f"{label} drive {root.anchor or root}: needs ~{format_bytes(need)}, "
                             f"{format_bytes(free)} free - tight")
    for w in warnings_:
        print(f"  WARNING: {w}")
    if problems:
        msg = "Not enough disk space (estimate):\n  " + "\n  ".join(problems)
        msg += ("\nOptions: --temp-dir on another drive, a lower --maxzoom, a lower --quality, "
                "another -o folder, or --no-space-check to try anyway.")
        if dry_run or not check_space:
            print(f"  WARNING: {msg}")
        else:
            raise SystemExit(msg)
    elif not check_space:
        print("  NOTE: free-space check disabled (--no-space-check).")


def finalize_output(tmp_output: Path, output: Path, overwrite: bool = False) -> Path | None:
    """Move the finished .part file into place. Never lose the result on failure.

    Without overwrite, a file that appeared at the target during the run is left alone and the
    result is saved under a name with a timestamp instead.
    """
    existed = output.exists()
    fallback = output.with_name(f"{output.stem}_{time.strftime('%Y%m%d_%H%M%S')}{output.suffix}")
    if existed and not overwrite:
        print(f"\nWARNING: '{output}' was created by something else during the conversion; "
              f"it is not replaced (no --overwrite).")
        try:
            os.replace(tmp_output, fallback)
            print(f"  The finished result was saved as: {fallback}")
        except OSError:
            print(f"  The finished result is still available as: {tmp_output}")
        return None
    try:
        os.replace(tmp_output, output)
    except OSError as exc:
        print(f"\nERROR: could not replace '{output}': {exc}")
        print("  The file is probably open in another program (e.g. QGIS) or is not a regular file.")
        try:
            os.replace(tmp_output, fallback)
            print(f"  The finished result was saved as: {fallback}")
        except OSError:
            print(f"  The finished result is still available as: {tmp_output}")
        return None
    if existed:
        print(f"Replaced existing {output}")
    return output


def check_existing_outputs(groups: list[tuple[str, list[SourceImage]]],
                           args: argparse.Namespace) -> list[tuple[str, list[SourceImage], Path]]:
    """Resolve output paths and handle files that already exist (before any planning work).

    Returns the groups to process with their output path. Stops (SystemExit) if outputs exist
    and neither --overwrite nor --skip-existing was given; --info only warns.
    """
    planned = [(label, group, resolve_output_path(Path(label), args.output_dir, args.filename))
               for label, group in groups]
    existing = [(label, out) for label, _, out in planned if out.is_file()]
    if not existing:
        return planned

    def describe(out: Path) -> str:
        st = out.stat()
        return (f"    {out}  ({format_bytes(st.st_size)}, "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))})")

    listing = "\n".join(describe(out) for _, out in existing)
    if args.overwrite:
        print(f"NOTE: will replace {len(existing)} existing file(s) (--overwrite):\n{listing}")
        return planned
    if args.skip_existing:
        print(f"Skipping {len(existing)} job(s) whose output already exists (--skip-existing):\n{listing}")
        skip = {out for _, out in existing}
        return [item for item in planned if item[2] not in skip]
    msg = (f"Output file(s) already exist:\n{listing}\n"
           f"Use --overwrite to replace them, --skip-existing to convert only the missing ones, "
           f"or choose another -o / -f.")
    if args.info:
        print(f"WARNING: a real run would stop here. {msg}")
        return planned
    raise SystemExit(msg)


@dataclass
class Job:
    label: str
    sources: list[SourceImage]
    crs: CRS
    output: Path
    map_name: str
    wgs_bounds: tuple[float, float, float, float]
    minzoom: int
    maxzoom: int
    output_bytes: int
    staging_bytes: int
    est_tiles: int
    encoding: tuple


def plan_job(label: str, sources: list[SourceImage], output: Path, args: argparse.Namespace) -> Job:
    """Everything that can be checked/computed before rendering (CRS, bounds, zooms, size)."""
    crs = resolve_crs(sources, args.src_crs)

    src_bounds = union_bounds(sources)
    wgs_bounds = transform_bounds(crs, WGS84, *src_bounds, densify_pts=21)
    west, south, east, north = wgs_bounds
    if not (-180 <= west <= east <= 180 and -85.06 <= south <= north <= 85.06):
        raise SystemExit(f"Bounds {wgs_bounds} are outside the Web Mercator range - wrong --src-crs?")
    center_lon, center_lat = (west + east) / 2, (south + north) / 2
    print(f"WGS84 bounds: W {west:.6f}  S {south:.6f}  E {east:.6f}  N {north:.6f}")
    print(f"Centre: {center_lat:.6f}, {center_lon:.6f}  "
          f"(check: https://www.openstreetmap.org/?mlat={center_lat:.6f}&mlon={center_lon:.6f}#map=14/"
          f"{center_lat:.6f}/{center_lon:.6f})")

    native = native_max_zoom(sources, crs)
    maxzoom = args.maxzoom if args.maxzoom is not None else native
    minzoom = args.minzoom if args.minzoom is not None else max(0, maxzoom - 6)
    if not 0 <= minzoom <= maxzoom <= MAX_ZOOM_LIMIT:
        raise SystemExit(f"Invalid zoom range {minzoom}..{maxzoom}")
    counts = {z: sum(1 for _ in mercantile.tiles(west, south, east, north, zooms=z))
              for z in range(minzoom, maxzoom + 1)}
    print(f"Zoom levels: {minzoom}..{maxzoom} (native resolution ~ zoom {native})")
    print(f"Tiles to check (upper bound): {sum(counts.values())} "
          f"({', '.join(f'z{z}: {n}' for z, n in counts.items())})")
    encoding, eff_quality, quality_txt = choose_encoding(sources, args.format, args.quality)
    print(quality_txt)
    output_bytes, staging_bytes, est_tiles = estimate_space(
        sources, crs, minzoom, maxzoom, counts, args.format, eff_quality)
    print(f"Estimated tiles with imagery: ~{est_tiles}")
    return Job(label, sources, crs, output, args.name or label, wgs_bounds, minzoom, maxzoom,
               output_bytes, staging_bytes, est_tiles, encoding)


def render_tiles(job: Job, args: argparse.Namespace, staged: list, writer: "MBTilesWriter",
                 workers: int) -> dict[int, int]:
    """Render the highest zoom from the sources, then build the lower zooms from their children."""
    west, south, east, north = job.wgs_bounds
    minzoom, maxzoom = job.minzoom, job.maxzoom
    written: dict[int, int] = {}

    # 1) highest zoom from the sources
    init_args = (staged, args.resampling, args.format, job.encoding, args.background)
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                             initargs=init_args) as pool:
        tiles = [(t.x, t.y, t.z) for t in mercantile.tiles(west, south, east, north, zooms=maxzoom)]
        print(f"Rendering zoom {maxzoom} from source ({workers} worker(s)) ...")
        started = time.time()
        n = 0
        for i, (x, y, z, data) in enumerate(pool.map(render_tile, tiles, chunksize=16), 1):
            if data is not None:
                writer.put(x, y, z, data)
                n += 1
            if i % 50 == 0 or i == len(tiles):
                progress(f"z{maxzoom}", i, len(tiles), started)
        print()
        written[maxzoom] = n
        writer.conn.commit()

    # 2) lower zooms from their children. A fresh pool without open source datasets,
    #    so the memory used for reading the sources is released first.
    if minzoom < maxzoom:
        init_args = ([], args.resampling, args.format, job.encoding, args.background)
        with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                                 initargs=init_args) as pool:
            for z in range(maxzoom - 1, minzoom - 1, -1):
                children = writer.tiles_at(z + 1)
                parents = sorted({(cx // 2, cy // 2) for cx, cy in children})
                print(f"Building zoom {z} from zoom {z + 1} ...")
                started = time.time()
                for start in range(0, len(parents), PYRAMID_BATCH):
                    batch = parents[start:start + PYRAMID_BATCH]
                    jobs = [
                        (px, py, z, [writer.get(2 * px + dx, 2 * py + dy, z + 1)
                                     for dy in (0, 1) for dx in (0, 1)])
                        for px, py in batch
                    ]
                    for x, y, zz, data in pool.map(build_parent, jobs, chunksize=16):
                        writer.put(x, y, zz, data)
                    progress(f"z{z}", min(start + PYRAMID_BATCH, len(parents)), len(parents), started)
                print()
                written[z] = len(parents)
                writer.conn.commit()
    return written


def memory_status() -> tuple[int, int] | None:
    """(free, total) physical memory in bytes, or None if it cannot be determined."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            stat = MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullAvailPhys), int(stat.ullTotalPhys)
            return None
        page = os.sysconf("SC_PAGE_SIZE")
        return os.sysconf("SC_AVPHYS_PAGES") * page, os.sysconf("SC_PHYS_PAGES") * page
    except (AttributeError, OSError, ValueError):
        return None


def gdal_cache_mb(total_bytes: int | None) -> float:
    """GDAL block cache per process in MB, as GDAL interprets GDAL_CACHEMAX."""
    raw = os.environ.get("GDAL_CACHEMAX", str(WORKER_GDAL_CACHE_MB)).strip().upper()
    try:
        if raw.endswith("%"):
            pct = float(raw[:-1])
            total = total_bytes if total_bytes else 16 * 1024**3
            return total * pct / 100 / 1024**2
        for suffix, factor in (("GB", 1024.0), ("MB", 1.0), ("KB", 1 / 1024)):
            if raw.endswith(suffix):
                return float(raw[:-len(suffix)]) * factor
        value = float(raw)
        # GDAL: values below 100000 are megabytes, larger values are bytes.
        return value if value < 100_000 else value / 1024**2
    except ValueError:
        return float(WORKER_GDAL_CACHE_MB)


def worker_memory_estimate(total_bytes: int | None) -> int:
    """Estimated peak memory of one worker process in bytes."""
    return int((WORKER_BASE_MB + gdal_cache_mb(total_bytes)) * WORKER_MEMORY_MARGIN * 1024**2)


def max_workers_for_memory(free: int, per_worker: int) -> int:
    usable = free * USABLE_MEMORY_FRACTION - MAIN_PROCESS_RESERVE_MB * 1024**2
    return max(1, int(usable // per_worker))


def plan_workers(args: argparse.Namespace) -> int:
    """Decide the worker count at startup, limited by an estimate of the memory use."""
    # The estimate depends on the GDAL cache, so set our default first.
    os.environ.setdefault("GDAL_CACHEMAX", str(WORKER_GDAL_CACHE_MB))
    cpus = max(1, (os.cpu_count() or 2) - 1)
    requested = args.workers or cpus
    args.memory_worker_limit = None

    status = memory_status()
    if status is None:
        print(f"Memory: could not be determined - using {requested} worker(s) without a memory limit.")
        return requested
    free, total = status
    per_worker = worker_memory_estimate(total)
    limit = max_workers_for_memory(free, per_worker)
    args.memory_worker_limit = limit
    print(f"Memory: {format_bytes(free)} free of {format_bytes(total)}, "
          f"~{format_bytes(per_worker)} per worker -> max {limit} worker(s) ({cpus} CPUs)")

    if requested <= limit:
        return requested
    usable = max(0, free * USABLE_MEMORY_FRACTION - MAIN_PROCESS_RESERVE_MB * 1024**2)
    if not args.workers:
        print(f"  Using {limit} worker(s) instead of {cpus} because of the available memory.")
        return limit
    if args.ignore_memory_limit:
        print(f"  WARNING: running {requested} workers anyway (--ignore-memory-limit); "
              f"they need ~{format_bytes(requested * per_worker)}, this may run out of memory.")
        return requested
    print(f"  WARNING: --workers {requested} needs ~{format_bytes(requested * per_worker)}, but only "
          f"~{format_bytes(usable)} of the {format_bytes(free)} free memory are usable; limiting to "
          f"{limit} worker(s) (use --ignore-memory-limit to force {requested}).")
    return limit


def render_job(job: Job, args: argparse.Namespace, temp_dir: Path) -> tuple[Path | None, int]:
    """Stage, render and write one MBTiles file. Returns (final path or None, tile count)."""
    sources, crs, output = job.sources, job.crs, job.output
    west, south, east, north = job.wgs_bounds
    minzoom, maxzoom = job.minzoom, job.maxzoom
    center_lon, center_lat = (west + east) / 2, (south + north) / 2
    workers = args.workers
    tmp_output = output.with_name(output.name + ".part")

    started_all = time.time()
    with tempfile.TemporaryDirectory(prefix="satimg2mbtiles_", dir=temp_dir) as tmp:
        tmp_dir = Path(tmp)
        print("Staging source images ...")
        staged = []
        for i, src in enumerate(sources, 1):
            print(f"\r  {i}/{len(sources)} {src.image.name:60.60}", end="", flush=True)
            path = stage_source(src, crs, tmp_dir)
            merc_bounds = transform_bounds(crs, WEB_MERCATOR, *src.bounds, densify_pts=21)
            staged.append((str(path), merc_bounds))
        print()

        writer = MBTilesWriter(tmp_output)
        try:
            written = render_tiles(job, args, staged, writer, workers)
        except (MemoryError, BrokenProcessPool) as exc:
            writer.conn.close()
            tmp_output.unlink(missing_ok=True)
            raise SystemExit(
                f"\nERROR: the conversion ran out of memory or a worker process crashed "
                f"({type(exc).__name__}) with {workers} worker(s).\n"
                f"Close other programs or retry with fewer workers, e.g. --workers "
                f"{max(1, min(workers // 2, getattr(args, 'memory_worker_limit', None) or workers))}."
            ) from exc

        writer.set_metadata({
            "name": job.map_name,
            "description": args.description or f"Converted from {len(sources)} image(s) in {job.label}",
            "attribution": args.attribution,
            "version": "1.0",
            "type": "baselayer",
            "format": args.format,
            "bounds": f"{west:.7f},{south:.7f},{east:.7f},{north:.7f}",
            "center": f"{center_lon:.7f},{center_lat:.7f},{max(minzoom, maxzoom - 2)}",
            "minzoom": str(minzoom),
            "maxzoom": str(maxzoom),
            "scheme": "tms",
        })
        writer.close()

    total = sum(written.values())
    final = finalize_output(tmp_output, output, overwrite=args.overwrite)
    if final is None:
        return None, total

    size_mb = final.stat().st_size / 1024 / 1024
    print(f"Done in {time.time() - started_all:.0f}s: {final} "
          f"({total} tiles, {size_mb:.1f} MB)")
    print("  " + ", ".join(f"z{z}: {written[z]}" for z in sorted(written)))
    if args.max_size_mb and size_mb > args.max_size_mb:
        print(f"WARNING: file is larger than --max-size-mb {args.max_size_mb} MB. "
              f"Reduce --maxzoom or --quality.")
    return final, total


def convert(args: argparse.Namespace) -> int:
    input_dir = Path(args.input)
    recursive = args.recursive or args.per_folder
    if args.per_folder and args.filename:
        raise SystemExit("--filename cannot be used with --per-folder "
                         "(the files are named after the folders).")
    if args.per_folder and args.name:
        print(f"WARNING: --name '{args.name}' will be used for every file.")
    temp_dir = Path(args.temp_dir) if args.temp_dir else Path(tempfile.gettempdir())
    # Each worker keeps a GDAL block cache; GDAL's default (5 % of RAM per process) multiplied
    # by dozens of workers exhausts the memory. plan_workers() caps it and sizes the pool.
    args.workers = plan_workers(args)

    print(f"Scanning {input_dir.resolve()}{' (including subfolders)' if recursive else ''} ...")
    sources = discover_sources(input_dir, recursive)
    groups = group_sources(sources, input_dir, args.per_folder)
    multi = len(groups) > 1
    print(f"Found {len(sources)} georeferenced image(s)"
          + (f" in {len(groups)} folder(s)." if args.per_folder else "."))

    # Existing output files are handled first - before CRS checks, estimates or any rendering.
    planned = check_existing_outputs(groups, args)
    if not planned:
        print("Nothing to do: all output files already exist.")
        return 0
    multi = len(planned) > 1

    # Plan every job first, so problems show up before anything is rendered.
    jobs = []
    for i, (label, group, output) in enumerate(planned, 1):
        if multi:
            print(f"\n=== [{i}/{len(planned)}] {label} ({len(group)} image(s)) ===")
        jobs.append(plan_job(label, group, output, args))
    preflight(jobs, temp_dir, check_space=not args.no_space_check, dry_run=args.info)
    if args.info:
        return 0

    results = []
    for i, job in enumerate(jobs, 1):
        if multi:
            print(f"\n=== [{i}/{len(jobs)}] {job.label} ===")
        results.append((job, *render_job(job, args, temp_dir)))

    if multi:
        print("\nSummary:")
        for job, final, total in results:
            if final is None:
                print(f"  FAILED  {job.output}  (see message above; result saved under another name)")
            else:
                print(f"  {final}  {total} tiles, {final.stat().st_size / 1024 / 1024:.1f} MB")
    return 0 if all(final is not None for _, final, _ in results) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Convert georeferenced JPG orthophotos (with .jgw/.wld world files) "
                    "into an MBTiles file, e.g. for DJI Pilot 2 offline maps.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-i", "--input", default="source.jpg", help="folder with the JPG + world files")
    p.add_argument("-r", "--recursive", action="store_true",
                   help="include images in subfolders and merge everything into one file")
    p.add_argument("--per-folder", action="store_true",
                   help="one MBTiles file per (sub)folder containing images; implies -r")
    p.add_argument("-o", "--output-dir", default="output",
                   help="folder for the MBTiles file (created if missing)")
    p.add_argument("-f", "--filename", default=None,
                   help="output filename (default: <input folder name>.mbtiles; not with --per-folder)")
    p.add_argument("--temp-dir", default=None,
                   help="folder for temporary staging files (default: system temp folder)")
    existing = p.add_mutually_exclusive_group()
    existing.add_argument("--overwrite", action="store_true", help="replace existing output files")
    existing.add_argument("--skip-existing", action="store_true",
                          help="skip jobs whose output file already exists (useful with --per-folder)")
    p.add_argument("--no-space-check", action="store_true",
                   help="do not stop when the free disk space looks too small")
    p.add_argument("--src-crs", help="CRS of the source images, e.g. EPSG:31255 "
                                     "(needed if it cannot be detected)")
    p.add_argument("--minzoom", type=int, help="lowest zoom level (default: maxzoom - 6)")
    p.add_argument("--maxzoom", type=int, help="highest zoom level (default: native resolution)")
    p.add_argument("--format", choices=("jpg", "png"), default="jpg",
                   help="tile format; png keeps transparent edges but is much larger")
    p.add_argument("--quality", type=parse_quality, default="source",
                   help="JPEG tile quality: 'source' = reuse the source JPEG's quantization tables "
                        "and chroma subsampling 1:1, or a number 1-95")
    p.add_argument("--resampling", default="lanczos",
                   choices=("nearest", "bilinear", "cubic", "lanczos", "average"),
                   help="resampling used when reprojecting the source images")
    p.add_argument("--background", type=parse_background, default="white",
                   help="fill colour for areas without imagery in jpg tiles (white, black, #rrggbb)")
    p.add_argument("--workers", type=int, default=0,
                   help="worker processes (0 = CPU count - 1); limited by available memory")
    p.add_argument("--ignore-memory-limit", action="store_true",
                   help="use --workers even if the memory estimate says it is too many")
    p.add_argument("--name", default=None,
                   help="map name stored in the MBTiles metadata (default: input folder name)")
    p.add_argument("--description", default="", help="description stored in the metadata")
    p.add_argument("--attribution", default="", help="attribution / copyright stored in the metadata")
    p.add_argument("--max-size-mb", type=float, default=0,
                   help="warn if the result is larger than this (0 = no check)")
    p.add_argument("--info", action="store_true",
                   help="only print detected CRS, bounds, zoom levels, output path and "
                        "space estimate, then exit (writes nothing)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return convert(args)


if __name__ == "__main__":
    sys.exit(main())
