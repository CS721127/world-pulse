#!/usr/bin/env bash
# One daily run in a Claude Code cloud session (or any Linux/macOS server with git push access):
# install, take the shared databases from the data branch, run the pipeline, put them back.
#   needs: python3 >= 3.11, git push access to origin, the `claude` CLI signed in to the user's subscription,
#   and SEC_CONTACT_EMAIL in the environment. Inside a Claude Code cloud session the CLI is tried as the session
#   provides it first; if that fails, WP_CLAUDE_OAUTH_TOKEN (from `claude setup-token`; the cloud does not pass a
#   variable named CLAUDE_CODE_OAUTH_TOKEN through) is used. Never echo either value.
# Exit code: the pipeline's (0 ok, 3 stopped before writing: usage limit or not signed in), or 1.
set -uo pipefail
cd "$(dirname "$0")/.."

say() { printf '\n== %s\n' "$*"; }

say "setup"
[ -n "${SEC_CONTACT_EMAIL:-}" ] || echo "warning: SEC_CONTACT_EMAIL is not set; sec.gov sources will fail"
command -v claude >/dev/null || { echo "the claude CLI is not on PATH"; exit 1; }
python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version' || exit 1
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -e . || exit 1
claude --version

# one tiny call through the pipeline's own code path, before anything is fetched
probe() {
  python - <<'PY'
import sys
from worldpulse import llm
r = llm.claude_code(llm.model_for("bulk"), "Reply with the single word OK.")
print("probe:", r.model, "->", (r.error or r.text or "")[:200])
sys.exit(1 if r.error or not r.text else 0)
PY
}
say "model check"
if ! probe; then
  [ -n "${WP_CLAUDE_OAUTH_TOKEN:-}" ] || { echo "the claude CLI cannot answer and WP_CLAUDE_OAUTH_TOKEN is not set"; exit 1; }
  echo "retrying with WP_CLAUDE_OAUTH_TOKEN"
  export CLAUDE_CODE_OAUTH_TOKEN="$WP_CLAUDE_OAUTH_TOKEN"
  if ! probe; then
    echo "retrying with WP_CLAUDE_OAUTH_TOKEN and without the session's ANTHROPIC_BASE_URL"
    unset ANTHROPIC_BASE_URL
    probe || { echo "the claude CLI cannot answer; stopping before anything is fetched"; exit 1; }
  fi
fi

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
