#!/usr/bin/env bash
# Execute from the extracted project root, after authorizing your own GitHub CLI.
# Creates a private repository, pushes code, prompts securely for Secrets, stays disabled.
set -euo pipefail
repo_ref="${1:?Usage: bash scripts/bootstrap_github.sh OWNER/REPOSITORY}"
if [[ ! "$repo_ref" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo 'Invalid OWNER/REPOSITORY' >&2
  exit 1
fi
command -v gh >/dev/null
command -v git >/dev/null
test -f config/settings.json
gh auth status
if ! test -d .git; then
  git init -b main
fi
# Requires your normal git identity; never invents a user identity.
git var GIT_AUTHOR_IDENT >/dev/null
git add .
git diff --cached --quiet || git commit -m 'Add evidence-grounded X autoposter'
gh repo create "$repo_ref" --private --source . --remote origin --push
gh variable set AUTOPOST_ENABLED --repo "$repo_ref" --body false
gh secret set DATABASE_URL --repo "$repo_ref"
gh secret set OPENAI_API_KEY --repo "$repo_ref"
gh secret set BUFFER_API_KEY --repo "$repo_ref"
echo 'Set BUFFER_ORGANIZATION_ID and BUFFER_CHANNEL_ID as Variables, configure topics/sources, then run demo and preflight. Posting is disabled.'
