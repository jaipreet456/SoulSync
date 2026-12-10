#!/usr/bin/env bash
# Install local git hooks: secret/personal-data check before every commit and every push.
set -euo pipefail
HOOKS="$(git rev-parse --git-path hooks)"
mkdir -p "$HOOKS"
cat > "$HOOKS/pre-commit" <<'HOOK'
#!/usr/bin/env bash
exec "$(git rev-parse --show-toplevel)/scripts/check-secrets.sh" --staged
HOOK
cat > "$HOOKS/pre-push" <<'HOOK'
#!/usr/bin/env bash
exec "$(git rev-parse --show-toplevel)/scripts/check-secrets.sh" --history
HOOK
chmod +x "$HOOKS/pre-commit" "$HOOKS/pre-push"
echo "Installed pre-commit and pre-push hooks in $HOOKS"
