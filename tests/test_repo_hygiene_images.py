"""Run the public-repo gate against isolated Git indexes and working trees."""

from pathlib import Path
from shutil import copy2
import os
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/repo-hygiene-check.sh"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def commit(*args, author_name="Test", author_email="test@example.org",
           committer_name="Test", committer_email="test@example.org"):
    subprocess.check_call(["git", "commit", *args], env={
        **os.environ,
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": committer_name,
        "GIT_COMMITTER_EMAIL": committer_email,
    })


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    git("init", "-q")
    Path(".hygiene-denylist").write_text("forbiddenword\n")
    Path(".gitignore").write_text(".hygiene-denylist\nignored.png\n")
    git("add", ".gitignore")
    commit("-qm", "Initial")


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
        commit("-qm", "Image only", "--only", "--", image)
        git("restore", "--staged", "--", reviews)
        assert "REQUIRED-REVIEW secret.png" in check(3)
    else:
        commit("-qm", "Image and review")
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


def test_commit_metadata():
    commit("-qm", "Clean", "--allow-empty")
    assert "denylist enforced" in check(0, "--commits", "HEAD^..HEAD")

    personal_email = "{}@{}".format("person", "invalid.invalid")
    commit(
        "-qm", "Flagged", "--allow-empty",
        author_name="ForbiddenWord", author_email="forbiddenword@example.org",
        committer_name="ForbiddenWord", committer_email=personal_email,
    )
    Path("drawing.png").touch()

    assert "REQUIRED-REVIEW" in check(3)
    output = check(1, "--commits", "HEAD^..HEAD")
    sha = git("rev-parse", "--short", "HEAD")
    for field in ("author name", "author email", "committer name", "committer email"):
        assert f"✗ {sha} {field}\n" in output
    assert "forbiddenword" not in output.lower()
    assert personal_email not in output


@pytest.mark.parametrize("user,domain", [
    ("someone", "other.invalid"),
    ("agent", "noreply.invalid.example-real.com"),
    ("codex", "noreply.invalidextra"),
])
def test_launcher_noreply_commit_email(user, domain):
    builder_email = "codex@" + "noreply.invalid"
    commit("-qm", "Builder", "--allow-empty",
           author_email=builder_email, committer_email=builder_email)
    assert "denylist enforced" in check(0, "--commits", "HEAD^..HEAD")

    personal_email = f"{user}@{domain}"
    commit("-qm", "Flagged", "--allow-empty",
           author_email=personal_email, committer_email=personal_email)
    sha = git("rev-parse", "--short", "HEAD")
    output = check(1, "--commits", "HEAD^..HEAD")
    assert f"✗ {sha} author email\n" in output
    assert f"✗ {sha} committer email\n" in output


@pytest.mark.parametrize("template,user,domain,expected", [
    ("{}", "codex", "noreply.invalid", 0),
    ("Codex <{}> wrote", "codex", "noreply.invalid", 0),
    ("x:1:{}", "codex", "noreply.invalid", 0),
    ("{}", "agent", "noreply.invalid.example-real.com", 1),
    ("{}", "codex", "noreply.invalidextra", 1),
])
def test_launcher_noreply_file_scan(template, user, domain, expected):
    line = template.format(f"{user}@{domain}")
    Path("text.txt").write_text(line + "\n")
    output = check(expected)
    if expected:
        assert "personal email address" in output
        assert line in output
    else:
        assert "denylist enforced" in output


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


def flagged_commit():
    commit("-qm", "Flagged", "--allow-empty", author_name="ForbiddenWord")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize("remote_digit", ["0", "1"], ids=["new-branch", "missing-remote"])
def test_pre_push_falls_back_to_remote_tracking_refs(pre_push, remote_digit):
    flagged = flagged_commit()
    commit("-qm", "Clean", "--allow-empty")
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


def test_pre_push_checks_second_ref(pre_push):
    base = git("rev-parse", "HEAD")
    commit("-qm", "Clean", "--allow-empty")
    clean = git("rev-parse", "HEAD")
    flagged = flagged_commit()
    result = pre_push(
        f"refs/heads/first {clean} refs/heads/first {base}",
        f"refs/heads/second {flagged} refs/heads/second {clean}",
    )
    assert result.returncode == 1
    assert "denylist enforced" in result.stdout
    assert f"✗ {git('rev-parse', '--short', flagged)} author name" in result.stdout
    assert "failed for refs/heads/second" in result.stderr
