#!/usr/bin/env bash
# Install the Lean 4 toolchain (enough for the core-library self-check tasks).
# When plugging in the miniF2F/mathlib corpus, additionally clone a project and run `lake exe cache get`.
set -e
curl https://elan.lean-lang.org/elan-init.sh -sSf | sh -s -- -y
# elan-init writes PATH into ~/.profile, but that file does not always exist; a missing one must not break the install
if [ -f "$HOME/.profile" ]; then
  # shellcheck disable=SC1091
  source "$HOME/.profile"
fi
elan toolchain install stable
lean --version
