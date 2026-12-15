"""Run the public-repo gate against isolated Git indexes and working trees."""

from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/repo-hygiene-check.sh"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.org")
    Path(".hygiene-denylist").write_text("forbiddenword\n")
    Path(".gitignore").write_text(".hygiene-denylist\nignored.png\n")
    git("add", ".gitignore")
    git("commit", "-qm", "Initial")


def check(expected):
    result = subprocess.run([SCRIPT], capture_output=True, text=True)
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout


def test_text_only_verdict():
    Path("ignored.png").touch()
    Path("drawing.svg").touch()
    assert check(0) == "✓ repo-hygiene: clean (denylist enforced; 1 tracked + 1 new files scanned)\n"


def test_untracked_screenshot():
    Path("screenshot.png").touch()
    output = check(3)
    assert "!!! REQUIRED-REVIEW screenshot.png" in output
    assert "repo-hygiene: clean" not in output
    assert "text clean" in output and "1 image NOT checked" in output


def test_staged_formats_and_case():
    names = ["Screen.JPG", "CAPTURE.jpeg", "gRab.gif", "mugSHOT.webp",
             "a b.bmp", "a.tif", "b.tiff", "c.heic", "d.ico"]
    for name in names:
        Path(name).touch()
    git("add", "--", *names)
    output = check(3)
    assert "9 images NOT checked" in output
    assert output.count("REQUIRED-REVIEW") == len(names)
    assert output.count("!!!") == 4
    for name in names:
        assert f"REQUIRED-REVIEW {name}" in output


@pytest.mark.parametrize("image_only", [True, False], ids=["image-only", "with-review"])
def test_committed_image_requires_review(image_only):
    image = Path("secret.png")
    image.touch()
    reviews = Path(".hygiene-images")
    reviews.write_text(f"{git('hash-object', image)} {image}\n")
    git("add", image, reviews)
    assert image.name not in check(0)
    if image_only:
        git("commit", "-qm", "Image only", "--only", "--", image)
        git("restore", "--staged", "--", reviews)
        assert "REQUIRED-REVIEW secret.png" in check(3)
    else:
        git("commit", "-qm", "Image and review")
        assert image.name not in check(0)
        image.write_bytes(b"changed")
        assert image.name in check(3)


def test_review_requires_staged_record_and_exact_blob():
    image = Path("sample.png")
    image.write_bytes(b"reviewed")
    blob = git("hash-object", image)
    reviews = Path(".hygiene-images")
    reviews.write_text(f"{blob} {image}\n")
    assert image.name in check(3)
    git("add", reviews, image)
    assert image.name not in check(0)
    image.write_bytes(b"replacement")
    assert image.name in check(3)
    git("add", image)
    image.write_bytes(b"reviewed")
    assert check(3).count("REQUIRED-REVIEW") == 1


def test_text_finding_takes_precedence():
    Path("drawing.svg").write_text("forbiddenword")
    Path("photo.png").touch()
    output = check(1)
    assert "denylist: forbiddenword" in output
    assert "REQUIRED-REVIEW photo.png" in output
    assert "text clean" not in output
