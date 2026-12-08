#!/usr/bin/env bash
# Install megapull on macOS or Linux:
#
#   curl -fsSL https://raw.githubusercontent.com/ruizhengu/megapull/main/install.sh | bash
#
# A branch, tag or commit instead of main:  ... | bash -s -- <ref>
# pipx even though uv is installed:         ... | MEGAPULL_INSTALLER=pipx bash
# A local checkout (what CI does):          MEGAPULL_SOURCE=/path/to/megapull bash install.sh
#
# megapull is installed as an isolated tool with uv, or pipx if uv is missing,
# so it never touches your system Python. Update with `megapull update`, remove
# with `megapull remove`.
set -euo pipefail

REPO="https://github.com/ruizhengu/megapull"
REF="${1:-${MEGAPULL_REF:-main}}"
SOURCE="${MEGAPULL_SOURCE:-git+${REPO}@${REF}}"
INSTALLER="${MEGAPULL_INSTALLER:-}"

if [ -t 1 ]; then
  bold=$'\033[1m' cyan=$'\033[36m' green=$'\033[32m' red=$'\033[31m' grey=$'\033[90m' reset=$'\033[0m'
else
  bold="" cyan="" green="" red="" grey="" reset=""
fi
ok() { printf '%s✓%s %s\n' "$green" "$reset" "$*"; }
step() { printf '%s➜%s %s\n' "$cyan" "$reset" "$*"; }
note() { printf '%s  %s%s\n' "$grey" "$*" "$reset"; }
fail() {
  printf '%s✗%s %s\n' "$red" "$reset" "$1" >&2
  shift
  for line in "$@"; do printf '  %s\n' "$line" >&2; done
  exit 1
}

case "$(uname -s)" in
  Darwin) os="macOS $(sw_vers -productVersion 2>/dev/null || true)" ;;
  Linux) os="Linux" ;;
  *) fail "install.sh is for macOS and Linux. On Windows, use install.ps1 in PowerShell." ;;
esac

printf '%s%smegapull%s installer\n' "$bold" "$cyan" "$reset"
note "⚙ ${os% } · $(uname -m)"
if [ -z "${MEGAPULL_SOURCE:-}" ]; then
  if [ "$REF" = main ]; then
    note "Installing the latest main; pass a release tag, such as v0.3.0, to pin one."
  else
    note "Installing ${REF}."
  fi
fi
echo

case "$INSTALLER" in
  "" | uv | pipx) ;;
  *) fail "MEGAPULL_INSTALLER must be uv or pipx, not '${INSTALLER}'." ;;
esac
if [ -n "$INSTALLER" ] && ! command -v "$INSTALLER" >/dev/null 2>&1; then
  fail "MEGAPULL_INSTALLER=${INSTALLER}, but ${INSTALLER} is not on your PATH."
fi

if [ "$INSTALLER" != pipx ] && command -v uv >/dev/null 2>&1; then
  step "Installing with uv from ${SOURCE}"
  uv tool install --force --reinstall "$SOURCE"
  hint="uv tool update-shell"
elif command -v pipx >/dev/null 2>&1; then
  step "Installing with pipx from ${SOURCE}"
  pipx install --force "$SOURCE"
  hint="pipx ensurepath"
else
  fail "megapull installs with uv (or pipx), and neither is on your PATH." \
    "Install uv, then run this again:" \
    "  brew install uv                                   # macOS" \
    "  curl -LsSf https://astral.sh/uv/install.sh | sh   # macOS or Linux"
fi

echo
if command -v megapull >/dev/null 2>&1; then
  ok "Installed $(megapull --version)"
else
  ok "Installed"
  note "The install folder is not on your PATH yet: run \`${hint}\`, then open a new terminal."
fi
note "Run megapull for the menu, or mpull <link> to download straight away."
