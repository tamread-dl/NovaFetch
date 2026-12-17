"""Filename sanitisation, traversal defence, collisions, header parsing."""

from pathlib import Path

from novafetch.engine.filenames import (
    filename_from_content_disposition,
    filename_from_url,
    resolve_collision,
    sanitize_filename,
)


def test_plain_name_unchanged():
    assert sanitize_filename("movie.mp4") == "movie.mp4"


def test_path_traversal_stripped():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("..\\..\\windows\\evil.exe") == "evil.exe"
    assert sanitize_filename("/absolute/path/file.zip") == "file.zip"


def test_illegal_windows_chars_replaced():
    assert sanitize_filename('a<b>c:d"e|f?g*h.txt') == "a_b_c_d_e_f_g_h.txt"


def test_reserved_device_names_defused():
    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename("nul.txt") == "_nul.txt"
    assert sanitize_filename("COM1.log") == "_COM1.log"
    assert sanitize_filename("console.txt") == "console.txt"


def test_trailing_dots_and_spaces_stripped():
    assert sanitize_filename("file.txt...") == "file.txt"
    assert sanitize_filename("file.txt   ") == "file.txt"


def test_empty_and_dots_only_fall_back():
    assert sanitize_filename("") == "download"
    assert sanitize_filename(None) == "download"
    assert sanitize_filename("...") == "download"
    assert sanitize_filename("../..") == "download"


def test_long_name_truncated_keeping_extension():
    name = "a" * 300 + ".zip"
    result = sanitize_filename(name)
    assert len(result) <= 200
    assert result.endswith(".zip")


def test_collision_renaming(tmp_path: Path):
    target = tmp_path / "file.bin"
    assert resolve_collision(target) == target
    target.write_bytes(b"x")
    assert resolve_collision(target) == tmp_path / "file (1).bin"
    (tmp_path / "file (1).bin").write_bytes(b"x")
    assert resolve_collision(target) == tmp_path / "file (2).bin"


def test_filename_from_url():
    assert filename_from_url("https://example.com/a/b/file.zip") == "file.zip"
    assert (
        filename_from_url("https://example.com/file%20name.zip?token=abc")
        == "file name.zip"
    )
    assert filename_from_url("https://example.com/") is None
    assert filename_from_url("https://example.com/dir/") == "dir"


def test_content_disposition_quoted_and_unquoted():
    assert (
        filename_from_content_disposition('attachment; filename="report.pdf"')
        == "report.pdf"
    )
    assert (
        filename_from_content_disposition("attachment; filename=report.pdf")
        == "report.pdf"
    )
    assert filename_from_content_disposition("attachment") is None
    assert filename_from_content_disposition(None) is None


def test_content_disposition_rfc5987_utf8():
    # "ملف.zip" percent-encoded UTF-8
    header = "attachment; filename*=UTF-8''%D9%85%D9%84%D9%81.zip"
    assert filename_from_content_disposition(header) == "ملف.zip"


def test_content_disposition_traversal_sanitised():
    header = 'attachment; filename="../../evil.exe"'
    assert filename_from_content_disposition(header) == "evil.exe"
