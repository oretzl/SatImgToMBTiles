import io
import sqlite3
import sys
from pathlib import Path

import mercantile
import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import satimg2mbtiles as s2m  # noqa: E402


def make_image(folder: Path, name: str, width: int, height: int,
               ulx_center: float, uly_center: float, res: float, colour=None,
               quality: int = 95, subsampling: int = -1) -> Path:
    """Write a JPG + .jgw world file (world file coords refer to the pixel centre)."""
    folder.mkdir(parents=True, exist_ok=True)
    if colour is None:
        yy, xx = np.mgrid[0:height, 0:width]
        arr = np.stack([(xx * 255 // width), (yy * 255 // height), np.full_like(xx, 128)], -1)
    else:
        arr = np.zeros((height, width, 3)) + colour
    img_path = folder / f"{name}.jpg"
    Image.fromarray(arr.astype(np.uint8), "RGB").save(img_path, quality=quality,
                                                      subsampling=subsampling)
    (folder / f"{name}.jgw").write_text(f"{res}\n0\n0\n{-res}\n{ulx_center}\n{uly_center}\n")
    return img_path


def read_tiles(path: Path):
    conn = sqlite3.connect(path)
    meta = dict(conn.execute("SELECT name, value FROM metadata"))
    tiles = conn.execute("SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles").fetchall()
    conn.close()
    return meta, tiles


def test_read_world_file_shifts_to_pixel_corner(tmp_path):
    wf = tmp_path / "a.jgw"
    wf.write_text("0.5\n0\n0\n-0.5\n1000.25\n2000.75\n")
    t = s2m.read_world_file(wf)
    assert t.a == 0.5 and t.e == -0.5
    assert t.c == pytest.approx(1000.0)
    assert t.f == pytest.approx(2001.0)


def test_guess_crs():
    crs, _ = s2m.guess_crs((16.3, 48.1, 16.4, 48.2))
    assert crs is not None and crs.to_epsg() == 4326

    # Vienna in MGI / Austria GK East (false northing -5000 km)
    crs, candidates = s2m.guess_crs((2000, 339_000, 4000, 341_000))
    assert crs is None
    assert any("31256" in c for c in candidates)
    assert not any("UTM" in c for c in candidates)

    # Vienna in UTM 33N
    crs, candidates = s2m.guess_crs((600_000, 5_330_000, 602_000, 5_332_000))
    assert crs is None
    assert any("UTM" in c for c in candidates)
    assert not any("31256" in c for c in candidates)


def test_missing_crs_asks_for_src_crs(tmp_path):
    make_image(tmp_path / "src", "a", 64, 64, 600_000, 5_340_000, 1.0)
    with pytest.raises(SystemExit) as exc:
        s2m.main(["-i", str(tmp_path / "src"), "--info"])
    assert "--src-crs" in str(exc.value)


def test_image_without_world_file_is_skipped(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    Image.new("RGB", (10, 10)).save(src / "orphan.jpg")
    assert s2m.main(["-i", str(src), "--info"]) == 0
    assert "orphan.jpg" in capsys.readouterr().out


def test_full_conversion_utm(tmp_path):
    # Two adjacent 1 m/px images near Vienna (UTM 33N), 512 x 384 px each.
    src = tmp_path / "src"
    make_image(src, "west", 512, 384, 600_000.5, 5_340_000 - 0.5, 1.0)
    make_image(src, "east", 512, 384, 600_512.5, 5_340_000 - 0.5, 1.0, colour=(200, 30, 30))
    out = tmp_path / "out" / "map.mbtiles"

    rc = s2m.main(["-i", str(src), "-o", str(out.parent), "-f", "map", "--src-crs", "EPSG:32633",
                   "--workers", "2", "--minzoom", "12", "--name", "Test",
                   "--temp-dir", str(tmp_path / "staging")])
    assert rc == 0 and out.exists()
    assert not out.with_name(out.name + ".part").exists()
    assert list((tmp_path / "staging").iterdir()) == []  # temp files cleaned up

    meta, tiles = read_tiles(out)
    assert meta["format"] == "jpg"
    assert meta["type"] == "baselayer"
    assert meta["name"] == "Test"
    maxzoom = int(meta["maxzoom"])
    assert int(meta["minzoom"]) == 12
    # 1 m/px at 48 deg N -> native zoom 17 (tile res at z17 ~ 0.8 m Mercator ~ 0.53 m ground)
    assert maxzoom == 17

    west, south, east, north = map(float, meta["bounds"].split(","))
    assert 16.3 < west < east < 16.4
    assert 48.1 < south < north < 48.25

    zooms = {z for z, *_ in tiles}
    assert zooms == set(range(12, maxzoom + 1))

    # Every stored tile must be a valid 256x256 JPEG, and the TMS row must be flipped:
    # the XYZ tile computed from the bounds must exist in the DB at row 2^z-1-y.
    stored = {(z, c, r) for z, c, r, _ in tiles}
    for z in range(12, maxzoom + 1):
        expected = list(mercantile.tiles(west, south, east, north, zooms=z))
        for t in expected:
            assert (z, t.x, (1 << z) - 1 - t.y) in stored
    for _, _, _, data in tiles[:20]:
        with Image.open(io.BytesIO(data)) as img:
            assert img.format == "JPEG" and img.size == (256, 256)

    # The east image is solid red: a tile fully inside it must be reddish.
    lon = (west + east) / 2 + (east - west) / 4
    lat = (south + north) / 2
    t = mercantile.tile(lon, lat, maxzoom)
    conn = sqlite3.connect(out)
    data = conn.execute("SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                        (maxzoom, t.x, (1 << maxzoom) - 1 - t.y)).fetchone()[0]
    conn.close()
    with Image.open(io.BytesIO(data)) as img:
        r, g, b = np.asarray(img.convert("RGB"))[128, 128]
    assert r > 150 and g < 80 and b < 80


def test_png_format_and_wgs84_autodetect(tmp_path):
    src = tmp_path / "src"
    make_image(src, "a", 300, 200, 16.37, 48.21, 0.00002)
    out = tmp_path / "map.mbtiles"
    assert s2m.main(["-i", str(src), "-o", str(tmp_path), "-f", "map.mbtiles", "--format", "png",
                     "--workers", "1",
                     "--minzoom", "15", "--maxzoom", "16"]) == 0
    meta, tiles = read_tiles(out)
    assert meta["format"] == "png"
    assert {z for z, *_ in tiles} == {15, 16}
    with Image.open(io.BytesIO(tiles[0][3])) as img:
        assert img.format == "PNG"


def test_output_path_is_folder_fails_before_rendering(tmp_path):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    out = tmp_path / "target.mbtiles"
    out.mkdir()
    with pytest.raises(SystemExit) as exc:
        s2m.main(["-i", str(src), "-o", str(tmp_path), "-f", "target", "--workers", "1"])
    assert "is a folder" in str(exc.value)
    assert not (tmp_path / "target.mbtiles.part").exists()


def test_failed_replace_keeps_result(tmp_path, monkeypatch, capsys):
    part = tmp_path / "map.mbtiles.part"
    part.write_bytes(b"result")
    out = tmp_path / "map.mbtiles"
    real_replace = s2m.os.replace

    def flaky_replace(a, b):
        if Path(b) == out:
            raise PermissionError(5, "Access denied")
        return real_replace(a, b)

    monkeypatch.setattr(s2m.os, "replace", flaky_replace)
    assert s2m.finalize_output(part, out) is None
    saved = [p for p in tmp_path.glob("map_*.mbtiles")]
    assert len(saved) == 1 and saved[0].read_bytes() == b"result"
    assert str(saved[0]) in capsys.readouterr().out


def test_resolve_output_path(tmp_path):
    inp = tmp_path / "Weiden_am_See"
    assert s2m.resolve_output_path(inp, "out", None) == Path("out") / "Weiden_am_See.mbtiles"
    assert s2m.resolve_output_path(inp, "out", "karte") == Path("out") / "karte.mbtiles"
    assert s2m.resolve_output_path(inp, "out", "k.MBTiles") == Path("out") / "k.MBTiles"
    for bad in ("sub/k", "sub\\k", "C:k"):
        with pytest.raises(SystemExit, match="output-dir"):
            s2m.resolve_output_path(inp, "out", bad)


def test_default_filename_and_name_from_input_folder(tmp_path):
    src = tmp_path / "Weiden_am_See"
    make_image(src, "a", 200, 200, 16.37, 48.21, 0.00002)
    out_dir = tmp_path / "new" / "output"  # does not exist yet -> created
    assert s2m.main(["-i", str(src), "-o", str(out_dir), "--workers", "1",
                     "--minzoom", "16", "--maxzoom", "16"]) == 0
    meta, _ = read_tiles(out_dir / "Weiden_am_See.mbtiles")
    assert meta["name"] == "Weiden_am_See"


def test_info_writes_nothing(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    out_dir = tmp_path / "not_created"
    assert s2m.main(["-i", str(src), "-o", str(out_dir), "--info"]) == 0
    assert not out_dir.exists()
    assert "src.mbtiles" in capsys.readouterr().out


def test_space_estimate_is_plausible(tmp_path):
    # 1200 x 1200 m at 0.2 m/px, Vienna, GK East. Native zoom 19 -> roughly 6000x6000 px
    # Mercator coverage / 256^2 ~ 600 tiles at z19 (the real run produced 600 / 846 total).
    src = tmp_path / "src"
    for i in range(2):
        for j in range(2):
            make_image(src, f"o{i}{j}", 3000, 3000, 2000.1 + i * 600, 339999.9 - j * 600, 0.2,
                       colour=(90, 120, 80))
    sources = s2m.discover_sources(src)
    from rasterio.crs import CRS
    crs = CRS.from_epsg(31256)
    counts = {z: len(list(mercantile.tiles(16.359, 48.1876, 16.3752, 48.1984, zooms=z)))
              for z in range(13, 20)}
    out_b, stage_b, tiles = s2m.estimate_space(sources, crs, 13, 19, counts, "jpg", 85)
    assert 846 <= tiles <= 1000
    assert stage_b == 4 * 3000 * 3000 * 3
    assert 10 * 2**20 < out_b < 30 * 2**20


def test_not_enough_space_stops_before_staging(tmp_path, monkeypatch):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    real = s2m.shutil.disk_usage
    monkeypatch.setattr(s2m.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=1000))
    called = []
    monkeypatch.setattr(s2m, "stage_source", lambda *a: called.append(a))
    with pytest.raises(SystemExit, match="Not enough disk space"):
        s2m.main(["-i", str(src), "-o", str(tmp_path / "out"), "--workers", "1"])
    assert not called


def test_no_space_check_continues(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    real = s2m.shutil.disk_usage
    monkeypatch.setattr(s2m.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=1000))
    assert s2m.main(["-i", str(src), "-o", str(tmp_path / "out"), "--workers", "1",
                     "--no-space-check", "--minzoom", "14", "--maxzoom", "14"]) == 0
    assert "Not enough disk space" in capsys.readouterr().out
    assert (tmp_path / "out" / "src.mbtiles").exists()


def test_locked_target_detected(tmp_path, monkeypatch):
    target = tmp_path / "map.mbtiles"
    target.write_bytes(b"old")
    real_replace = s2m.os.replace

    def locked(a, b):
        if Path(a) == target:
            raise PermissionError(32, "used by another process")
        return real_replace(a, b)

    monkeypatch.setattr(s2m.os, "replace", locked)
    with pytest.raises(SystemExit, match="open in another"):
        s2m.check_target_file(target)
    assert target.read_bytes() == b"old"


# --- recursive input / --per-folder --------------------------------------------------

def make_tree(root: Path) -> None:
    """root/A/a.jpg (Vienna west) and root/B/C/c.jpg (further east), both WGS84."""
    make_image(root / "A", "a", 200, 200, 16.30, 48.21, 0.00002)
    make_image(root / "B" / "C", "c", 200, 200, 16.50, 48.21, 0.00002, colour=(200, 30, 30))
    make_image(root / ".hidden", "h", 50, 50, 10.0, 47.0, 0.0001)  # must be ignored


def test_non_recursive_suggests_r(tmp_path):
    make_tree(tmp_path / "src")
    with pytest.raises(SystemExit) as exc:
        s2m.main(["-i", str(tmp_path / "src"), "--info"])
    assert "-r" in str(exc.value) and "--per-folder" in str(exc.value)


def test_discover_recursive_skips_hidden(tmp_path):
    make_tree(tmp_path / "src")
    names = sorted(s.image.name for s in s2m.discover_sources(tmp_path / "src", recursive=True))
    assert names == ["a.jpg", "c.jpg"]


def test_recursive_merges_into_one_file(tmp_path):
    make_tree(tmp_path / "src")
    out = tmp_path / "out"
    assert s2m.main(["-i", str(tmp_path / "src"), "-r", "-o", str(out), "--workers", "1",
                     "--minzoom", "14", "--maxzoom", "14"]) == 0
    assert [p.name for p in out.glob("*.mbtiles")] == ["src.mbtiles"]
    meta, _ = read_tiles(out / "src.mbtiles")
    west, _, east, _ = map(float, meta["bounds"].split(","))
    assert west < 16.31 and east > 16.50  # covers both folders


def test_per_folder_one_file_each(tmp_path):
    make_tree(tmp_path / "src")
    out = tmp_path / "out"
    assert s2m.main(["-i", str(tmp_path / "src"), "--per-folder", "-o", str(out), "--workers", "1",
                     "--minzoom", "14", "--maxzoom", "15"]) == 0
    assert sorted(p.name for p in out.glob("*.mbtiles")) == ["A.mbtiles", "B_C.mbtiles"]
    meta_a, tiles_a = read_tiles(out / "A.mbtiles")
    meta_c, tiles_c = read_tiles(out / "B_C.mbtiles")
    assert meta_a["name"] == "A" and meta_c["name"] == "B_C"
    assert float(meta_a["bounds"].split(",")[2]) < 16.31   # A only covers the west image
    assert float(meta_c["bounds"].split(",")[0]) > 16.49   # B_C only the east image
    assert not ({(z, c, r) for z, c, r, _ in tiles_a} & {(z, c, r) for z, c, r, _ in tiles_c})


def test_per_folder_rejects_filename(tmp_path):
    make_tree(tmp_path / "src")
    with pytest.raises(SystemExit, match="--per-folder"):
        s2m.main(["-i", str(tmp_path / "src"), "--per-folder", "-f", "x"])


def test_per_folder_space_check_before_any_job(tmp_path, monkeypatch):
    make_tree(tmp_path / "src")
    real = s2m.shutil.disk_usage
    monkeypatch.setattr(s2m.shutil, "disk_usage", lambda p: real(p)._replace(free=1000))
    called = []
    monkeypatch.setattr(s2m, "stage_source", lambda *a: called.append(a))
    with pytest.raises(SystemExit, match="Not enough disk space"):
        s2m.main(["-i", str(tmp_path / "src"), "--per-folder", "-o", str(tmp_path / "out")])
    assert not called


def test_per_folder_info_lists_all_and_writes_nothing(tmp_path, capsys):
    make_tree(tmp_path / "src")
    out = tmp_path / "out"
    assert s2m.main(["-i", str(tmp_path / "src"), "--per-folder", "-o", str(out), "--info"]) == 0
    text = capsys.readouterr().out
    assert "A.mbtiles" in text and "B_C.mbtiles" in text and "2 files" in text
    assert not out.exists()


def test_per_folder_images_in_root_use_root_name(tmp_path):
    root = tmp_path / "Region"
    make_image(root, "top", 64, 64, 16.37, 48.21, 0.0001)
    make_image(root / "Sub", "s", 64, 64, 16.47, 48.21, 0.0001)
    groups = s2m.group_sources(s2m.discover_sources(root, recursive=True), root, per_folder=True)
    assert sorted(label for label, _ in groups) == ["Region", "Sub"]


# --- source JPEG quality detection / 1:1 quantization passthrough -------------------

from PIL import JpegImagePlugin  # noqa: E402


def first_tile(path: Path) -> Image.Image:
    conn = sqlite3.connect(path)
    data = conn.execute("SELECT tile_data FROM tiles ORDER BY zoom_level DESC LIMIT 1").fetchone()[0]
    conn.close()
    return Image.open(io.BytesIO(data))


def tables(img: Image.Image) -> list[list[int]]:
    return [list(img.quantization[k]) for k in sorted(img.quantization)]


@pytest.mark.parametrize("q", [30, 60, 78, 95])
def test_detect_quality(tmp_path, q):
    img = make_image(tmp_path, f"q{q}", 64, 64, 16.37, 48.21, 0.0001, quality=q)
    prof = s2m.detect_jpeg_profile(img)
    assert abs(prof.est_quality - q) <= 2
    assert prof.subsampling == 2  # Pillow's default chroma subsampling is 4:2:0
    assert s2m.detect_jpeg_profile(tmp_path / "q_missing.jpg") is None


def test_detect_subsampling(tmp_path):
    img = make_image(tmp_path, "s444", 64, 64, 16.37, 48.21, 0.0001, quality=80, subsampling=0)
    prof = s2m.detect_jpeg_profile(img)
    assert prof.subsampling == 0 and prof.subsampling_name == "4:4:4"


def test_default_copies_source_tables_1to1(tmp_path, capsys):
    src = tmp_path / "src"
    img = make_image(src, "a", 300, 300, 16.37, 48.21, 0.00002, quality=72, subsampling=1)
    out = tmp_path / "out"
    assert s2m.main(["-i", str(src), "-o", str(out), "--workers", "1",
                     "--minzoom", "15", "--maxzoom", "16"]) == 0
    assert "~72 (4:2:2)" in capsys.readouterr().out
    with Image.open(img) as source:
        src_tables, src_ss = tables(source), JpegImagePlugin.get_sampling(source)
    conn = sqlite3.connect(out / "src.mbtiles")
    blobs = [r[0] for r in conn.execute("SELECT tile_data FROM tiles")]
    conn.close()
    for data in blobs:  # every zoom level uses the same tables
        with Image.open(io.BytesIO(data)) as tile:
            assert tables(tile) == src_tables
            assert JpegImagePlugin.get_sampling(tile) == src_ss


def test_explicit_quality_overrides_source(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 300, 300, 16.37, 48.21, 0.00002, quality=72)
    ref = make_image(tmp_path / "ref", "r", 64, 64, 0, 0, 1, quality=85)
    out = tmp_path / "out"
    assert s2m.main(["-i", str(src), "-o", str(out), "--workers", "1", "--quality", "85",
                     "--minzoom", "16", "--maxzoom", "16"]) == 0
    assert "re-encoded at --quality 85" in capsys.readouterr().out
    with first_tile(out / "src.mbtiles") as tile, Image.open(ref) as r:
        assert tables(tile) == tables(r)


def test_mixed_sources_use_finest_tables(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "low", 200, 200, 16.30, 48.21, 0.00002, quality=60)
    hi = make_image(src, "high", 200, 200, 16.31, 48.21, 0.00002, quality=90)
    encoding, eff, text = s2m.choose_encoding(s2m.discover_sources(src), "jpg", "source")
    with Image.open(hi) as h:
        assert encoding[0] == "tables" and encoding[1] == tables(h)
    assert eff == 90 and "different quantization" in text


@pytest.mark.parametrize("bad", ["abc", "0", "96"])
def test_quality_argument_validation(bad, capsys):
    with pytest.raises(SystemExit):
        s2m.build_parser().parse_args(["--quality", bad])
    assert "source" in capsys.readouterr().err


def test_quality_argument_values():
    p = s2m.build_parser()
    assert p.parse_args([]).quality == "source"
    assert p.parse_args(["--quality", "Source"]).quality == "source"
    assert p.parse_args(["--quality", "80"]).quality == 80


# --- memory: worker count, GDAL cache, out-of-memory handling ------------------------

GB = 1024**3


def workers_args(*argv):
    return s2m.build_parser().parse_args(list(argv))


@pytest.fixture
def machine(monkeypatch):
    """32 CPUs, default GDAL cache; tests set the free memory via the returned function."""
    monkeypatch.setattr(s2m.os, "cpu_count", lambda: 32)
    monkeypatch.delenv("GDAL_CACHEMAX", raising=False)

    def set_memory(free_gb, total_gb=16):
        value = None if free_gb is None else (int(free_gb * GB), int(total_gb * GB))
        monkeypatch.setattr(s2m, "memory_status", lambda: value)
    return set_memory


def expected_limit(free_gb, total_gb=16):
    per = s2m.worker_memory_estimate(int(total_gb * GB))
    return s2m.max_workers_for_memory(int(free_gb * GB), per)


def test_plan_workers_enough_memory(machine, capsys):
    machine(512, 1024)
    assert s2m.plan_workers(workers_args()) == 31
    assert s2m.plan_workers(workers_args("--workers", "8")) == 8
    out = capsys.readouterr().out
    assert "Memory:" in out and "WARNING" not in out


def test_plan_workers_caps_explicit_workers_and_warns(machine, capsys):
    machine(2)
    limit = expected_limit(2)
    assert 1 <= limit < 31
    assert s2m.plan_workers(workers_args("--workers", "31")) == limit
    out = capsys.readouterr().out
    assert "WARNING: --workers 31" in out and f"limiting to {limit}" in out
    assert "--ignore-memory-limit" in out


def test_plan_workers_ignore_memory_limit(machine, capsys):
    machine(2)
    assert s2m.plan_workers(workers_args("--workers", "31", "--ignore-memory-limit")) == 31
    assert "anyway" in capsys.readouterr().out


def test_plan_workers_default_capped_with_note_only(machine, capsys):
    machine(2)
    assert s2m.plan_workers(workers_args()) == expected_limit(2)
    out = capsys.readouterr().out
    assert "instead of 31" in out and "WARNING" not in out


def test_plan_workers_memory_unknown(machine, capsys):
    machine(None)
    assert s2m.plan_workers(workers_args("--workers", "12")) == 12
    assert "could not be determined" in capsys.readouterr().out


@pytest.mark.parametrize("cache, expected_mb", [
    ("128", 128), ("1024", 1024), ("512MB", 512), ("1GB", 1024),
    ("10%", 0.1 * 16 * 1024), (str(256 * 1024**2), 256), ("nonsense", 128),
])
def test_gdal_cache_parsing(monkeypatch, cache, expected_mb):
    monkeypatch.setenv("GDAL_CACHEMAX", cache)
    assert s2m.gdal_cache_mb(16 * GB) == pytest.approx(expected_mb)


def test_bigger_gdal_cache_means_fewer_workers(machine, monkeypatch):
    machine(8)
    default = s2m.plan_workers(workers_args())
    monkeypatch.setenv("GDAL_CACHEMAX", "1024")
    assert s2m.plan_workers(workers_args()) < default


def test_memory_check_runs_before_scanning(machine, tmp_path, capsys):
    machine(8)
    with pytest.raises(SystemExit, match="Input folder not found"):
        s2m.main(["-i", str(tmp_path / "missing"), "--info"])
    out = capsys.readouterr().out
    assert out.index("Memory:") < out.index("Scanning")


def test_info_prints_memory_line(machine, tmp_path, capsys):
    machine(8)
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    assert s2m.main(["-i", str(src), "--info", "--workers", "500"]) == 0
    out = capsys.readouterr().out
    assert "Memory:" in out and "WARNING: --workers 500" in out


def test_memory_status_reports_something():
    status = s2m.memory_status()
    assert status is None or (0 < status[0] <= status[1])


def test_gdal_cache_limited_for_workers(tmp_path, monkeypatch):
    monkeypatch.delenv("GDAL_CACHEMAX", raising=False)
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    assert s2m.main(["-i", str(src), "-o", str(tmp_path / "out"), "--workers", "1",
                     "--minzoom", "14", "--maxzoom", "14"]) == 0
    assert s2m.os.environ["GDAL_CACHEMAX"] == str(s2m.WORKER_GDAL_CACHE_MB)


def test_user_gdal_cache_respected(tmp_path, monkeypatch):
    monkeypatch.setenv("GDAL_CACHEMAX", "512")
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    assert s2m.main(["-i", str(src), "-o", str(tmp_path / "out"), "--workers", "1",
                     "--minzoom", "14", "--maxzoom", "14"]) == 0
    assert s2m.os.environ["GDAL_CACHEMAX"] == "512"


def test_out_of_memory_gives_clear_message(tmp_path, monkeypatch):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)

    def boom(*a, **k):
        raise MemoryError("Unable to allocate 1.00 MiB")

    monkeypatch.setattr(s2m, "render_tiles", boom)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        s2m.main(["-i", str(src), "-o", str(out), "--workers", "8"])
    assert "--workers 4" in str(exc.value)
    assert not list(out.glob("*.part"))


# --- existing output files: stop / --overwrite / --skip-existing ---------------------

def small_args(src, out, *extra):
    return ["-i", str(src), "-o", str(out), "--workers", "1", "--minzoom", "14", "--maxzoom", "14",
            *extra]


def test_existing_output_stops_before_planning(tmp_path, monkeypatch):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    out = tmp_path / "out"
    out.mkdir()
    (out / "src.mbtiles").write_bytes(b"old map")
    called = []
    monkeypatch.setattr(s2m, "plan_job", lambda *a: called.append("plan"))
    monkeypatch.setattr(s2m, "stage_source", lambda *a: called.append("stage"))
    with pytest.raises(SystemExit) as exc:
        s2m.main(small_args(src, out))
    msg = str(exc.value)
    assert "src.mbtiles" in msg and "--overwrite" in msg and "--skip-existing" in msg
    assert not called
    assert (out / "src.mbtiles").read_bytes() == b"old map"


def test_overwrite_replaces_existing(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    out = tmp_path / "out"
    out.mkdir()
    (out / "src.mbtiles").write_bytes(b"old map")
    assert s2m.main(small_args(src, out, "--overwrite")) == 0
    assert "will replace 1 existing" in capsys.readouterr().out
    meta, tiles = read_tiles(out / "src.mbtiles")
    assert meta["name"] == "src" and tiles


def test_per_folder_existing_stop_and_skip(tmp_path, capsys):
    make_tree(tmp_path / "src")
    out = tmp_path / "out"
    out.mkdir()
    (out / "A.mbtiles").write_bytes(b"keep me")

    with pytest.raises(SystemExit) as exc:
        s2m.main(small_args(tmp_path / "src", out, "--per-folder"))
    assert "A.mbtiles" in str(exc.value) and "B_C.mbtiles" not in str(exc.value)
    assert not (out / "B_C.mbtiles").exists()

    assert s2m.main(small_args(tmp_path / "src", out, "--per-folder", "--skip-existing")) == 0
    assert "Skipping 1 job" in capsys.readouterr().out
    assert (out / "A.mbtiles").read_bytes() == b"keep me"
    assert (out / "B_C.mbtiles").exists()

    # everything exists now -> nothing to do
    assert s2m.main(small_args(tmp_path / "src", out, "--per-folder", "--skip-existing")) == 0
    assert "Nothing to do" in capsys.readouterr().out


def test_overwrite_and_skip_are_exclusive(capsys):
    with pytest.raises(SystemExit):
        s2m.build_parser().parse_args(["--overwrite", "--skip-existing"])
    assert "not allowed with" in capsys.readouterr().err


def test_info_warns_about_existing_output(tmp_path, capsys):
    src = tmp_path / "src"
    make_image(src, "a", 64, 64, 16.37, 48.21, 0.0001)
    out = tmp_path / "out"
    out.mkdir()
    (out / "src.mbtiles").write_bytes(b"old map")
    assert s2m.main(["-i", str(src), "-o", str(out), "--info"]) == 0
    assert "a real run would stop here" in capsys.readouterr().out


def test_finalize_does_not_replace_without_overwrite(tmp_path, capsys):
    part = tmp_path / "map.mbtiles.part"
    part.write_bytes(b"new result")
    out = tmp_path / "map.mbtiles"
    out.write_bytes(b"appeared during the run")
    assert s2m.finalize_output(part, out, overwrite=False) is None
    assert out.read_bytes() == b"appeared during the run"
    saved = list(tmp_path.glob("map_*.mbtiles"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"new result"
    assert "not replaced" in capsys.readouterr().out


def test_finalize_replaces_with_overwrite(tmp_path):
    part = tmp_path / "map.mbtiles.part"
    part.write_bytes(b"new result")
    out = tmp_path / "map.mbtiles"
    out.write_bytes(b"old")
    assert s2m.finalize_output(part, out, overwrite=True) == out
    assert out.read_bytes() == b"new result"
