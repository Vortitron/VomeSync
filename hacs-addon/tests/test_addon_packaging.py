# flake8: noqa
"""Packaging contract for the Supervisor add-on (vome/).

Store installs *build this image on the user's Home Assistant*. Two things
have already broken that path in the wild:

1. ``ARG BUILD_FROM`` with no default — Supervisor 2026.04+ stopped injecting
   it, so Docker saw an empty ``FROM``.
2. ``apk add python3`` against Alpine 3.20 — that release went EOL in April
   2026, and apk then fails with ``python3 (no such package)`` even when the
   rest of Home Assistant is fine. Pre-imaged Vome Home VMs never hit this
   because they skip the Store build.

These tests keep the Dockerfile on ``base-python`` (interpreter already in
the image, no apk) and keep the store description about *what Vome does*.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADDON = ROOT / "vome"
DOCKERFILE = (ADDON / "Dockerfile").read_text(encoding="utf-8")
BUILD_YAML = (ADDON / "build.yaml").read_text(encoding="utf-8")
CONFIG = (ADDON / "config.yaml").read_text(encoding="utf-8")

PYTHON_BASE_TAG = "3.13-alpine3.22"
PYTHON_BASE_IMAGE = f"ghcr.io/home-assistant/base-python:{PYTHON_BASE_TAG}"


def _folded_description() -> str:
	match = re.search(
		r"^description:\s*>\s*\n((?:  .+\n)+)",
		CONFIG,
		re.M,
	)
	assert match, "config.yaml must have a folded (>) description"
	return " ".join(line.strip() for line in match.group(1).splitlines())


def test_dockerfile_defaults_build_from_to_base_python():
	match = re.search(r"^ARG BUILD_FROM=(.+)$", DOCKERFILE, re.M)
	assert match, "Dockerfile must default ARG BUILD_FROM so Supervisor 2026.04+ can FROM it"
	default = match.group(1).strip()
	assert default == PYTHON_BASE_IMAGE, default
	assert "FROM ${BUILD_FROM}" in DOCKERFILE or "FROM $BUILD_FROM" in DOCKERFILE


def test_dockerfile_copies_addon_config_for_panel_version():
	assert "COPY config.yaml /usr/share/vome/config.yaml" in DOCKERFILE
	assert "apk add" not in DOCKERFILE, (
		"Store builds must not apk-add — Alpine indexes are a second network "
		"dependency and fail on EOL bases. Use base-python instead."
	)


def test_build_yaml_matches_dockerfile_python_base():
	assert f"aarch64-base-python:{PYTHON_BASE_TAG}" in BUILD_YAML
	assert f"amd64-base-python:{PYTHON_BASE_TAG}" in BUILD_YAML
	assert re.search(r"base:\s*3\.20\b", BUILD_YAML) is None
	assert "apk add" not in BUILD_YAML


def test_store_description_says_what_vome_does():
	# What the panel offers today, in the order people care about it.
	description = _folded_description().lower()
	assert "from anywhere" in description
	assert "port-forwarding" in description
	assert "health score" in description
	assert "coding agent" in description
	assert "standby" in description
	assert "switches" in description
	assert "hacs" in description
	assert not description.startswith("installs the shared"), description


def _png_size(path):
	"""Width and height from a PNG's header: no Pillow for one check."""
	import struct

	head = path.read_bytes()[:24]
	assert head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR", f"{path} is not a PNG"
	return struct.unpack(">II", head[16:24])


def test_each_app_has_a_store_icon_and_logo():
	# Without these the Store shows a blank tile for the app.
	for app in ("vome", "vome_chap"):
		icon = _png_size(ROOT / app / "icon.png")
		logo = _png_size(ROOT / app / "logo.png")
		assert icon == (128, 128), (app, icon)
		assert logo == (250, 100), (app, logo)


def test_addon_version_is_quoted_semver():
	match = re.search(r'^version:\s*"([^"]+)"', CONFIG, re.M)
	assert match, "config.yaml version must be a quoted string"
	assert re.fullmatch(r"\d+\.\d+\.\d+", match.group(1)), match.group(1)


def test_addon_exposes_portal_url_config():
	assert "portal_url:" in CONFIG
	trans = (ADDON / "translations" / "en.yaml").read_text(encoding="utf-8")
	assert "Vome site URL" in trans
	assert "staging.vome.io" not in trans


def test_addon_releases_never_take_latest_from_the_integration():
	# HACS installs GitHub's "latest" release; that has to stay the
	# integration's vX.Y.Z, so add-on releases are published make_latest=false.
	script = (ROOT / "scripts" / "publish_addon_release.sh").read_text(encoding="utf-8")
	assert "'make_latest': 'false'" in script
	# The Marketplace ignores "latest" and skips only pre-releases.
	assert "'prerelease': True" in script


def test_the_repository_holds_exactly_one_manifest_json():
	# HACS's default-list check walks the whole repository for files named
	# *manifest.json and fails unless there is exactly one: the integration's.
	# The add-on's bundled copy is manifest.json.in, renamed back in the image.
	import subprocess

	tracked = subprocess.run(
		["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True,
	).stdout.split()
	manifests = [f for f in tracked if f.endswith("manifest.json")]
	assert manifests == ["custom_components/vomesync/manifest.json"], manifests
	assert "manifest.json.in" in DOCKERFILE
