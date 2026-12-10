#!/bin/bash
# Desk Deck installer: run from the folder you cloned or downloaded.  ./install.sh
set -euo pipefail
cd "$(dirname "$0")"

say() { printf "\n\033[1m%s\033[0m\n" "$1"; }

if [[ "$(uname)" != "Darwin" ]]; then
  echo "Desk Deck runs on macOS only."; exit 1
fi

if ! xcode-select -p >/dev/null 2>&1; then
  say "Desk Deck Helper needs Apple's Command Line Tools."
  echo "A window will ask to install them. When that finishes, run ./install.sh again."
  xcode-select --install || true
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  say "Desk Deck needs uv (a Python installer from Astral)."
  echo "Install it with:  curl -LsSf https://astral.sh/uv/install.sh | sh"
  echo "or:               brew install uv"
  echo "then open a new Terminal window and run ./install.sh again."
  exit 1
fi

say "1/4  Installing Python and dependencies"
uv sync --python 3.12

say "2/4  Starting Desk Deck and adding the Claude Code hooks"
.venv/bin/python -m desk_deck install

say "3/4  Signing certificate"
echo "macOS ties Desk Deck Helper's Accessibility permission to its signature. A local signing certificate"
echo "(\"Desk Deck Local Signing\", in your login keychain, used only for the helper) keeps that permission"
echo "when the helper is updated. Without it you allow it again after each update."
read -r -p "Make the certificate? [Y/n] " answer || answer=""
if [[ ! "$answer" =~ ^[Nn] ]]; then
  .venv/bin/python -m desk_deck cert
fi

say "4/4  Building Desk Deck Helper"
.venv/bin/python -m desk_deck helper

say "Done."
echo "Desk Deck Helper's Settings window is open (phone icon in the menu bar). Follow its Set up list:"
echo "press New pairing code, scan the QR code with your phone, and on iPhone add the page to the Home Screen."
