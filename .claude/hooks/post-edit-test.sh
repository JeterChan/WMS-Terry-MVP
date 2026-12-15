#!/bin/bash

INPUT=$(cat)
FILE_PATH=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

if [ -z "$FILE_PATH" ] || [ ! -f "$FILE_PATH" ]; then
  exit 0
fi

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"
EXT="${FILE_PATH##*.}"
BASENAME=$(basename "$FILE_PATH")
STEM="${BASENAME%.*}"

case "$EXT" in
  js|jsx|ts|tsx|mjs|cjs)
    if [ -x "$PROJECT_DIR/node_modules/.bin/vitest" ]; then
      TEST_OUT=$("$PROJECT_DIR/node_modules/.bin/vitest" related --run "$FILE_PATH" 2>&1)
      if [ $? -ne 0 ]; then
        echo "Related Vitest tests failed for $FILE_PATH:" >&2
        echo "$TEST_OUT" >&2
        exit 2
      fi
    elif [ -x "$PROJECT_DIR/node_modules/.bin/jest" ]; then
      TEST_OUT=$("$PROJECT_DIR/node_modules/.bin/jest" --findRelatedTests "$FILE_PATH" --passWithNoTests 2>&1)
      if [ $? -ne 0 ]; then
        echo "Related Jest tests failed for $FILE_PATH:" >&2
        echo "$TEST_OUT" >&2
        exit 2
      fi
    fi
    ;;
  py)
    PYTEST_CMD=""
    if [ -f "$PROJECT_DIR/pyproject.toml" ] && command -v uv >/dev/null 2>&1; then
      PYTEST_CMD="uv run pytest"
    elif command -v pytest >/dev/null 2>&1; then
      PYTEST_CMD="pytest"
    fi

    if [ -n "$PYTEST_CMD" ]; then
      if [[ "$BASENAME" == test_*.py || "$BASENAME" == *_test.py ]]; then
        TEST_OUT=$($PYTEST_CMD -q "$FILE_PATH" 2>&1)
        if [ $? -ne 0 ]; then
          echo "Pytest failed for $FILE_PATH:" >&2
          echo "$TEST_OUT" >&2
          exit 2
        fi
      else
        MATCHED_TESTS=$(find "$PROJECT_DIR" \
          -path '*/.git' -prune -o \
          -path '*/.venv' -prune -o \
          -path '*/node_modules' -prune -o \
          -type f \( -name "test_${STEM}.py" -o -name "test_*_${STEM}.py" -o -name "${STEM}_test.py" \) -print 2>/dev/null)
        if [ -n "$MATCHED_TESTS" ]; then
          TEST_OUT=$(echo "$MATCHED_TESTS" | xargs $PYTEST_CMD -q 2>&1)
          if [ $? -ne 0 ]; then
            echo "Related Pytest failed for $FILE_PATH:" >&2
            echo "$TEST_OUT" >&2
            exit 2
          fi
        fi
      fi
    fi
    ;;
esac

exit 0
