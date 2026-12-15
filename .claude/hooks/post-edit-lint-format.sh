#!/bin/bash

INPUT=$(cat)
FILE_PATH=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

if [ -z "$FILE_PATH" ] || [ ! -f "$FILE_PATH" ]; then
  exit 0
fi

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"
EXT="${FILE_PATH##*.}"
FAILED=0

case "$EXT" in
  js|jsx|ts|tsx|mjs|cjs|json|css|scss|md|yaml|yml)
    if [ -x "$PROJECT_DIR/node_modules/.bin/prettier" ]; then
      "$PROJECT_DIR/node_modules/.bin/prettier" --write "$FILE_PATH" >/dev/null 2>&1
    fi
    ;;
esac

case "$EXT" in
  js|jsx|ts|tsx|mjs|cjs)
    if [ -x "$PROJECT_DIR/node_modules/.bin/eslint" ]; then
      ESLINT_OUT=$("$PROJECT_DIR/node_modules/.bin/eslint" "$FILE_PATH" 2>&1)
      if [ $? -ne 0 ]; then
        echo "ESLint errors in $FILE_PATH:" >&2
        echo "$ESLINT_OUT" >&2
        FAILED=1
      fi
    fi
    ;;
esac

case "$EXT" in
  ts|tsx)
    if [ -f "$PROJECT_DIR/tsconfig.json" ] && [ -x "$PROJECT_DIR/node_modules/.bin/tsc" ]; then
      TSC_OUT=$("$PROJECT_DIR/node_modules/.bin/tsc" --noEmit -p "$PROJECT_DIR/tsconfig.json" 2>&1)
      if [ $? -ne 0 ]; then
        echo "TypeScript typecheck errors:" >&2
        echo "$TSC_OUT" >&2
        FAILED=1
      fi
    fi
    ;;
esac

case "$EXT" in
  py)
    if command -v ruff >/dev/null 2>&1; then
      ruff format "$FILE_PATH" >/dev/null 2>&1
      RUFF_OUT=$(ruff check "$FILE_PATH" 2>&1)
      if [ $? -ne 0 ]; then
        echo "Ruff lint errors in $FILE_PATH:" >&2
        echo "$RUFF_OUT" >&2
        FAILED=1
      fi
    elif [ -f "$PROJECT_DIR/pyproject.toml" ] && command -v uv >/dev/null 2>&1 && uv run ruff --version >/dev/null 2>&1; then
      uv run ruff format "$FILE_PATH" >/dev/null 2>&1
      RUFF_OUT=$(uv run ruff check "$FILE_PATH" 2>&1)
      if [ $? -ne 0 ]; then
        echo "Ruff lint errors in $FILE_PATH:" >&2
        echo "$RUFF_OUT" >&2
        FAILED=1
      fi
    elif command -v black >/dev/null 2>&1; then
      black -q "$FILE_PATH" >/dev/null 2>&1
    fi
    ;;
esac

if [ "$FAILED" -ne 0 ]; then
  exit 2
fi

exit 0
