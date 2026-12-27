# SatImgToMBTiles
Convert Satellite Images (Orthofoto) to MBTiles for DJIFlightController

`satimg2mbtiles.py` turns georeferenced JPG orthophotos (each with a `.jgw` / `.jpgw` / `.wld`
world file) into one raster **MBTiles** file. It uses Web Mercator, 256 px tiles in JPEG (or PNG), with
all zoom levels. The file can be loaded as an offline base map, e.g. in **DJI Pilot 2**
on the DJI RC Plus / RC Pro.

## Quick start (Windows)

1. Download Orthofotos / Satellite Images into sourcefolder (e.g. https://geodaten.bgld.gv.at/de/downloads/hoehenmodelle-orthofotos.html)
2. Put the images and their world files into a subfolder of `source.jpg\` (one subfolder per area):
   ```
   source.jpg\
       Weiden_am_See\
           7931-07.jpg
           7931-07.jgw
           7931-08.jpg
           7931-08.jgw
   ```
3. Check what the script detects (CRS, location, zoom levels, output files, disk space):
   ```
   run.bat --per-folder --info
   ```
4. Sample Conversation Call #1
   ```
   run.bat --per-folder --src-crs EPSG:31259
   ```
   This writes one file per subfolder, e.g. `output\Weiden_am_See.mbtiles`.
   For another location: `run.bat -i D:\Ortho\Weiden_am_See -o D:\Maps --src-crs EPSG:31259`
   creates `D:\Maps\Weiden_am_See.mbtiles`. Use `-f` to choose another filename.

4. Sample Conversation Call #2
   ```
   \run.ps1 -i .\source.jpg\Weiden_am_See\ -o .\target.mbtiles\ --src-crs EPSG:31259 --description "MBTiles for usage on 'DJI RC Plus 2' created based on https://geodaten.bgld.gv.at/de/downloads/hoehenmodelle-orthofotos.html by oliver retzl" --attribution "Map material licensed on https://creativecommons.org/licenses/by/4.0/deed.de"
   ```


`run.bat` and `run.ps1` do the same thing; `run.bat` just calls `run.ps1`. On the first start they create a
local Python environment in `.venv\` and install the dependencies from `requirements.txt`.
Nothing is installed globally. They reinstall automatically when `requirements.txt` changes.
Double-clicking `run.bat` converts `source.jpg\` with the default settings and keeps the window open.

Requirements: Python 3.12+ (the start script prefers 3.14/3.13/3.12 through the `py` launcher, because
`rasterio` publishes wheels for new Python versions with some delay). GDAL does not need a separate
install; the `rasterio` wheel bundles it.

## Coordinate system (`--src-crs`)

World files contain **no** coordinate system information. The script looks for it in this order:

1. `--src-crs EPSG:xxxx` on the command line
2. a sidecar file: `<image>.prj` or `<image>.jpg.aux.xml`
3. a guess from the coordinate values. Only WGS84 lon/lat is detected automatically. For any other
   coordinate range the script lists likely candidates and asks you to choose one with `--src-crs`.

Common systems for Austrian orthophotos:

| EPSG  | Name | Typical coordinates (Vienna) |
|-------|------|------------------------------|
| 31254 | MGI / Austria GK West (M28) | x within ±150 km, y ≈ 250-420 km |
| 31255 | MGI / Austria GK Central (M31) | " |
| 31256 | MGI / Austria GK East (M34) | x ≈ 2 800, y ≈ 340 000 |
| 31257 | MGI / Austria GK M28 (BMN, false easting 150 km) | x ≈ 150 000 ± 150 km, y ≈ 250-420 km |
| 31258 | MGI / Austria GK M31 (BMN, false easting 450 km) | x ≈ 450 000 ± 150 km, y ≈ 250-420 km |
| 31259 | MGI / Austria GK M34 (BMN, false easting 750 km) | x ≈ 752 800, y ≈ 340 000 (e.g. Burgenland: x ≈ 787 500, y ≈ 310 000) |
| 31287 | MGI / Austria Lambert | x ≈ 625 000, y ≈ 482 000 |
| 3416  | ETRS89 / Austria Lambert | x ≈ 625 000, y ≈ 482 000 |
| 25833 | ETRS89 / UTM 33N | x ≈ 601 800, y ≈ 5 339 400 |

The data provider's metadata says which one is correct. Always run `--info` first and open the
printed OpenStreetMap link: it must point to the right place. If you pick the wrong GK zone, the
map ends up about 220 km off.

## Options

```
run.bat [-i source.jpg] [-r | --per-folder] [-o output] [-f NAME] [--overwrite | --skip-existing] [--temp-dir DIR] [--no-space-check]
        [--src-crs EPSG:31256]
        [--minzoom N] [--maxzoom N] [--format jpg|png] [--quality source|1-95]
        [--resampling lanczos] [--background white|black|#rrggbb]
        [--workers N] [--ignore-memory-limit] [--name "Orthofoto"] [--attribution "..."]
        [--max-size-mb N] [--info]
```

* `-i/--input`: folder with the JPG + world files (default `source.jpg`). Only images directly in
  this folder are used, unless `-r` or `--per-folder` is given.
* `-r/--recursive`: include images in all subfolders and merge them into **one** file.
* `--per-folder`: write **one file per subfolder** that contains images (implies `-r`). See below.
* `-o/--output-dir`: folder for the result (default `output`, created if missing).
* `-f/--filename`: name of the result (default: `<input folder name>.mbtiles`; `.mbtiles` is
  appended if missing). The map name in the metadata (`--name`) also defaults to the input folder name.
* `--overwrite`: replace output files that already exist. Without it the script stops (see below).
* `--skip-existing`: skip jobs whose output file already exists, e.g. after adding a new folder
  with `--per-folder`.
* `--temp-dir`: folder for the temporary staging files (default: the system temp folder). Use a
  drive with enough free space for large datasets.
* `--maxzoom`: by default, the zoom level that matches the native image resolution (e.g. 20 cm → z19).
  Each zoom level less roughly quarters the file size.
* `--minzoom`: defaults to `maxzoom - 6`. Lower zooms are cheap, because each one is a quarter of the size of the next.
* `--format png`: keeps transparent edges (JPEG fills them with `--background`), but the files are much larger.
* `--quality`: JPEG quality of the tiles. The default `source` reuses the source JPEG's own
  quantization tables and chroma subsampling 1:1 (see below). A number 1-95 (e.g. `--quality 85`)
  sets a fixed quality instead.
* `--max-size-mb`: warns if the result exceeds the given size.
* `--workers`: number of parallel worker processes (default: CPU count − 1). It is always limited by the
  available memory (see below). `--ignore-memory-limit` uses the given number anyway.

## Several folders (`-r` / `--per-folder`)

```
source.jpg\
    Weiden_am_See\   *.jpg + *.jgw
    Neusiedl\
        2023\        *.jpg + *.jgw
```

* `run.bat -r ...` merges everything into one map: `output\source.jpg.mbtiles`.
* `run.bat --per-folder ...` writes `output\Weiden_am_See.mbtiles` and `output\Neusiedl_2023.mbtiles`.
  Nested folder names are joined with `_`. Images directly in the input folder go into a file named
  after the input folder. `-f` cannot be used with `--per-folder`.

The CRS is determined per folder, so different `.prj` files per folder work. All folders are planned and
checked (CRS, writability, disk space) **before** the first one is rendered. Folders whose names
start with `.` are skipped.

## JPEG quality (`--quality source`)

The script reads the quantization tables of the source JPGs and prints the detected quality, e.g.
`Source JPEG quality: ~78 (4:2:0)`. By default the tiles are encoded with **exactly these tables
and the same chroma subsampling**, so the map has the same compression level as the original. A
higher quality would only make the file bigger without adding detail, and a lower one would lose detail.

This is not a lossless copy: every tile is reprojected and resampled from the source pixels, so
the JPEG data has to be encoded again. Encoding with the source's own tables keeps the extra loss
to a minimum. If the images in one folder use different tables, the finest ones (the highest quality)
are used and a warning is printed. With `--format png`, `--quality` has no effect.

## Memory

The first line of every run shows the free memory and how many workers fit, e.g.
`Memory: 9.5 GB free of 15.6 GB, ~308 MB per worker -> max 20 worker(s) (31 CPUs)`.

* Each worker needs about 140 MB, plus its GDAL block cache (128 MB by default), plus 15 % margin.
  Measured on a real orthophoto, a worker peaked at about 260 MB.
* Only 70 % of the free memory is used, minus about 600 MB for the main process.
* If `--workers` asks for more than fits, the script warns and uses the maximum. Add
  `--ignore-memory-limit` to run the requested number anyway, which may run out of memory.
* GDAL's own default cache is 5 % of RAM **per process**. With many CPUs that alone can exceed the
  RAM, so the script sets `GDAL_CACHEMAX=128` for its workers. If you set `GDAL_CACHEMAX` yourself,
  your value is used and the estimate per worker grows accordingly.

## Checks at startup

Before doing any heavy work, the script checks:

* that the output file does **not exist yet**. If it does, the script stops right after scanning and
  lists the existing file(s) with size and date. Use `--overwrite` to replace them, or `--skip-existing`
  to convert only the missing ones. `--info` only warns. If a file appears at the target while a
  long conversion is running, it is not replaced either: the result is saved with a timestamp in the name.
* that the output folder and the temp folder exist (or can be created) and are writable;
* that the target file is not a folder, not read-only, and not open in another program (e.g. QGIS);
* that there is enough free disk space. This is an **estimate**: the staging files need about the
  uncompressed size of all images (width × height × 3 bytes) in the temp folder, and the result
  needs about 16 KB per tile (JPEG, quality ≤ 85) plus 20 % margin. A real 20 cm orthophoto
  averaged about 12 KB per tile. If temp and output are on the same drive, both are added together.

If there is not enough space, the script stops and suggests what to change. `--no-space-check`
continues anyway (with a warning). `--info` shows the planned output path and the estimate
without writing anything. If replacing the target still fails at the very end, the finished
result is saved under a name with a timestamp instead of being lost.

You can also run the script directly in the venv:
`.venv\Scripts\python satimg2mbtiles.py --help`

## How it works

1. Each JPG is converted once into a temporary tiled GeoTIFF, because JPEG has no fast random access.
2. The highest zoom level is reprojected directly from the sources into EPSG:3857, in parallel worker
   processes. Where images overlap, the first one in alphabetical order wins.
3. Every lower zoom level is built by downsampling the four child tiles.
4. Tiles are stored in MBTiles 1.3 format (TMS row order), with `name`, `format`, `bounds`,
   `center`, `minzoom`, `maxzoom` and `type=baselayer` in the metadata.

## Using it in DJI Pilot 2

Copy the `.mbtiles` file to the controller (USB or microSD) and import it as a custom / offline
base map in Pilot 2's map settings. The exact menu names, the supported zoom range and any file size
limit depend on the Pilot 2 firmware version, so check them in the DJI documentation for your
controller. If an import fails or is slow, try a smaller file (`--maxzoom` one lower or
`--quality 75`).

You can check the file beforehand in QGIS: drag it into the map window and compare it with an
OpenStreetMap layer.

## Development

```
.venv\Scripts\pip install pytest
.venv\Scripts\python -m pytest
```

The tests generate small synthetic georeferenced JPGs and check CRS detection, tile placement
(TMS row flip), the zoom pyramid and the metadata.
