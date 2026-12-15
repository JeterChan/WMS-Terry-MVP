#!/bin/bash

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty')

if [ -z "$COMMAND" ]; then
  exit 0
fi

# Case-sensitive dangerous patterns
DANGEROUS_PATTERNS=(
  "git[[:space:]]+push.*([[:space:]]--force([[:space:]]|$)|[[:space:]]-f([[:space:]]|$))"
  "git[[:space:]]+reset[[:space:]]+--hard"
  "git[[:space:]]+clean[[:space:]]+-[a-zA-Z]*f"
  "git[[:space:]]+branch[[:space:]]+-D([[:space:]]|$)"
  "git[[:space:]]+checkout[[:space:]]+\.([[:space:]]|$)"
  "git[[:space:]]+restore[[:space:]]+\.([[:space:]]|$)"
  "(^|[[:space:];|&])rm[[:space:]]+-[a-zA-Z]*r[a-zA-Z]*f"
  "(^|[[:space:];|&])rm[[:space:]]+-[a-zA-Z]*f[a-zA-Z]*r"
  "(^|[[:space:];|&])sudo[[:space:]]+"
  "chmod[[:space:]]+(-R[[:space:]]+)?777([[:space:]]|$)"
  "mkfs\.|dd[[:space:]]+if="
  ">[[:space:]]*/dev/(sd|disk)"
  "(curl|wget)[[:space:]].*\|[[:space:]]*(ba)?sh"
)

# Case-insensitive dangerous patterns (e.g. destructive SQL)
DANGEROUS_PATTERNS_ICASE=(
  "DROP[[:space:]]+(DATABASE|TABLE)([[:space:];]|$)"
  "TRUNCATE[[:space:]]+TABLE([[:space:];]|$)"
)

for pattern in "${DANGEROUS_PATTERNS[@]}"; do
  if echo "$COMMAND" | grep -qE "$pattern"; then
    echo "BLOCKED: '$COMMAND' matches dangerous pattern '$pattern'. The user has prevented you from doing this." >&2
    exit 2
  fi
done

for pattern in "${DANGEROUS_PATTERNS_ICASE[@]}"; do
  if echo "$COMMAND" | grep -qiE "$pattern"; then
    echo "BLOCKED: '$COMMAND' matches dangerous pattern '$pattern'. The user has prevented you from doing this." >&2
    exit 2
  fi
done

exit 0
