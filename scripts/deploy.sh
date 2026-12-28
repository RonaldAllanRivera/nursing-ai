#!/usr/bin/env bash
# Deploys the whole stack for one environment: builds the web app (first, without any AWS_*
# variable), builds the image once and pushes it to ECR, points the ops function at it, migrates,
# applies infra/live with that image, seeds the demo (demo only), smoke-tests, uploads the web app
# and checks the alarms and the audit log.
#
#   scripts/deploy.sh demo|prod
#
# Needs:
#   DEPLOY_APPROVED=yes  nothing runs without it (no build, no push, no apply).
#   STATE_BUCKET         the Terraform state bucket (the `state_bucket_name` output of bootstrap).
#   AWS sign-in          a signed-in profile (AWS_PROFILE, from `aws login`) or, in CI, the role the
#                        OIDC step assumed. When AWS_PROFILE is set it is also given to Terraform.
#   TF_VAR_*             every Terraform variable but `image_uri` (for example TF_VAR_alert_email and
#                        TF_VAR_domain_name), or the git-ignored infra/live/terraform.tfvars. The
#                        script sets TF_VAR_environment itself; a tfvars file that sets `environment`
#                        to another name is refused, and so is one that sets
#                        database_password_version (CI cannot see it). DEPLOY_TFVARS points that
#                        check at another file; it exists for the tests' sandbox.
#   docker, terraform, pnpm, python3, git and the AWS CLI on PATH.
# Optional:
#   DEPLOY_APPLY_FIRST=yes  apply before migrating even though the ops function exists. For
#                        recovering a first deploy whose apply failed part-way; it still needs
#                        DEPLOY_APPROVED=yes and every environment and state check still runs.
#
# It never reads a secret: no SSM parameter, no Secrets Manager, no --with-decryption.
# CI logs of this public repository are public: the script prints the image tag but not the registry
# host (it carries the account id), and the workflow must not echo environment variables or plans
# beyond what the script prints.
#
# Called the same way from both places:
#   `make deploy` (the owner's PC) asks for the environment's name, then runs
#     DEPLOY_APPROVED=yes scripts/deploy.sh <name>
#   `.github/workflows/deploy.yml` runs the same line after the `production` environment's reviewer
#     approves, as the OIDC deploy role.
#
# The first deploy (no ops function yet) applies before it migrates, since the apply makes the ops
# function. The first apply is slow: the functions wait for the CloudFront distribution.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF=(terraform -chdir=infra/live)
WORK=""
ENVIRONMENT=""
OPS_FUNCTION=""
FIRST_DEPLOY=""
IMAGE_URI=""
IMAGE_TAG=""
REGISTRY=""

say() { printf 'deploy: %s\n' "$*"; }
die() { printf 'deploy: %s\n' "$*" >&2; exit 1; }
cleanup() { [[ -n "$WORK" ]] && rm -rf "$WORK"; return 0; }

# CI logs are public and the raw text of a failing call can carry the caller's ARN and the account
# id. Every AWS CLI call goes through aws_call, which prints only the AWS error code; docker and
# terraform output goes through mask_account_ids, which hides any 12-digit number.
aws_error_code() {
  local code
  code="$(sed -n 's/.*An error occurred (\([A-Za-z0-9]*\)).*/\1/p' "$1" | head -n 1)"
  printf '%s' "${code:-unknown AWS error}"
}

# Runs `aws "$@"`. Standard output passes through; on failure it stops with the error code only.
aws_call() {
  local error_file="$WORK/aws.err" status=0
  aws "$@" 2>"$error_file" || status=$?
  if [[ "$status" -ne 0 ]]; then
    die "aws $1 $2 failed ($(aws_error_code "$error_file")); nothing more was run"
  fi
}

mask_account_ids() { sed -E 's/[0-9]{12}/<account-id>/g'; }

# Runs a command whose output may name the account; shows its output with 12-digit numbers hidden.
masked() {
  local label="$1" output status=0
  shift
  output="$("$@" 2>&1)" || status=$?
  if [[ "$status" -ne 0 ]]; then
    printf '%s\n' "$output" | mask_account_ids >&2
    die "$label failed"
  fi
}

check_arguments() {
  if [[ $# -ne 1 || ( "$1" != "demo" && "$1" != "prod" ) ]]; then
    printf 'usage: scripts/deploy.sh demo|prod\n' >&2
    exit 2
  fi
  ENVIRONMENT="$1"
  OPS_FUNCTION="nursing-ai-${ENVIRONMENT}-ops"
}

check_approval() {
  [[ "${DEPLOY_APPROVED:-}" == "yes" ]] \
    || die "set DEPLOY_APPROVED=yes to deploy; nothing was run"
  [[ -n "${STATE_BUCKET:-}" ]] || die "set STATE_BUCKET to the Terraform state bucket; nothing was run"
}

terraform_init() {
  say "terraform init"
  export TF_VAR_environment="$ENVIRONMENT"
  local backend=(-backend-config="bucket=${STATE_BUCKET}")
  if [[ -n "${AWS_PROFILE:-}" ]]; then
    backend+=(-backend-config="profile=${AWS_PROFILE}")
    export TF_VAR_aws_profile="$AWS_PROFILE"
  fi
  masked "terraform init" "${TF[@]}" init -input=false "${backend[@]}"
}

# A simple grep, not an HCL parse: the tfvars file beats TF_VAR_environment, so a different name in
# it would apply to another environment than the one typed on the command line.
check_tfvars_environment() {
  local file="${DEPLOY_TFVARS:-infra/live/terraform.tfvars}" named=""
  [[ -f "$file" ]] || return 0
  named="$(sed -n 's/^[[:space:]]*environment[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$file" | tail -n 1)"
  if [[ -n "$named" && "$named" != "$ENVIRONMENT" ]]; then
    die "the tfvars file sets environment to \"${named}\", not \"${ENVIRONMENT}\"; nothing was built"
  fi
  # CI cannot see this git-ignored file, so its next deploy would lower the value and rotate the
  # database password. The value belongs in the variable's default (a reviewed pull request).
  if grep -Eq '^[[:space:]]*database_password_version[[:space:]]*=' "$file"; then
    die "the tfvars file sets database_password_version; raise its default in infra/live/variables.tf instead; nothing was built"
  fi
}

# Decides whether this is the first deploy from two signals that must agree: the state has no ops
# function output AND Lambda says the function does not exist. A state that names the ops function
# of another environment is refused before the image is built or anything is applied.
check_first_deploy() {
  say "check the state and the ops function"
  local named="" error_file="$WORK/get-function.err" listed="" in_state=""
  named="$("${TF[@]}" output -raw ops_function_name 2>/dev/null || true)"
  if [[ -n "$named" ]]; then
    [[ "$named" == "$OPS_FUNCTION" ]] \
      || die "the state belongs to ${named}, not ${OPS_FUNCTION}; nothing was pushed or applied"
    FIRST_DEPLOY=""
    return 0
  fi
  # No output: either a state with nothing applied yet, or one that cannot be read. Listing it
  # tells them apart, and an unreadable state must not pass for an empty one.
  listed="$("${TF[@]}" state list 2>"$WORK/state-list.err")" \
    || die "could not read the Terraform state; nothing was pushed or applied"
  [[ -z "$listed" ]] || in_state="yes"
  if aws lambda get-function --function-name "$OPS_FUNCTION" >/dev/null 2>"$error_file"; then
    [[ -n "$in_state" ]] \
      || die "${OPS_FUNCTION} exists but the Terraform state lists nothing (the wrong state bucket?); nothing was pushed or applied"
    FIRST_DEPLOY=""
  elif grep -q 'ResourceNotFoundException' "$error_file"; then
    FIRST_DEPLOY="yes"
    say "first deploy: the apply runs before the migration"
  else
    die "could not tell whether the ops function exists ($(aws_error_code "$error_file")); nothing was pushed or applied"
  fi
}

image_tag() {
  printf '%s-%s' "$(git -C "$ROOT" rev-parse --short=12 HEAD)" "$(date -u +%Y%m%d%H%M%S)"
}

build_and_push_image() {
  say "build and push the image"
  REGISTRY="$(aws_call ecr describe-repositories --repository-names nursing-ai \
    --query 'repositories[0].repositoryUri' --output text)"
  [[ -n "$REGISTRY" && "$REGISTRY" != "None" ]] || die "the nursing-ai registry was not found"
  IMAGE_TAG="$(image_tag)"
  IMAGE_URI="${REGISTRY}:${IMAGE_TAG}"
  say "image tag ${IMAGE_TAG}"
  local password
  password="$(aws_call ecr get-login-password)"
  masked "docker login" docker login --username AWS --password-stdin "${REGISTRY%%/*}" <<<"$password"
  # No --build-arg: the image does not bake the embedding model (ADR 0014).
  masked "docker build" docker build --quiet --platform linux/amd64 --provenance=false \
    -f api/Dockerfile -t "$IMAGE_URI" .
  masked "docker push" docker push --quiet "$IMAGE_URI"
}

point_ops_function() {
  say "point the ops function at the new image"
  aws_call lambda update-function-code --function-name "$OPS_FUNCTION" --image-uri "$IMAGE_URI" >/dev/null
  aws_call lambda wait function-updated --function-name "$OPS_FUNCTION"
}

# Invokes one ops task and stops the deploy unless its answer says ok.
run_ops_task() {
  local task="$1" answer="$WORK/$1.json"
  say "$task"
  aws_call lambda invoke --cli-read-timeout 900 --function-name "$OPS_FUNCTION" \
    --cli-binary-format raw-in-base64-out --payload "{\"task\":\"${task}\"}" "$answer" >/dev/null
  python3 - "$answer" "$task" <<'PY' || exit 1
import json, sys

path, task = sys.argv[1:]
try:
    with open(path) as handle:
        answer = json.load(handle)
except (OSError, ValueError):
    answer = None
if not isinstance(answer, dict) or answer.get("ok") is not True:
    failed = answer.get("failed") if isinstance(answer, dict) else None
    names = ", ".join(str(n) for n in failed) if isinstance(failed, list) else "no answer"
    print(f"deploy: {task} failed ({names})", file=sys.stderr)
    broken = answer.get("audit_broken_at") if isinstance(answer, dict) else None
    if isinstance(broken, int):
        print(f"deploy: the audit log is broken at row {broken}", file=sys.stderr)
    sys.exit(1)
if task == "verify-audit-chain":
    # Ids and hashes only. This copy, outside the database, is what shows rows cut from the end.
    rows, last = answer.get("audit_rows"), answer.get("audit_last")
    count = "?" if rows is None else rows
    print(f"deploy: audit log ok, {count} rows, last {last or '?'}")
if task == "smoke":
    # What the smoke read from the database; a value it did not report prints as ?.
    found = answer.get("extensions")
    found = found if isinstance(found, dict) else {}
    rows = answer.get("glossary_rows")
    vector, trgm = (str(found.get(name) or "?") for name in ("vector", "pg_trgm"))
    count = rows if isinstance(rows, int) and not isinstance(rows, bool) else "?"
    print(f"deploy: smoke read vector {vector}, pg_trgm {trgm}, glossary rows {count}")
PY
}

terraform_apply() {
  say "terraform apply"
  # The plan prints resource attributes, some of which are ARNs with the account id: hide those.
  # (A custom domain does show in it; that is the public address of the site.)
  # The environment is also given here, so no tfvars file or variable can aim the apply elsewhere.
  "${TF[@]}" apply -input=false -auto-approve -lock-timeout=300s \
    -var "image_uri=${IMAGE_URI}" -var "environment=${ENVIRONMENT}" 2>&1 | mask_account_ids
}

tf_output() { "${TF[@]}" output -raw "$1"; }

check_ops_name() {
  [[ "$(tf_output ops_function_name)" == "$OPS_FUNCTION" ]] \
    || die "the ops_function_name output is not ${OPS_FUNCTION}"
}

# First, so a broken build stops the deploy before anything changes. Build-time code from an npm
# dependency never sees the sign-in: every AWS_* variable is unset for it.
build_web() {
  say "build the web app"
  local unset_args=() name
  # Every AWS sign-in variable, and GitHub's OIDC request variables: with those, build-time code
  # could ask for a token the deploy role trusts.
  while IFS= read -r name; do unset_args+=(-u "$name"); done \
    < <(compgen -e | grep -E '^(AWS_|ACTIONS_ID_TOKEN_REQUEST_)' || true)
  env ${unset_args[@]+"${unset_args[@]}"} pnpm -C web build
}

upload_web() {
  local bucket distribution
  bucket="$(tf_output web_bucket_name)"
  distribution="$(tf_output distribution_id)"
  say "upload the web app"
  # Vite names every file under assets/ by its content, so a year (immutable) is safe there.
  # No --delete: a tab still on the old build may open a lazily loaded route whose chunk the old
  # build names. The old files are a few KB each.
  aws_call s3 sync web/dist/assets "s3://${bucket}/assets" \
    --cache-control "public, max-age=31536000, immutable"
  # The rest keeps its name from build to build (the fonts, their licence), so browsers and
  # CloudFront check it again; the deploy invalidates only /index.html. MSW's worker serves the
  # in-browser mock API only, so it is never uploaded. A file a filter excludes is never deleted.
  aws_call s3 sync web/dist "s3://${bucket}" --delete --exclude index.html --exclude "assets/*" \
    --exclude mockServiceWorker.js --cache-control "no-cache"
  # Last, so a new index.html never names an asset that isn't in the bucket yet.
  aws_call s3 cp web/dist/index.html "s3://${bucket}/index.html" --cache-control "no-cache"
  aws_call cloudfront create-invalidation --distribution-id "$distribution" --paths /index.html >/dev/null
}

check_alarms() {
  say "check the alarms"
  "${TF[@]}" output -json alarm_names >"$WORK/alarm_names.json"
  local names
  names="$(python3 -c 'import json,sys; print(*json.load(open(sys.argv[1])).values())' "$WORK/alarm_names.json")"
  # shellcheck disable=SC2086  # the names are three words without spaces
  aws_call cloudwatch describe-alarms --alarm-names $names --output json >"$WORK/alarms.json"
  python3 - "$WORK/alarms.json" "$(tf_output http_api_id)" "$(tf_output dlq_name)" "$names" <<'PY' \
    || exit 1
import json, sys

path, api_id, dlq, names = sys.argv[1:]
with open(path) as handle:
    alarms = {a["AlarmName"]: a for a in json.load(handle).get("MetricAlarms", [])}
problems = []
for name in names.split():
    alarm = alarms.get(name)
    if alarm is None:
        problems.append(f"{name} was not found")
        continue
    state = alarm.get("StateValue")
    dims = {d["Name"]: d["Value"] for d in alarm.get("Dimensions", [])}
    if state == "ALARM":
        problems.append(f"{name} is in ALARM")
    elif state == "INSUFFICIENT_DATA":
        print(f"deploy: warning: {name} has no data yet")
    if name.endswith("-api-5xx") and dims.get("ApiId") != api_id:
        problems.append(f"{name} is not watching this API")
    if name.endswith("-dead-jobs") and dims.get("QueueName") != dlq:
        problems.append(f"{name} is not watching the dead-letter queue")
for problem in problems:
    print(f"deploy: {problem}", file=sys.stderr)
sys.exit(1 if problems else 0)
PY
}

main() {
  check_arguments "$@"
  check_approval
  cd "$ROOT"
  WORK="$(mktemp -d)"
  trap cleanup EXIT
  check_tfvars_environment
  build_web
  terraform_init
  check_first_deploy
  if [[ "${DEPLOY_APPLY_FIRST:-}" == "yes" ]]; then
    # Recovery for a first deploy whose apply failed after it made the ops function: the normal
    # order would migrate before the database exists. Every check above has already run.
    FIRST_DEPLOY="yes"
    say "DEPLOY_APPLY_FIRST=yes: the apply runs before the migration"
  fi
  build_and_push_image
  if [[ -n "$FIRST_DEPLOY" ]]; then
    terraform_apply
    run_ops_task migrate
  else
    point_ops_function
    run_ops_task migrate
    terraform_apply
  fi
  check_ops_name
  if [[ "$ENVIRONMENT" == "demo" ]]; then
    run_ops_task seed-demo
  fi
  run_ops_task smoke
  upload_web
  check_alarms
  # Last: a changed row never mends, so stopping any earlier would block every later deploy, one
  # that fixes the cause too. Everything is live by now; the deploy still ends red.
  run_ops_task verify-audit-chain
  say "done: ${IMAGE_TAG}"
}

main "$@"
