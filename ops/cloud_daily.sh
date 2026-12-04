#!/usr/bin/env bash
# One daily run in a Claude Code cloud session (or any Linux/macOS server with git push access):
# install, take the shared databases from the data branch, run the pipeline, put them back.
#   needs: python3 >= 3.11, git push access to origin, the `claude` CLI, and in the environment
#   CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) and SEC_CONTACT_EMAIL. Never echo either.
# Exit code: the pipeline's (0 ok, 3 stopped before writing: usage limit or not signed in), or 1.
set -uo pipefail
cd "$(dirname "$0")/.."

say() { printf '\n== %s\n' "$*"; }

say "setup"
[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || { echo "CLAUDE_CODE_OAUTH_TOKEN is not set in this environment"; exit 1; }
[ -n "${SEC_CONTACT_EMAIL:-}" ] || echo "warning: SEC_CONTACT_EMAIL is not set; sec.gov sources will fail"
command -v claude >/dev/null || { echo "the claude CLI is not on PATH"; exit 1; }
python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version' || exit 1
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -e . || exit 1
claude --version

say "pull the databases"
wp db-pull || exit 1

say "daily"
wp daily
code=$?

say "check"
wp check | tail -3

say "push the databases"
# pushed even after a stopped run: what was ingested is kept, the open run resumes next time
wp db-push --note "daily, exit $code" --by "${WP_SYNC_BY:-cloud}" || exit 1

say "today"
wp cost --days 1 | tail -15
ls -t data/logs/ 2>/dev/null | head -1 | xargs -I{} tail -40 data/logs/{}
exit $code
