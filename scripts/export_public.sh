#!/usr/bin/env bash
# Make a fresh-history public copy of this repo for open-sourcing. Local only: it never pushes anywhere.
#   scripts/export_public.sh /path/to/new-dir
# Copies tracked + untracked-not-ignored files (git ls-files, working-tree versions) except archive/, private
# operational files and anything that looks like a secret, scans the copy, and only then runs git init + one commit.
# Scans (any hit fails the export and leaves the partial copy for inspection):
#   1. gitleaks (brew install gitleaks) over the copy, with .gitleaks.toml. Required: set EXPORT_SKIP_GITLEAKS=1 to
#      run without it (not recommended).
#   2. grep for known secret / personal / infrastructure patterns below. "Bearer <16+ token chars>" counts as a leaked
#      token (short test fixtures like "Bearer t0k" do not).
#   3. files over 5 MB and database / archive / key files that slipped past the name filter.
# Extra patterns: EXPORT_EXTRA_PATTERNS='foo|bar' scripts/export_public.sh DIR
set -euo pipefail
DEST=${1:?usage: $0 /path/to/new-dir}
SRC=$(cd "$(dirname "$0")/.." && pwd)
[ -e "$DEST" ] && [ -n "$(ls -A "$DEST" 2>/dev/null)" ] && { echo "refusing: $DEST exists and is not empty"; exit 1; }
mkdir -p "$DEST"
DEST=$(cd "$DEST" && pwd)
case "$DEST/" in "$SRC/"*) echo "refusing: destination is inside the source repo"; exit 1;; esac
if ! command -v gitleaks >/dev/null && [ -z "${EXPORT_SKIP_GITLEAKS:-}" ]; then
  echo "refusing: gitleaks not installed (brew install gitleaks), or set EXPORT_SKIP_GITLEAKS=1"; exit 1
fi

# 1. file list: tracked files that still exist, minus archive/, private ops data and secret-looking names
cd "$SRC"
git ls-files -z --cached --others --exclude-standard | while IFS= read -r -d '' f; do
  [ -f "$f" ] || continue                                  # deleted in the working tree
  case "$f" in
    .env.example) ;;                                       # the template is wanted
    archive/*|data/*|.cache/*|cameras/*|radar/*|reports/*|.claude/*|.wrangler/*|*/.wrangler/*|node_modules/*|*/node_modules/*) continue;;
    .env|.env.*|*/.env|*/.env.*|.dev.vars|*/.dev.vars|.mcp.json|.ntfy_topic) continue;;
    *.pem|*.key|*.p12|*.pfx|*id_rsa*|*id_ed25519*|*secret*|*credentials*) continue;;
    *.db|*.db-wal|*.db-shm|*.sqlite|*.sqlite3|*.zst|*.tgz|*.tar|*.tar.part*|*.log|*.jsonl) continue;;
    # generated from the production droplet's failure logs / ops notes: private operational data
    ops/request_backlog.json|docs/REQUEST_BACKLOG.md) continue;;
    # owner: keep the 511 access notes and draft emails to agencies private
    docs/511_ACCESS.md) continue;;
    # the mockup bundle/source imports components from a separate private repo (tesla-assistant) and can't be
    # built without it; build/entry.js|css would publish that code. The rendered PNGs stay.
    marketing/thread/build/*|marketing/thread/src/*|marketing/thread/build.sh) continue;;
    # oversized launch-image renders and the photo compositing workspace (generated, 5+ MB each)
    marketing/thread/2x/*|marketing/thread/photo/*) continue;;
  esac
  printf '%s\0' "$f"
done > "$DEST/.export-list"

# 2. copy
rsync -a --from0 --files-from="$DEST/.export-list" "$SRC"/ "$DEST"/
COUNT=$(tr -cd '\0' < "$DEST/.export-list" | wc -c | tr -d ' ')
rm "$DEST/.export-list"
cd "$DEST"
FAIL=0

# 3a. gitleaks
if command -v gitleaks >/dev/null && [ -z "${EXPORT_SKIP_GITLEAKS:-}" ]; then
  CFG=()
  [ -f "$SRC/.gitleaks.toml" ] && CFG=(--config "$SRC/.gitleaks.toml")
  if ! gitleaks dir "${CFG[@]}" --no-banner --redact --log-level error . ; then
    echo "SECRET SCAN FAILED (gitleaks): see the findings above (values redacted)"; FAIL=1
  fi
fi

# 3b. pattern scan: secrets, personal data, infrastructure that must not be published
PATTERNS='phc_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{10,}|xai-[A-Za-z0-9]{20,}|Bearer [A-Za-z0-9][A-Za-z0-9._~+/=-]{15,}'
PATTERNS="$PATTERNS"'|TunnelSecret|AccountTag|danielsinclair\.cloudflareaccess\.com|159\.223\.207\.196|BEGIN [A-Z ]*PRIVATE KEY'
PATTERNS="$PATTERNS"'|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}'
PATTERNS="$PATTERNS"'|hooks\.slack\.com/services/T[A-Z0-9]+/|dop_v1_[a-f0-9]{20,}|ntfy\.sh/[A-Za-z0-9_-]{6,}'
PATTERNS="$PATTERNS"'|dsinc14|[A-Za-z0-9._%+-]+@(gmail|icloud|me|mac|yahoo|hotmail|outlook|proton|protonmail)\.(com|me)|/Users/[a-z][a-z0-9_-]+/'
[ -n "${EXPORT_EXTRA_PATTERNS:-}" ] && PATTERNS="$PATTERNS|$EXPORT_EXTRA_PATTERNS"
HITS=$(LC_ALL=C grep -rInE --exclude-dir=.git --exclude=package-lock.json -e "$PATTERNS" . | grep -v '^./scripts/export_public.sh:' || true)
if [ -n "$HITS" ]; then
  echo "SECRET SCAN FAILED (patterns): fix these in the source repo, then re-run:"
  echo "$HITS" | cut -c1-160; FAIL=1
fi

# 3c. big files and file types that should never be published
ODD=$(find . -path ./.git -prune -o -type f \( -size +5M -o -name '*.db' -o -name '*.sqlite*' -o -name '*.zst' \
  -o -name '*.pem' -o -name '*.key' -o -name '.env' -o -name '.dev.vars' \) -print)
if [ -n "$ODD" ]; then
  echo "EXPORT CHECK FAILED: large or private-looking files:"; echo "$ODD"; FAIL=1
fi

if [ "$FAIL" != 0 ]; then
  echo "(the partial copy at $DEST is left for inspection; nothing was committed)"
  exit 2
fi

# 4. fresh history, one commit
git init -q -b main
git add -A
git -c user.name="${GIT_AUTHOR_NAME:-Scout}" -c user.email="${GIT_AUTHOR_EMAIL:-scout@users.noreply.github.com}" \
  commit -q -m "Initial public release of Scout"
echo "exported $COUNT files to $DEST (1 commit, no remote). Review, then add a remote and push yourself."
