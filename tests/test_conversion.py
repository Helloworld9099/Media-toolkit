from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

from PIL import Image

from mediacraft.cli import main
from mediacraft.common import MediaCraftError
from mediacraft.conversion import convert, convert_batch, format_help


class ConversionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def text(self, name, text):
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_image_jpeg_alpha_tiff_and_pdf(self):
        png = self.folder / "square.png"
        Image.new("RGBA", (32, 32), (255, 0, 0, 0)).save(png)
        with Image.open(convert(png, "tiff")) as image:
            self.assertEqual((image.format, image.mode), ("TIFF", "RGBA"))
        with Image.open(convert(png, "jpg")) as image:
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
        self.assertTrue(convert(png, "pdf").read_bytes().startswith(b"%PDF"))

    def test_image_animated_gif_to_webp(self):
        gif = self.folder / "frames.gif"
        a = Image.new("RGB", (20, 20), "red")
        b = Image.new("RGB", (20, 20), "blue")
        a.save(gif, save_all=True, append_images=[b], loop=0, duration=[150, 300])
        with Image.open(convert(gif, "webp")) as image:
            self.assertEqual(image.n_frames, 2)
            image.load()
            self.assertEqual(image.info["duration"], 150)
            image.seek(1)
            image.load()
            self.assertEqual(image.info["duration"], 300)

    def test_table_roundtrip_and_no_overwrite(self):
        source = self.text("items.csv", 'fruit,note\npear,"a,b"\n')
        target = convert(source, "json")
        self.assertEqual(json.loads(target.read_text()), [{"fruit": "pear", "note": "a,b"}])
        with self.assertRaisesRegex(MediaCraftError, "overwrite the input"):
            convert(source, "csv", output=source, force=True)
        with self.assertRaisesRegex(MediaCraftError, "Output exists"):
            convert(source, "json")
        self.assertIn("pear", convert(target, "tsv").read_text())

    def test_reject_nested_json_and_keep_existing_output(self):
        source = self.text("nested.json", '[{"items":[1,2]}]')
        dest = self.text("nested.csv", "keep me")
        with self.assertRaisesRegex(MediaCraftError, "scalar"):
            convert(source, "csv", force=True)
        self.assertEqual(dest.read_text(), "keep me")

    def test_archive_roundtrip(self):
        original = self.folder / "input.zip"
        with zipfile.ZipFile(original, "w") as archive:
            archive.writestr("empty/", "")
            archive.writestr("sub/a.txt", "hello")
        gz = convert(original, "tgz")
        with tarfile.open(gz) as archive:
            self.assertEqual(archive.extractfile("sub/a.txt").read(), b"hello")
        newzip = convert(gz, "zip", output=self.folder / "new.zip")
        with zipfile.ZipFile(newzip) as archive:
            self.assertEqual(archive.read("sub/a.txt"), b"hello")
            self.assertIn("empty/", archive.namelist())

    def test_archive_rejects_traversal_and_links(self):
        archive = self.folder / "input.zip"
        with zipfile.ZipFile(archive, "w") as out:
            out.writestr("../elsewhere.txt", "test")
        with self.assertRaisesRegex(MediaCraftError, "Unsafe archive entry"):
            convert(archive, "tar")
        tar = self.folder / "linked.tar"
        with tarfile.open(tar, "w") as out:
            info = tarfile.TarInfo("linked")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/hosts"
            out.addfile(info)
        with self.assertRaisesRegex(MediaCraftError, "Linked or special"):
            convert(tar, "zip")
        self.assertFalse((self.folder / "linked.zip").exists())

    def test_unknown_and_incompatible_formats(self):
        self.assertIn("flac", format_help("song.wav"))
        with self.assertRaisesRegex(MediaCraftError, "Cannot convert .wav to .png"):
            convert(self.text("song.wav", "dummy"), "png")
        with self.assertRaisesRegex(MediaCraftError, "No conversion routes"):
            format_help("data.exe")

    def test_batch_cli(self):
        files = [self.text(f"{idx}.csv", "one,two\nx,y\n") for idx in range(2)]
        output = self.folder / "out.v1"
        output.mkdir()
        self.assertEqual(main(["convert", *map(str, files), "tsv", "-o", str(output)]), 0)
        self.assertEqual(sorted(x.name for x in output.iterdir()), ["0.tsv", "1.tsv"])

    def test_batch_rejects_colliding_outputs(self):
        for name in ("left", "right"):
            folder = self.folder / name
            folder.mkdir()
            (folder / "same.csv").write_text("a,b\nx,y\n")
        inputs = [self.folder / name / "same.csv" for name in ("left", "right")]
        target = self.folder / "out"
        with self.assertRaisesRegex(MediaCraftError, "conflict"):
            list(convert_batch(inputs, "tsv", output=target, force=True))
        self.assertEqual(list(target.iterdir()), [])

    @unittest.skipUnless(find_spec("openpyxl"), "openpyxl is not installed")
    def test_spreadsheets_values_and_formula_like_strings(self):
        import openpyxl
        csv = self.text("items.csv", "name,value\nx,=1+2\n")
        sheet = convert(csv, "xlsx")
        workbook = openpyxl.load_workbook(sheet)
        try:
            cell = workbook.active["B2"]
            self.assertEqual((cell.value, cell.data_type), ("=1+2", "s"))
            self.assertEqual(json.loads(convert(sheet, "json").read_text()),
                             [{"name": "x", "value": "=1+2"}])
            workbook.create_sheet("extra")
            workbook.save(sheet)
            with self.assertRaisesRegex(MediaCraftError, "one worksheet"):
                convert(sheet, "tsv")
        finally:
            workbook.close()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    def test_audio_video_and_subtitle(self):
        path = self.folder / "test.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=48x48:r=25",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "0.35", "-c:v", "libx264",
                        "-c:a", "aac", str(path)], check=True)
        self.assertTrue(convert(path, "webm").stat().st_size)
        self.assertTrue(convert(path, "gif").read_bytes().startswith(b"GIF"))
        self.assertTrue(convert(path, "wav").read_bytes().startswith(b"RIFF"))
        self.assertTrue(convert(path, "mp3").stat().st_size > 100)
        subtitle = self.text("demo.srt", "1\n00:00:00,000 --> 00:00:00,300\nHi\n\n")
        self.assertIn("WEBVTT", convert(subtitle, "vtt").read_text())
        with self.assertRaisesRegex(MediaCraftError, "matches no streams"):
            convert(path, "srt")

    @unittest.skipUnless(shutil.which("pandoc"), "Pandoc is not installed")
    def test_document_conversion(self):
        source = self.text("readme.md", "# Example\n\nHello from MediaCraft.\n")
        doc = convert(source, "docx")
        self.assertTrue(zipfile.is_zipfile(doc))
        self.assertIn("Hello from MediaCraft", convert(doc, "txt").read_text())
        self.assertTrue(zipfile.is_zipfile(convert(source, "epub")))
        self.assertTrue(zipfile.is_zipfile(convert(source, "pptx")))

    @unittest.skipUnless(shutil.which("inkscape"), "Inkscape is not installed")
    def test_vector_conversion(self):
        src = self.text("tile.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="blue"/></svg>')
        with Image.open(convert(src, "png")) as img:
            self.assertEqual(img.size, (20, 20))


if __name__ == "__main__":
    unittest.main()
