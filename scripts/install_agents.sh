#!/usr/bin/env bash
# Install pinned open-source agent CLIs under the ignored .runtime/ directory.
# No credentials are required; only the loopback fake model is used.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="${RULEREACH_RUNTIME:-$ROOT/.runtime}"
NODE_VERSION="26.15.1"
CODEX_VERSION="0.153.4"
OPENCODE_VERSION="2.0.16"
GEMINI_VERSION="0.74.1"
GOOSE_VERSION="1.64.0"

mkdir -p "$RUNTIME/tools" "$RUNTIME/pkg" "$RUNTIME/gems"

need_cmd() { command -v "$1" >/dev/null 2>&1 || { echo "missing required command: $1" >&2; exit 1; }; }
need_cmd curl
need_cmd tar
need_cmd sha256sum

# ---- Node.js (needed by Gemini CLI) ----
if [ ! -x "$RUNTIME/tools/node/bin/node" ]; then
  echo "installing Node v${NODE_VERSION}..."
  tmp="$(mktemp -d)"
  curl -fsSL --retry 3 "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" -o "$tmp/node.tar.xz"
  tar -xJf "$tmp/node.tar.xz" -C "$tmp"
  rm -rf "$RUNTIME/tools/node"
  mv "$tmp/node-v${NODE_VERSION}-linux-x64" "$RUNTIME/tools/node"
  rm -rf "$tmp"
fi
export PATH="$RUNTIME/tools/node/bin:$PATH"

# ---- Codex CLI 0.153.4 (platform tarball) ----
CODEX_BIN="$RUNTIME/pkg/codex-linux/package/vendor/x86_64-unknown-linux-musl/bin/codex"
if [ ! -x "$CODEX_BIN" ]; then
  echo "installing Codex CLI ${CODEX_VERSION}..."
  tmp="$(mktemp -d)"
  url="https://registry.npmjs.org/@openai/codex/-/codex-${CODEX_VERSION}-linux-x64.tgz"
  curl -fsSL --retry 3 "$url" -o "$tmp/codex-linux.tgz"
  echo "54818cb9fce3360cc6e44cfc5a96952cd5c1243efb43cbe488e11dda84663e08  $tmp/codex-linux.tgz" | sha256sum -c -
  rm -rf "$RUNTIME/pkg/codex-linux"
  mkdir -p "$RUNTIME/pkg/codex-linux"
  tar -xzf "$tmp/codex-linux.tgz" -C "$RUNTIME/pkg/codex-linux"
  rm -rf "$tmp"
fi

# ---- OpenCode 2.0.16 (platform tarball) ----
OPENCODE_BIN="$RUNTIME/pkg/opencode-linux/package/bin/opencode"
if [ ! -x "$OPENCODE_BIN" ]; then
  echo "installing OpenCode ${OPENCODE_VERSION}..."
  tmp="$(mktemp -d)"
  url="https://registry.npmjs.org/@opencode/cli-linux-x64/-/cli-linux-x64-${OPENCODE_VERSION}.tgz"
  curl -fsSL --retry 3 "$url" -o "$tmp/opencode-linux.tgz"
  echo "08221eb6a781354e9be3b3918ab5b7d91aff2f20739e7e2e0af81bcdc0822c8a  $tmp/opencode-linux.tgz" | sha256sum -c -
  rm -rf "$RUNTIME/pkg/opencode-linux"
  mkdir -p "$RUNTIME/pkg/opencode-linux"
  tar -xzf "$tmp/opencode-linux.tgz" -C "$RUNTIME/pkg/opencode-linux"
  rm -rf "$tmp"
fi

# ---- Gemini CLI 0.74.1 (npm package) ----
GEMINI_BIN="$RUNTIME/gems/node_modules/.bin/gemini"
if [ ! -x "$GEMINI_BIN" ]; then
  echo "installing Gemini CLI ${GEMINI_VERSION}..."
  case "$(uname -m)" in
    x86_64) : ;;
    *) echo "unsupported arch for pinned Gemini install: $(uname -m)" >&2; exit 1 ;;
  esac
  npm install --prefix "$RUNTIME/gems" --no-audit --no-fund "@google/gemini-cli@${GEMINI_VERSION}"
fi

# ---- Goose 1.64.0 (release tarball) ----
GOOSE_BIN="$RUNTIME/tools/goose/goose"
if [ ! -x "$GOOSE_BIN" ]; then
  echo "installing Goose ${GOOSE_VERSION}..."
  tmp="$(mktemp -d)"
  url="https://github.com/aaif-goose/goose/releases/download/v${GOOSE_VERSION}/goose-x86_64-unknown-linux-gnu.tar.gz"
  curl -fsSL --retry 3 "$url" -o "$tmp/goose.tar.gz"
  rm -rf "$RUNTIME/tools/goose"
  mkdir -p "$RUNTIME/tools/goose"
  tar -xzf "$tmp/goose.tar.gz" -C "$RUNTIME/tools/goose"
  chmod +x "$RUNTIME/tools/goose/goose"
  rm -rf "$tmp"
fi

echo "pinned agent versions:"
"$RUNTIME/tools/node/bin/node" --version
echo "codex $("$CODEX_BIN" --version | sed 's/^codex-cli //')"
"$OPENCODE_BIN" --version
"$GEMINI_BIN" --version
"$GOOSE_BIN" --version
