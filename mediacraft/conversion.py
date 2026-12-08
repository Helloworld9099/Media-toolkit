"""Local conversion between compatible formats, with explicit routes."""
from __future__ import annotations

import contextlib
import csv
from datetime import date, time
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import tempfile
import zipfile

from PIL import Image

from .common import MediaCraftError, media_duration, require_program, run_command, run_ffmpeg, source_file
from .media_tools import IMAGE_FORMATS, VIDEO_FORMATS, _target, convert_image, convert_video

RASTER = {
    **IMAGE_FORMATS, "bmp": "BMP", "gif": "GIF", "ico": "ICO", "tiff": "TIFF",
    "tga": "TGA", "ppm": "PPM", "pcx": "PCX", "jp2": "JPEG2000", "qoi": "QOI",
}
RASTER_INPUTS = set(RASTER) | {"tif", "pbm", "pgm", "pnm", "psd", "dds", "icns", "j2k", "apng"}
RASTER_ALIASES = {"jpeg": "jpg", "tif": "tiff"}
AUDIO = {
    "mp3": ("libmp3lame", "-q:a", "2"), "wav": ("pcm_s16le",),
    "flac": ("flac",), "aac": ("aac", "-b:a", "192k"),
    "m4a": ("aac", "-b:a", "192k"), "opus": ("libopus", "-b:a", "160k"),
    "ogg": ("libvorbis", "-q:a", "5"), "aiff": ("pcm_s16be",),
    "wma": ("wmav2", "-b:a", "192k"), "ac3": ("ac3", "-b:a", "192k"),
    "alac": ("alac", "-f", "ipod"),
}
AUDIO_INPUTS = set(AUDIO) | {"aif", "aifc", "oga", "amr", "au", "spx", "m4b", "mka", "mp2", "caf"}
VIDEO = set(VIDEO_FORMATS) | {"m4v", "flv", "mpeg", "mpg", "ts", "ogv", "3gp"}
VIDEO_INPUTS = VIDEO | {"mts", "m2ts", "vob", "mxf", "asf", "f4v", "divx", "mod"}
SUBTITLE = {"srt": "srt", "vtt": "webvtt", "ass": "ass", "ssa": "ssa"}
DOCUMENT_INPUT = {
    "md": "markdown-raw_html-raw_tex", "markdown": "markdown-raw_html-raw_tex",
    "txt": "markdown-raw_html-raw_tex-smart",
    "docx": "docx", "odt": "odt", "rtf": "rtf", "epub": "epub",
    "html": "html", "htm": "html", "rst": "rst", "org": "org", "tex": "latex",
}
DOCUMENT = {"md": "markdown", "txt": "plain", "docx": "docx", "odt": "odt", "rtf": "rtf",
            "epub": "epub", "html": "html5", "rst": "rst", "org": "org", "tex": "latex",
            "pptx": "pptx"}
TABLE = {"csv", "tsv", "json", "xlsx"}
ARCHIVE = {"zip", "tar", "tar.gz", "tgz", "tar.bz2", "tbz2", "tar.xz", "txz"}
ARCHIVE_ALIAS = {"tgz": "tar.gz", "tbz2": "tar.bz2", "txz": "tar.xz"}
TAR_MODE = {"tar": "", "tar.gz": "gz", "tar.bz2": "bz2", "tar.xz": "xz"}


def extension(name: str) -> str:
    clean = str(name).lower()
    for ext in ARCHIVE:
        if "." in ext and clean.endswith("." + ext):
            return ext
    return Path(clean).suffix.lstrip(".")


def available_raster() -> set[str]:
    Image.init()
    return {k for k, fmt in RASTER.items() if fmt in Image.SAVE and k not in RASTER_ALIASES}


def routes(kind: str) -> dict[str, set[str]]:
    """Candidate outputs keyed by routing engine (not a claim about every codec)."""
    kind = RASTER_ALIASES.get(kind, kind)
    if kind in RASTER_INPUTS | {"heic", "heif"}:
        return {"image": available_raster() | {"pdf", "heic"}}
    if kind == "svg":
        return {"inkscape": {"png", "pdf"}}
    if kind in VIDEO_INPUTS:
        return {"video": VIDEO | {"gif"}, "audio": set(AUDIO), "subtitles": set(SUBTITLE)}
    if kind in AUDIO_INPUTS:
        return {"audio": set(AUDIO)}
    if kind in SUBTITLE:
        return {"subtitles": set(SUBTITLE)}
    if kind in DOCUMENT_INPUT:
        return {"pandoc": set(DOCUMENT)}
    if kind == "pdf":
        return {"poppler": {"txt"}}
    if kind in TABLE:
        return {"table": TABLE}
    if kind in ARCHIVE:
        return {"archive": {ARCHIVE_ALIAS.get(x, x) for x in ARCHIVE}}
    return {}


def format_help(source: str | None = None) -> str:
    if source:
        kind = extension(source) or source.lower().lstrip(".")
        groups = routes(kind)
        if not groups:
            raise MediaCraftError(f"No conversion routes for .{kind}.")
        return "\n".join(f"{engine}: {', '.join(sorted(outputs))}" for engine, outputs in groups.items())
    groups = {
        "Raster output (installed Pillow)": available_raster() | {"pdf"},
        "HEIC/HEIF photos (optional pillow-heif)": {"heic", "heif → raster"},
        "Vector (Inkscape)": {"svg → png/pdf"},
        "Video (FFmpeg)": VIDEO | {"gif"},
        "Audio (FFmpeg)": set(AUDIO),
        "Subtitles (FFmpeg)": set(SUBTITLE),
        "Document and ebook output (Pandoc)": set(DOCUMENT),
        "PDF text (Poppler)": {"pdf → txt"},
        "Tabular data": TABLE,
        "Archives": ARCHIVE,
    }
    return "\n".join(f"{name}: {', '.join(sorted(formats))}" for name, formats in groups.items())


@contextlib.contextmanager
def staged_output(target: Path, force: bool):
    with tempfile.TemporaryDirectory(prefix=".mediacraft-", dir=target.parent) as loc:
        staged = Path(loc) / target.name
        yield staged
        if not staged.is_file():
            raise MediaCraftError("The converter did not produce an output.")
        if force:
            os.replace(staged, target)
        else:
            try:
                os.link(staged, target)
            except FileExistsError as exc:
                raise MediaCraftError(f"Output exists: {target} (pass --force to replace it)") from exc
            except OSError as exc:
                raise MediaCraftError(f"Can't safely publish output on this filesystem: {target}: {exc}") from exc


def _raster(source: Path, stage: Path, kind: str, quality: int) -> None:
    from PIL import ImageOps
    if extension(source.name) in {"heic", "heif"} or kind == "heic":
        if not find_spec("pillow_heif"):
            raise MediaCraftError("HEIC/HEIF needs pillow-heif. Install mediacraft-cli[conversion].")
        from pillow_heif import register_heif_opener
        register_heif_opener()
    with Image.open(source) as image:
        if kind == "heic":
            ImageOps.exif_transpose(image).save(stage, "HEIF", quality=quality)
            return
        if kind == "pdf":
            pages = []
            for i in range(getattr(image, "n_frames", 1)):
                image.seek(i)
                frame = ImageOps.exif_transpose(image).convert("RGBA")
                page = Image.new("RGB", frame.size, "white")
                page.paste(frame, mask=frame.getchannel("A"))
                pages.append(page)
            pages[0].save(stage, "PDF", save_all=True, append_images=pages[1:], resolution=96)
            return
        if kind in IMAGE_FORMATS and kind not in {"webp", "avif"}:
            convert_image(source, kind, output=stage, quality=quality)
            return
        options: dict[str, object] = {}
        if kind in {"webp", "avif"}:
            options["quality"] = quality
        if kind in {"gif", "webp", "tiff"} and getattr(image, "is_animated", False):
            options["save_all"] = True
            if kind in {"gif", "webp"}:
                options["loop"] = image.info.get("loop", 1)
                durations = []
                for i in range(image.n_frames):
                    image.seek(i)
                    image.load()
                    durations.append(image.info.get("duration", 100))
                image.seek(0)
                options["duration"] = durations
            image.save(stage, RASTER[kind], **options)
            return
        frame = ImageOps.exif_transpose(image)
        if kind in {"ppm", "pcx", "qoi", "jp2", "ico"}:
            frame = frame.convert("RGBA" if kind in {"ico", "qoi", "jp2"} and "A" in frame.getbands() else "RGB")
        frame.save(stage, RASTER[kind], **options)


def _table(source: Path, stage: Path, src: str, dst: str) -> None:
    if "xlsx" in (src, dst):
        if not find_spec("openpyxl"):
            raise MediaCraftError("XLSX needs openpyxl. Install mediacraft-cli[conversion].")
        import openpyxl
    if src == "xlsx":
        workbook = openpyxl.load_workbook(source, read_only=True, data_only=True, keep_links=False)
        try:
            if len(workbook.worksheets) != 1:
                raise MediaCraftError("XLSX conversion requires one worksheet to avoid silently dropping data.")
            cells = workbook.worksheets[0].values
            fields = [str(value) if value is not None else "" for value in next(cells, [])]
            if not fields or not all(fields) or len(set(fields)) != len(fields):
                raise MediaCraftError("Expected unique, nonempty column headers.")
            rows = [dict(zip(fields, (value.isoformat() if isinstance(value, (date, time)) else value
                                     for value in row))) for row in cells]
        finally:
            workbook.close()
    elif src == "json":
        rows = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
            raise MediaCraftError("Tabular JSON must be a nonempty array of objects.")
        fields = list(dict.fromkeys(k for row in rows for k in row))
        if not fields or any(isinstance(v, (dict, list)) for row in rows for v in row.values()):
            raise MediaCraftError("Tabular JSON needs named columns and scalar values only.")
    else:
        with source.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter="," if src == "csv" else "\t", strict=True)
            fields = next(reader, [])
            if not fields or not all(fields) or len(set(fields)) != len(fields):
                raise MediaCraftError("Expected unique, nonempty column headers.")
            rows = []
            for row in reader:
                if len(row) != len(fields):
                    raise MediaCraftError(f"Wrong number of columns on line {reader.line_num}.")
                rows.append(dict(zip(fields, row)))
    if dst == "xlsx":
        from openpyxl.cell import WriteOnlyCell
        workbook = openpyxl.Workbook(write_only=True)
        sheet = workbook.create_sheet("Data")

        def cell(value):
            result = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                result.data_type = "s"
            return result

        sheet.append([cell(field) for field in fields])
        for row in rows:
            sheet.append([cell(row.get(field)) for field in fields])
        workbook.save(stage)
        workbook.close()
    elif dst == "json":
        stage.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        with stage.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, delimiter="," if dst == "csv" else "\t")
            writer.writeheader()
            writer.writerows(rows)


def _archive(source: Path, stage: Path, src: str, dst: str) -> None:
    def mode(kind, action):
        return action + ":" + TAR_MODE[kind]
    src, dst = ARCHIVE_ALIAS.get(src, src), ARCHIVE_ALIAS.get(dst, dst)
    with contextlib.ExitStack() as stack:
        reader = stack.enter_context(zipfile.ZipFile(source) if src == "zip" else tarfile.open(source, mode(src, "r")))
        writer = stack.enter_context(zipfile.ZipFile(stage, "w", compression=zipfile.ZIP_DEFLATED)
                                     if dst == "zip" else tarfile.open(stage, mode(dst, "w")))
        entries = reader.infolist() if src == "zip" else iter(reader)
        seen = set()
        total = 0
        for entry in entries:
            if src == "zip":
                name, size, directory = entry.filename, entry.file_size, entry.is_dir()
                typ = (entry.external_attr >> 16) & 0o170000
                if typ not in {0, 0o100000, 0o040000} or entry.flag_bits & 1:
                    raise MediaCraftError("Linked, special or encrypted archive entries are not supported.")
            else:
                name, size, directory = entry.name, entry.size, entry.isdir()
                if not (entry.isfile() or directory):
                    raise MediaCraftError("Linked or special archive entries are not supported.")
            clean = PurePosixPath(name)
            if directory and name in {".", "./"}:
                continue
            if (not clean.parts or clean.is_absolute() or ".." in clean.parts or "\\" in name
                    or ":" in name or any(ord(c) < 32 for c in name)):
                raise MediaCraftError(f"Unsafe archive entry name: {name!r}")
            key = clean.as_posix()
            total += size
            if key in seen or len(seen) >= 10_000 or total > 1024**3:
                raise MediaCraftError("Archive has duplicate entries or exceeds 10,000 entries / 1 GiB unpacked.")
            seen.add(key)
            if directory:
                stream = BytesIO()
            else:
                stream = reader.open(entry) if src == "zip" else reader.extractfile(entry)
            with stream:
                if dst == "zip":
                    if directory:
                        writer.writestr(key + "/", b"")
                    else:
                        with writer.open(key, "w") as result:
                            shutil.copyfileobj(stream, result)
                else:
                    info = tarfile.TarInfo(key)
                    info.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
                    info.mode, info.size = (0o755, 0) if directory else (0o644, size)
                    writer.addfile(info, None if directory else stream)


def _document(source: Path, stage: Path, src: str, dst: str) -> None:
    pandoc = require_program("pandoc")
    if dst not in {"docx", "odt", "epub", "pptx"}:
        run_command([pandoc, "--sandbox", "--standalone", "--from", DOCUMENT_INPUT[src],
                     "--to", DOCUMENT[dst], "--output", str(stage), str(source)], quiet=True)
        return
    # Sandboxed readers never open paths referenced by the input. Binary writers
    # need access to Pandoc's own reference templates on non-embedded builds.
    # Hand those writers a normalized AST with no file or URL fetch nodes.
    result = run_command([pandoc, "--sandbox", "--from", DOCUMENT_INPUT[src],
                          "--to", "json", str(source)], quiet=True)
    doc = json.loads(result.stdout)

    def clean(node):
        if isinstance(node, list):
            return [clean(x) for x in node]
        if isinstance(node, dict):
            if node.get("t") == "Image":
                return {"t": "Span", "c": [["", [], []], clean(node["c"][1])]}
            if node.get("t") == "RawInline":
                return {"t": "Str", "c": ""}
            if node.get("t") == "RawBlock":
                return {"t": "Plain", "c": []}
            if "c" in node:
                return {**node, "c": clean(node["c"])}
        return node

    doc["blocks"] = clean(doc["blocks"])
    doc["meta"] = {key: clean(value) for key, value in doc.get("meta", {}).items()
                   if key in {"title", "author", "date", "lang"}}
    parsed = stage.with_name("normalized.json")
    parsed.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    run_command([pandoc, "--standalone", "--from", "json", "--to", DOCUMENT[dst],
                 "--output", str(stage), str(parsed)], quiet=True)


def _plan(path: str | Path, format: str, output: str | Path | None, force: bool):
    source = source_file(path)
    src = extension(source.name)
    dst = format.lower().lstrip(".")
    dst = RASTER_ALIASES.get(dst, ARCHIVE_ALIAS.get(dst, dst))
    groups = routes(src)
    engine = next((name for name, outputs in groups.items() if dst in outputs), None)
    if not engine:
        raise MediaCraftError(f"Cannot convert .{src or '?'} to .{dst}. Run 'mediacraft formats {source.suffix.lstrip('.') or 'FILE'}' for options.")
    if dst == RASTER_ALIASES.get(src, ARCHIVE_ALIAS.get(src, src)) and output is None:
        raise MediaCraftError("Input and output formats match. Choose a different format or an explicit output file.")
    if "." in dst and output and str(output).lower().endswith("." + dst):
        from .common import output_path
        target = output_path(output, source, force=force)
    elif "." in dst:
        from .common import output_path
        stem = source.name[:-(len(src) + 1)]
        folder = Path(output).expanduser() if output else source.parent
        if output and folder.suffix and not folder.is_dir():
            raise MediaCraftError(f"Expected a directory or a .{dst} output file.")
        target = output_path(folder / f"{stem}.{dst}", source, force=force)
    elif "." in src and (not output or not Path(output).suffix or Path(output).is_dir()):
        from .common import output_path
        folder = Path(output).expanduser() if output else source.parent
        stem = source.name[:-(len(src) + 1)]
        target = output_path(folder / f"{stem}.{dst}", source, force=force)
    else:
        target = _target(source, output, dst, "", force)
    return source, target, src, dst, engine


def convert_batch(paths, format, *, output=None, quality=95, force=False):
    """Validate destination collisions before starting a batch."""
    plans = [_plan(path, format, output, force) for path in paths]
    sources = {plan[0] for plan in plans}
    destinations = {plan[1] for plan in plans}
    if len(destinations) != len(plans) or destinations & sources:
        raise MediaCraftError("Batch outputs conflict with each other or with an input file.")
    for plan in plans:
        yield _run(plan, quality, force)


def convert(path: str | Path, format: str, *, output: str | Path | None = None,
            quality: int = 95, force: bool = False) -> Path:
    return _run(_plan(path, format, output, force), quality, force)


def _run(plan, quality, force):
    source, target, src, dst, engine = plan
    if not 1 <= quality <= 100:
        raise MediaCraftError("Quality must be between 1 and 100.")
    try:
        with staged_output(target, force) as stage:
            if engine == "image":
                _raster(source, stage, dst, quality)
            elif engine == "video" and dst in VIDEO_FORMATS:
                convert_video(source, dst, output=stage)
            elif engine in {"video", "audio", "subtitles"}:
                args = [require_program("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                        "-protocol_whitelist", "file", "-i", str(source)]
                if engine == "audio":
                    args += ["-map", "0:a:0", "-vn", "-c:a", *AUDIO[dst]]
                elif engine == "subtitles":
                    args += ["-map", "0:s:0", "-c:s", SUBTITLE[dst]]
                elif dst == "gif":
                    args += ["-map", "0:v:0", "-vf", "fps=12,scale='min(640,iw)':-1:flags=lanczos", "-an"]
                else:
                    codecs = {"m4v": ("libx264", "aac", "mp4"), "flv": ("flv", "aac", "flv"),
                              "mpeg": ("mpeg2video", "mp2", "mpeg"), "mpg": ("mpeg2video", "mp2", "mpeg"),
                              "ts": ("libx264", "aac", "mpegts"), "ogv": ("libtheora", "libvorbis", "ogg"),
                              "3gp": ("libx264", "aac", "3gp")}
                    v, a, container = codecs[dst]
                    args += ["-map", "0:v:0", "-map", "0:a:0?", "-c:v", v, "-pix_fmt", "yuv420p",
                             "-c:a", a, "-f", container]
                run_ffmpeg([*args, str(stage)], label=f"Convert to {dst.upper()}", duration=media_duration(source))
            elif engine == "inkscape":
                run_command([require_program("inkscape"), str(source), f"--export-filename={stage}"], quiet=True)
            elif engine == "pandoc":
                _document(source, stage, src, dst)
            elif engine == "poppler":
                run_command([require_program("pdftotext"), "-layout", str(source), str(stage)], quiet=True)
            elif engine == "table":
                _table(source, stage, src, dst)
            else:
                _archive(source, stage, src, dst)
    except (OSError, ValueError, csv.Error, tarfile.TarError, zipfile.BadZipFile, RuntimeError,
            Image.DecompressionBombError) as exc:
        raise MediaCraftError(f"Could not convert {source.name}: {exc}") from exc
    return target
