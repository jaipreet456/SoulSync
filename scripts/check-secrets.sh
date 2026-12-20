#!/usr/bin/env bash
# Refuse to commit/push secrets, personal identifiers, personal data files or audio.
#
#     scripts/check-secrets.sh --staged     # files staged for commit (used by the pre-commit hook)
#     scripts/check-secrets.sh --all        # every tracked file
#     scripts/check-secrets.sh --history    # every version of every file in the whole history
#
# Personal identifiers (server/laptop addresses, account names, host names, e-mail, …) are read
# from local/sensitive-patterns.txt — one fixed string per line, case-insensitive. That file is
# git-ignored, so the identifiers themselves are never committed.
set -uo pipefail
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT" || exit 2
mode="${1:---staged}"
SELF="scripts/check-secrets.sh"
PERSONAL="$ROOT/local/sensitive-patterns.txt"

# Generic secret patterns (extended regex)
GENERIC='-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bAKIA[0-9A-Z]{16}\b|\bxox[abpr]-[A-Za-z0-9-]{10,}|Bearer [A-Za-z0-9_-]{32,}|\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}\b|\bfd7a:115c:a1e0:|ssh-(ed25519|rsa) AAAA[A-Za-z0-9+/]{40,}|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}'
# Files that must never be committed
BAD_FILES='\.(db|db-wal|db-shm|sqlite3?|pem|key|p8|flac|mp3|m4a|aac|alac|ogg|opus|wav|aiff?|ape|wv|dsf|dff|mp4|mkv|webm|lrc)$|(^|/)(id_rsa|id_ed25519|soulsync_tunnel|soulsync_deploy|AuthKey_)[^/]*$|(^|/)token$|(^|/)local/|(^|/)\.env'

FAILED="$(mktemp)"
trap 'rm -f "$FAILED"' EXIT
report() { echo "  ✗ $1"; echo x >> "$FAILED"; }   # file, because scan_text runs in pipeline subshells

scan_text() {  # $1 = label, stdin = content
    local label="$1" content
    content="$(cat)"
    if grep -qE -- "$GENERIC" <<<"$content"; then
        report "$label: possible secret → $(grep -oE -- "$GENERIC" <<<"$content" | head -1 | cut -c1-40)…"
    fi
    if [ -s "$PERSONAL" ]; then
        while IFS= read -r pattern; do
            [ -z "$pattern" ] || [ "${pattern:0:1}" = "#" ] && continue
            if grep -qiF -- "$pattern" <<<"$content"; then
                report "$label: contains a personal identifier from local/sensitive-patterns.txt"
                break
            fi
        done < "$PERSONAL"
    fi
}

case "$mode" in
    --staged)  files="$(git diff --cached --name-only --diff-filter=ACMR)" ;;
    --all)     files="$(git ls-files)" ;;
    --history) files="" ;;
    *) echo "usage: $0 [--staged|--all|--history]" >&2; exit 2 ;;
esac

[ -s "$PERSONAL" ] || echo "note: local/sensitive-patterns.txt missing — only generic patterns are checked"

if [ "$mode" = "--history" ]; then
    while read -r commit; do
        while IFS= read -r path; do
            [ "$path" = "$SELF" ] && continue
            grep -qE -- "$BAD_FILES" <<<"$path" && report "$commit:$path: file type must not be committed"
            git show "$commit:$path" 2>/dev/null | scan_text "$commit:$path"
        done < <(git ls-tree -r --name-only "$commit")
        git log -1 --format='%B' "$commit" | scan_text "$commit (commit message)"
    done < <(git rev-list --all)
else
    while IFS= read -r path; do
        [ -z "$path" ] || [ "$path" = "$SELF" ] && continue
        grep -qE -- "$BAD_FILES" <<<"$path" && report "$path: file type must not be committed"
        if [ "$mode" = "--staged" ]; then git show ":$path" 2>/dev/null; else cat -- "$path" 2>/dev/null; fi | scan_text "$path"
    done <<<"$files"
fi

if [ -s "$FAILED" ]; then
    echo "Secret/personal-data check FAILED. Fix the files above (or move them to local/)." >&2
    exit 1
fi
echo "Secret/personal-data check passed ($mode)."
