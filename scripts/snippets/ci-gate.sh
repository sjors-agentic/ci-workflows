#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# yamllint disable rule:line-length
#
# The gate step shared by .github/workflows/ci-gate.yml (embedded by scripts/embed.py) and
# actions/ci-gate (run from this path). Inputs arrive as environment variables: DRAFT, NEEDS,
# PR_MERGED, PR_OPEN, DRAFT_VERDICT, PLAN, PLANNER, ADAPTER, ADVISORY, STAGE, STAGES, STAGE_GATE, RETRIES and DRY_RUN; the verdict
# goes to $GITHUB_OUTPUT. tests/test_ci_gate.py runs this file on synthetic needs.
# ci-gate.yml's folded checks add PR_TITLE, TITLE_VERDICT and TITLE_OVERRIDE (pr-title), and HEAVY_GATE,
# HEAVY_JOB, HEAVY_OUTCOME, HEAVY_VERDICT, RELEASE_PR and RELEASE_PR_NEEDS (heavy-gate); unset or false,
# they judge nothing. No arrays: Bash before 4.4 treats an empty one as unbound under set -u.

set -euo pipefail
finish() { # verdict
  echo "verdict=$1" >> "$GITHUB_OUTPUT"
  echo "### ci-gate: $1" >> "$GITHUB_STEP_SUMMARY"
  if [ "$1" = fail ] && [ "$DRY_RUN" != true ]; then exit 1; fi
  exit 0
}
DRAFT_VERDICT=${DRAFT_VERDICT-fail}
case "$DRAFT_VERDICT" in
  fail | skip) ;;
  *) echo "::error::draft-verdict must be fail or skip, not '$DRAFT_VERDICT'"; finish fail ;;
esac
# plan.yml leaves every lane of a merged PR off, and its draft flag fails nothing. A PR closed without a merge
# can reopen at the same head, so its draft still fails: draft-verdict skip passes an open draft only.
# ci-gate.yml's DRAFT_SKIP repeats these tests.
if [ "$DRAFT" = true ] && [ "${PR_MERGED:-false}" != true ] && [ "$DRY_RUN" != true ] && [ "$STAGE" != fast ]; then
  if [ "$DRAFT_VERDICT" = skip ] && [ "${PR_OPEN:-false}" = true ]; then
    echo "::notice::draft PR: CI did not run. draft-verdict is skip, so the verdict passes; the merge queue runs CI."
    finish pass
  fi
  echo "::error::draft PR: CI did not run. Mark the PR ready for review."
  finish fail
fi
case "$ADAPTER" in
  booleans | matrix | none) ;;
  *) echo "::error::plan-adapter must be booleans, matrix or none, not '$ADAPTER'"; finish fail ;;
esac
case "$STAGE" in
  "" | fast) ;;
  *) echo "::error::stage must be empty or fast, not '$STAGE'"; finish fail ;;
esac
if [ "$STAGE" = fast ] && [ -n "$STAGE_GATE" ]; then
  echo "::error::pass stage fast (fast gate) or stage-gate (required gate), not both"
  finish fail
fi
if [ "$ADAPTER" != none ] && [ -z "$PLANNER" ]; then
  echo "::error::planner must name the planner job in needs; pass plan-adapter none for a gate without a plan"
  finish fail
fi
if [ "$ADAPTER" = none ] && { [ "$STAGE" = fast ] || [ -n "$STAGES" ]; }; then
  echo "::error::stage and stages need plan-adapter booleans or matrix"
  finish fail
fi
RETRIES=${RETRIES:-}
[ -n "$RETRIES" ] || RETRIES='{}'
# The gate judges toJSON(needs): exactly one non-empty JSON object. An empty input would give jq no record
# to judge, and so no error line and a false pass.
if ! jq -s -e 'length == 1 and (.[0] | type == "object" and length > 0)' <<<"${NEEDS:-}" >/dev/null 2>&1; then
  echo "::error::needs must be toJSON(needs) of the gate job: one non-empty JSON object"
  finish fail
fi
# The folded checks' diagnostics, one per line; they fail the verdict next to the plan's.
folded=""
nl=$'\n'
fold_error() { folded="${folded:+$folded$nl}$1"; }
if [ "${TITLE_OVERRIDE:-}" != "" ] && [ "${DRY_RUN:-false}" != true ]; then
  fold_error "pr-title: pr-title-test-override is for the self-test only and needs dry-run"
fi
if [ "${HEAVY_GATE:-false}" = true ]; then
  # Against the raw needs, before a retry fold: the heavy-gate step, which checks this too, is skipped
  # whenever the heavy job is, and a misnamed job must fail on every run.
  missing=$(jq -r --arg h "${HEAVY_JOB:-heavy}" --arg rn "${RELEASE_PR_NEEDS:-}" '
    . as $n
    | (if ($n | has($h)) then empty else "heavy-gate: \($h) is not in needs" end),
      ($rn | split(" ") | map(select(. != ""))[] | select(. as $j | $n | has($j) | not)
       | "heavy-gate: \(.) is in release-pr-needs, not in needs")' <<<"$NEEDS")
  if [ -n "$missing" ]; then fold_error "$missing"; fi
fi
# A retry adapter folds a job, its retry planner and its retry into one plan key, so the gate reads the
# first run unless the planner asked for a retry and the retry passed.
if ! shape=$(jq -r 'if type == "object" and all(keys[]; . != "") and all(.[]; type == "object" and all(.job, .plan, .retry; type == "string" and . != "")) then "ok" else "bad" end' <<<"$RETRIES" 2>/dev/null) || [ "$shape" != ok ]; then
  echo "::error::retries must be a JSON object of plan key to {job, plan, retry}, not '$RETRIES'"
  finish fail
fi
# Every mapping names three different jobs in needs, no job twice across mappings, and a plan key that is
# its own first job or names no other need, and no planner or stage-gate id, so a fold can never hide a
# missing job, overwrite a result or manufacture a control job's success.
wrong=$(jq -r --argjson r "$RETRIES" --arg planner "$PLANNER" --arg adapter "$ADAPTER" --arg sg "${STAGE_GATE:-}" '
. as $n
| [$r[] | .job, .plan, .retry] as $ids
| ([(if $adapter != "none" then $planner else empty end), $sg] | map(select(. != ""))) as $control
| (if ($ids | length) != ($ids | unique | length) then "retries name one job in two places: \($ids | join(","))" else empty end),
  ($r | to_entries[] | .key as $k | [$k, .value.job, .value.plan, .value.retry][] | select(. as $j | $control | index($j))
   | "retries \($k): \(.) is the planner or the stage-gate job"),
  ($r | to_entries[] | .key as $k | .value as $v
   | ([$v.job, $v.plan, $v.retry][] | select(. as $j | $n | has($j) | not) | "retries \($k): \(.) is not in needs"),
     (if $k != $v.job and (($n | has($k)) or ($ids | index($k))) then "retries \($k): the plan key names another job" else empty end))
' <<<"$NEEDS")
if [ -n "$wrong" ]; then
  while IFS= read -r line; do echo "::error::$line"; done <<<"$wrong"
  finish fail
fi
NEEDS=$(jq -c --argjson r "$RETRIES" '
reduce ($r | to_entries[]) as $e (.;
  $e.value as $v
  | .[$v.job].result as $first
  | (if $first != "success" and .[$v.plan].result == "success" and ((.[$v.plan].outputs.retry // "") == "true")
       and .[$v.retry].result == "success"
   then "success" else $first end) as $eff
  | del(.[$v.job], .[$v.plan], .[$v.retry])
  | .[$e.key] = {result: $eff})' <<<"$NEEDS")
echo "$NEEDS" | jq -c 'map_values(.result)'
bad=$(jq -r --arg plan "${PLAN:-}" --arg planner "$PLANNER" --arg adapter "$ADAPTER" --arg advisory "$ADVISORY" \
  --arg stage "$STAGE" --arg stages "${STAGES:-}" --arg sg "${STAGE_GATE:-}" '
($advisory | split(" ") | map(select(. != ""))) as $adv
| . as $needs
| (if $sg == "" then "success" else (.[$sg].result // "missing") end) as $sgr
| ($stages != "") as $has_st
| (if $has_st then (try ($stages | fromjson) catch "invalid") else null end) as $st
| (if $sg != "" and $sgr != "success" then "\($sg): the fast stage failed (result \($sgr))" else empty end),
(if $adapter == "none" then
  (to_entries[] | select(.key as $k | ($adv | index($k) | not) and $k != $sg) | select(.value.result != "success")
   | "\(.key): result \(.value.result)")
 else
  (try ($plan | fromjson) catch null) as $raw
  | (if $adapter == "matrix" and ($raw | type) == "object"
   then $raw | map_values(if type == "array" then length > 0 else . end) else $raw end) as $all
  | [keys[] | select(. != $planner and . != $sg)] as $needed
  | ([$needed[] | select(. as $k | $adv | index($k) | not)] | sort) as $jobs
| (if $sg == "" and $has_st and ($st | type) == "object"
 then [$jobs[] | select($st[.] == "fast" and ($needs[.].result != "success" and $needs[.].result != "skipped"))] | length > 0
 else false end) as $fast_bad
  | (if $stage == "fast" and ($all | type) == "object" and ($st | type) == "object"
   then $all | with_entries(select($st[.key] == "fast")) else $all end) as $p
  | if (has($planner) | not) then "\($planner): not in needs"
   elif .[$planner].result != "success" then "\($planner): \(.[$planner].result)"
   elif ($all | type) != "object" then "\($planner): no plan"
   elif $sg != "" and ($all | has($sg)) then "stage-gate \($sg) is a plan key"
   elif $stage == "fast" and ($has_st | not) then "stage fast needs stages"
   elif $has_st and ($st | type) != "object" then "stages is not a JSON object"
   elif $has_st and ([$st[] | select(. != "fast" and . != "slow")] | length) > 0 then
    "stages values must be fast or slow: \($stages)"
   elif $has_st and ($st | keys | sort) != ($all | keys | sort) then
    "stages keys \($st | keys | sort | join(",")) differ from the plan keys \($all | keys | sort | join(","))"
   elif $stage == "fast" and ([$needed[] | select($st[.] == "slow")] | length) > 0 then
    "slow jobs \([$needed[] | select($st[.] == "slow")] | join(",")) in the fast gate"
   elif ($p | keys | sort) != $jobs then
    "plan keys \($p | keys | sort | join(",")) differ from the gated jobs \($jobs | join(","))"
   else
    ($p | to_entries[] | select(.value | type != "boolean")
     | "\(.key): plan value \(.value | tojson) is not a boolean"),
    (to_entries[] | select(.key as $k | $jobs | index($k)) | .key as $j | .value.result as $r
     | if $p[$j] == true then
       (if $r == "success" then empty
       elif $r == "skipped" and ($sgr != "success" or $fast_bad) and $has_st and $st[$j] == "slow"
       then "\($j): selected, skipped because the fast stage failed"
       else "\($j): selected, result \($r)" end)
      else (if $r == "skipped" then empty else "\($j): not selected, result \($r)" end)
      end)
   end
 end)' <<<"$NEEDS")
# The folded checks: a title or heavy-gate step that failed, or never finished, fails the verdict.
if [ "${PR_TITLE:-false}" = true ]; then
  case "${TITLE_VERDICT:-}" in
    pass) ;;
    fail) fold_error "pr-title: the PR title fails the check (step Check the title)" ;;
    *) fold_error "pr-title: the title check did not finish" ;;
  esac
fi
if [ "${HEAVY_GATE:-false}" = true ]; then
  case "${RELEASE_PR:-}" in
    true | false) ;;
    *) fold_error "heavy-gate: the release-PR check did not finish" ;;
  esac
  if [ "${HEAVY_OUTCOME:-}" = failure ] || [ "${HEAVY_VERDICT:-}" = fail ]; then
    fold_error "heavy-gate: the heavy tier or a release-pr-needs job did not pass (step heavy-gate)"
  elif [ "${HEAVY_OUTCOME:-}" = skipped ] && [ "${RELEASE_PR:-}" = true ] && [ "${PR_MERGED:-false}" != true ]; then
    fold_error "heavy-gate: ${HEAVY_JOB:-heavy} was skipped; a release PR must run the heavy tier"
  elif [ "${HEAVY_OUTCOME:-}" != success ] && [ "${HEAVY_OUTCOME:-}" != skipped ]; then
    fold_error "heavy-gate: the heavy-gate step did not finish"
  fi
fi
if [ -n "$folded" ]; then bad="${bad:+$bad$nl}$folded"; fi
if [ -n "$bad" ]; then
  while IFS= read -r line; do echo "::error::$line"; done <<<"$bad"
  finish fail
fi
echo "all gated jobs match the plan"
finish pass
