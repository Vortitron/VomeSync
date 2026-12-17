#!/usr/bin/env bash
# Tests that need a current Home Assistant Core (hacs-addon/tests_core).
# The main suite pins Core 2023.7 on Python 3.10; these use Home Assistant's
# own pytest-homeassistant on Python 3.14, in their own venv built with uv.
# The package's release number is the Core release it installs: bump
# HA_VERSION and the component pins below together.
set -euo pipefail
cd "$(dirname "$0")/.."
# Not a uv inside .venv-core: that venv is about to be replaced.
UV="${UV:-$(which -a uv 2>/dev/null | grep -v '/\.venv-core/' | head -n1)}"
UV="${UV:-$HOME/.local/bin/uv}"
HA_VERSION="2026.12.2"
if ! .venv-core/bin/python -c "import pytest_homeassistant, homeassistant.const as c, sys; sys.exit(c.__version__ != '$HA_VERSION')" 2>/dev/null; then
	# Also replaces a venv from the retired pytest-homeassistant-custom-component.
	"$UV" venv -q --clear --python 3.14 .venv-core
	# websockets: the manifest requirement HA would install for the integration.
	"$UV" pip install -q --python .venv-core/bin/python "pytest-homeassistant==$HA_VERSION" "websockets>=11.0.0"
fi
# What the Vome AI entities need loaded (ai_task pulls in conversation and
# camera; stt the Assist pipeline): the requirements of those Core
# components, which pytest-homeassistant does not install.
# Pinned to what Core $HA_VERSION asks for; added to an existing venv too.
if ! .venv-core/bin/python -c "import hassil, turbojpeg, pymicro_vad" 2>/dev/null; then
	"$UV" pip install -q --python .venv-core/bin/python "hassil==3.13.1" \
		"home-assistant-intents==2026.12.1" "gazetteer-matcher==1.1.0" \
		"PyTurboJPEG==1.8.3" "pymicro-vad==1.0.1" "pyspeex-noise==1.0.2"
fi
# The Supervisor client the hassio component brings (its manifest's pin for
# Core $HA_VERSION): the ESPHome add-on lookup goes through it.
if ! .venv-core/bin/python -c "import aiohasupervisor" 2>/dev/null; then
	"$UV" pip install -q --python .venv-core/bin/python "aiohasupervisor==0.11.0"
fi
# -p no:respx: let Home Assistant install its httpx alias before respx loads.
exec .venv-core/bin/python -m pytest hacs-addon/tests_core -q -p no:cacheprovider -p no:respx \
	-o asyncio_mode=auto -o asyncio_default_fixture_loop_scope=function "$@"
