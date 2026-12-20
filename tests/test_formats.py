"""Formats that were accepted, and then read as nothing or as noise."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from muster.extract import decode_text, extract_text, open_image


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-8-sig", "utf-32"])
def test_wide_text_is_read_as_text(encoding: str) -> None:
    text = "Mietvertrag für die Wohnung, 1200 EUR"
    assert extract_text(text.encode(encoding), "text/plain", "a.txt") == text


def test_ordinary_text_is_not_mistaken_for_wide() -> None:
    assert decode_text("Größe".encode("cp1252")) == "Größe"
    assert decode_text("Größe".encode()) == "Größe"
    assert decode_text(b"") == ""
    assert decode_text("日本語のメモ".encode("utf-8")) == "日本語のメモ"


@pytest.mark.skipif(not shutil.which("sips"), reason="needs macOS")
def test_an_iphone_photo_is_opened_and_dated(tmp_path) -> None:
    from PIL import Image

    from muster.api import _render_thumb
    from muster.fileingest import exif_date

    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = "2026:03:04 05:06:07"
    Image.new("RGB", (320, 200), "red").save(tmp_path / "a.jpg", exif=exif)
    photo = tmp_path / "a.heic"
    made = subprocess.run(
        ["sips", "-s", "format", "heic", str(tmp_path / "a.jpg"), "--out", str(photo)],
        capture_output=True,
    )
    if made.returncode or not photo.exists():
        pytest.skip("this Mac cannot write HEIC")
    assert open_image(photo.read_bytes()).size == (320, 200)
    assert (exif_date(photo) or "").startswith("2026-03-04T05:06:07")
    assert _render_thumb(photo.read_bytes(), "image/heic", 96)
