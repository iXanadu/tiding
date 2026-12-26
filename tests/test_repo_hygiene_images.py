"""Run the public-repo gate against isolated Git indexes and working trees."""

from pathlib import Path
from shutil import copy2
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


def check(expected, *args):
    result = subprocess.run([SCRIPT, *args], capture_output=True, text=True)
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


def test_commit_metadata(monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Allowed")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Allowed")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.org")
    git("commit", "-qm", "Clean", "--allow-empty")
    assert "denylist enforced" in check(0, "--commits", "HEAD^..HEAD")

    monkeypatch.setenv("GIT_AUTHOR_NAME", "ForbiddenWord")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "forbiddenword@example.org")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "ForbiddenWord")
    personal_email = "{}@{}".format("person", "invalid.invalid")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", personal_email)
    git("commit", "-qm", "Flagged", "--allow-empty")
    Path("drawing.png").touch()

    assert "REQUIRED-REVIEW" in check(3)
    output = check(1, "--commits", "HEAD^..HEAD")
    sha = git("rev-parse", "--short", "HEAD")
    for field in ("author name", "author email", "committer name", "committer email"):
        assert f"✗ {sha} {field}\n" in output
    assert "forbiddenword" not in output.lower()
    assert personal_email not in output


def test_invalid_commit_range():
    result = subprocess.run(
        [SCRIPT, "--commits", "missing..HEAD"], capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "Git could not read the commit range" in result.stderr
    assert "violate the assume-public doctrine" not in result.stdout


@pytest.fixture
def pre_push():
    # The hook runs from the repository root during a push.
    Path("scripts").mkdir()
    copy2(SCRIPT, Path("scripts") / SCRIPT.name)
    hook = SCRIPT.parents[1] / ".githooks/pre-push"

    def run(*updates):
        return subprocess.run(
            [hook, "origin", "."], input="\n".join((*updates, "")),
            capture_output=True, text=True,
        )

    return run


def flagged_commit(monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("GIT_AUTHOR_NAME", "ForbiddenWord")
        env.setenv("GIT_AUTHOR_EMAIL", "test@example.org")
        env.setenv("GIT_COMMITTER_NAME", "Allowed")
        env.setenv("GIT_COMMITTER_EMAIL", "test@example.org")
        git("commit", "-qm", "Flagged", "--allow-empty")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize("remote_digit", ["0", "1"], ids=["new-branch", "missing-remote"])
def test_pre_push_falls_back_to_remote_tracking_refs(pre_push, monkeypatch, remote_digit):
    flagged = flagged_commit(monkeypatch)
    git("commit", "-qm", "Clean", "--allow-empty")
    tip = git("rev-parse", "HEAD")
    update = f"refs/heads/new {tip} refs/heads/new {remote_digit * len(tip)}"

    result = pre_push(update)
    assert result.returncode == 1
    assert f"✗ {git('rev-parse', '--short', flagged)} author name" in result.stdout
    assert "Refusing push" in result.stderr

    git("update-ref", "refs/remotes/origin/main", flagged)
    result = pre_push(update)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "denylist enforced" in result.stdout


def test_pre_push_branch_deletion(pre_push):
    remote = git("rev-parse", "HEAD")
    Path(".hygiene-denylist").unlink()
    result = pre_push(f"(delete) {'0' * len(remote)} refs/heads/old {remote}")
    assert result.returncode == 0
    assert result.stdout == result.stderr == ""


def test_pre_push_checks_second_ref(pre_push, monkeypatch):
    base = git("rev-parse", "HEAD")
    git("commit", "-qm", "Clean", "--allow-empty")
    clean = git("rev-parse", "HEAD")
    flagged = flagged_commit(monkeypatch)
    result = pre_push(
        f"refs/heads/first {clean} refs/heads/first {base}",
        f"refs/heads/second {flagged} refs/heads/second {clean}",
    )
    assert result.returncode == 1
    assert "denylist enforced" in result.stdout
    assert f"✗ {git('rev-parse', '--short', flagged)} author name" in result.stdout
    assert "failed for refs/heads/second" in result.stderr
