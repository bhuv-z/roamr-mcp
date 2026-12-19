#!/usr/bin/env bash
# Offline tests for the E2E workflow's summary job. The summary job's
# `run:` block (step "Summary") is extracted and executed as-is across a
# full result matrix, so the production decision logic is what is tested:
# exit 0 only when the smoke job succeeded, the agent job succeeded and
# its check exited 0; every other combination exits 1, writes a FAIL line
# to $GITHUB_STEP_SUMMARY and annotates the run with ::error::. Matrix A:
# 4 smoke results x 4 agent exit codes with the agent job successful.
# Matrix B: agent failure, cancelled and skipped with empty and 0 exit
# codes. Bonus: an unknown agent result fails closed regardless of output.
# Static assertions trace the wiring with grep/awk, scoped to the right
# job block: the summary job's needs, the job-level if: always() (not
# step-level), the agent job's exit_code output, the Summary step env
# bindings, OPENROUTER_API_KEY appearing exactly once in the workflow
# inside the agent job's Agent check step env, and no ${{ }} expressions
# inside the summary run block. No YAML lib, no network, no dependencies
# beyond bash. Temp files only under ${TMPDIR:-/tmp}.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Workflow path overridable so mutation tests can point the harness at a
# temp copy without touching the tracked file.
e2e_wf="${E2E_WF:-${here}/../.github/workflows/e2e.yml}"
root="$(mktemp -d "${TMPDIR:-/tmp}/e2e-summary-test.XXXXXX")"
trap 'rm -rf "${root}"' EXIT

fails=0

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; fails=$((fails + 1)); }

# Extract the run block of the step with the given name in the given file.
# Stops at the next step item — named or anonymous — or at the next job
# heading, so a step that is the last of its job cannot leak the following
# job's lines into the block, and an anonymous step can never leak into the
# block of the named step before it.
extract() {
  awk -v want="      - name: $2" '
    $0 == want { instep = 1; next }
    instep && /^      - / { exit }
    instep && /^  [^ ]/ { exit }
    instep && /^        run: \|$/ { inrun = 1; next }
    inrun { sub(/^          /, ""); print }
  ' "$1"
}

# Everything between the named step item and the next step item (named or
# anonymous) or job heading, for static gating checks on a step, as above.
step_body() {
  awk -v want="      - name: $2" '
    $0 == want { instep = 1; next }
    instep && /^      - / { exit }
    instep && /^  [^ ]/ { exit }
    instep { print }
  ' "$1"
}

# A job's block: lines from the "  <job>:" heading up to the next job
# heading, so a check scoped to one job cannot be satisfied by another.
job_block() { # file, job-name
  awk -v job="  $2:" '
    $0 == job { injob = 1; next }
    injob && /^  [^ ]/ { exit }
    injob { print }
  ' "$1"
}

# Fixed-string whole-line match in a file.
grep_line() { # desc, needle, file
  if grep -qxF -- "$2" "$3"; then
    pass "$1"
  else
    fail "$1 (missing exact line: '$2')"
  fi
}

# Part 1: extract the summary job's Summary run block. The block must be
# unambiguous (exactly one Summary step in the summary job) and carry the
# production decision strings, so a mis-extraction fails loudly instead of
# testing the wrong code.
job_block "${e2e_wf}" summary > "${root}/summary_job.yml"
if [ ! -s "${root}/summary_job.yml" ]; then
  echo "FAIL: no summary job found in ${e2e_wf}"
  exit 1
fi
summary_steps="$(grep -cxF '      - name: Summary' "${root}/summary_job.yml" || true)"
if [ "${summary_steps}" -ne 1 ]; then
  echo "FAIL: expected exactly one 'Summary' step in the summary job (found ${summary_steps})"
  exit 1
fi
extract "${root}/summary_job.yml" "Summary" > "${root}/summary.sh"
if [ ! -s "${root}/summary.sh" ] \
  || ! grep -qF 'PASS — agent check' "${root}/summary.sh" \
  || ! grep -qF '"$SMOKE_RESULT"' "${root}/summary.sh"; then
  echo "FAIL: could not extract the summary job's Summary run block from ${e2e_wf}"
  exit 1
fi

# Part 2: run the extracted block across the result matrix. Each case sets
# the three step env vars and GITHUB_STEP_SUMMARY at a temp file, runs the
# block with bash, and asserts the exit code, the required message in the
# summary file, and the ::error:: annotation on stdout (absent on green).
summary_case() { # desc, smoke-result, agent-result, agent-exit-code, want-exit, want-summary-substring
  desc="$1"; smoke="$2"; agent_result="$3"; agent_exit="$4"; want_rc="$5"; want_substr="$6"
  sum="${root}/case.summary"
  out="${root}/case.out"
  err="${root}/case.err"
  : > "${sum}"
  rc=0
  SMOKE_RESULT="${smoke}" AGENT_RESULT="${agent_result}" AGENT_EXIT_CODE="${agent_exit}" \
    GITHUB_STEP_SUMMARY="${sum}" bash "${root}/summary.sh" > "${out}" 2> "${err}" || rc=$?
  problems=""
  if [ "${rc}" -ne "${want_rc}" ]; then
    problems="${problems} exit ${rc} (want ${want_rc});"
  fi
  if grep -qF -- "${want_substr}" "${sum}"; then
    :
  else
    problems="${problems} summary file lacks '${want_substr}';"
  fi
  if [ "${want_rc}" -eq 0 ]; then
    if grep -qF '::error::' "${out}"; then
      problems="${problems} green case emitted ::error::;"
    fi
  else
    if ! grep -qF '::error::' "${out}"; then
      problems="${problems} no ::error:: annotation on stdout;"
    fi
  fi
  if [ -z "${problems}" ]; then
    pass "${desc} (exit ${rc})"
  else
    fail "${desc} (exit ${rc}) ${problems}"
    echo "--- summary file ---"
    cat "${sum}"
    echo "--- stdout ---"
    cat "${out}"
    echo "--- stderr ---"
    cat "${err}"
  fi
}

# Matrix A: agent job successful; 4 smoke results x 4 exit codes. A smoke
# result other than success fails first, regardless of the agent exit code.
for smoke in success failure cancelled skipped; do
  for agent_exit in 0 1 78 ""; do
    label="matrix A: smoke=${smoke} agent-exit=${agent_exit:-<empty>}"
    if [ "${smoke}" != "success" ]; then
      summary_case "${label}" "${smoke}" success "${agent_exit}" 1 "network-free smoke"
    else
      case "${agent_exit}" in
        0) summary_case "${label}" success success "${agent_exit}" 0 "PASS — agent check" ;;
        1) summary_case "${label}" success success "${agent_exit}" 1 "agent check (exit" ;;
        78) summary_case "${label}" success success "${agent_exit}" 1 "no model available" ;;
        *) summary_case "${label}" success success "${agent_exit}" 1 "no output" ;;
      esac
    fi
  done
done

# Matrix B: smoke successful; agent job failure, cancelled or skipped, with
# an empty or 0 exit code. The agent result is judged before the exit code,
# so both exit values give the same failure.
for agent_result in failure cancelled skipped; do
  for agent_exit in "" 0; do
    label="matrix B: agent=${agent_result} exit=${agent_exit:-<empty>}"
    case "${agent_result}" in
      failure) summary_case "${label}" success "${agent_result}" "${agent_exit}" 1 "agent check failed" ;;
      cancelled) summary_case "${label}" success "${agent_result}" "${agent_exit}" 1 "agent check cancelled" ;;
      skipped) summary_case "${label}" success "${agent_result}" "${agent_exit}" 1 "agent check skipped" ;;
    esac
  done
done

# Bonus: an unknown agent result fails closed regardless of the exit code.
summary_case "bonus: unknown agent result fails closed" success unknown 0 1 "agent check job result"

# Part 3: static wiring checks, scoped so a match in another job cannot
# satisfy them. The summary job block from Part 1 is reused.
job_block "${e2e_wf}" agent > "${root}/agent_job.yml"
step_body "${root}/summary_job.yml" "Summary" > "${root}/summary_step.yml"
step_body "${root}/agent_job.yml" "Agent check" > "${root}/agent_step.yml"

grep_line "wiring: summary job needs [smoke, agent]" '    needs: [smoke, agent]' "${root}/summary_job.yml"

# The always() gate must sit on the job (4-space job-key indent), not on
# the Summary step (8-space step-key indent, or as the step item's first
# key). Both counts are asserted together.
summary_if_lines="$(grep -cxF '    if: always()' "${root}/summary_job.yml" || true)"
summary_step_if_lines="$(awk '/^ {8}if:/ || /^ {6}-[[:space:]]+if:/ { n++ } END { print n + 0 }' "${root}/summary_step.yml")"
if [ "${summary_if_lines}" -eq 1 ] && [ "${summary_step_if_lines}" -eq 0 ]; then
  pass "wiring: summary job has job-level if: always() (not step-level)"
else
  fail "wiring: summary job has job-level if: always() (not step-level) (job-level 'if: always()' lines: ${summary_if_lines}, step-level if lines in Summary step: ${summary_step_if_lines})"
fi

grep_line "wiring: agent job output exit_code <- steps.agent.outputs.exit_code" '      exit_code: ${{ steps.agent.outputs.exit_code }}' "${root}/agent_job.yml"

# The Summary step env binds the three decision inputs, on exact whole
# lines within the step, so a copy elsewhere cannot satisfy the check.
grep_line "wiring: Summary step env binds SMOKE_RESULT <- needs.smoke.result" '          SMOKE_RESULT: ${{ needs.smoke.result }}' "${root}/summary_step.yml"
grep_line "wiring: Summary step env binds AGENT_RESULT <- needs.agent.result" '          AGENT_RESULT: ${{ needs.agent.result }}' "${root}/summary_step.yml"
grep_line "wiring: Summary step env binds AGENT_EXIT_CODE <- needs.agent.outputs.exit_code" '          AGENT_EXIT_CODE: ${{ needs.agent.outputs.exit_code }}' "${root}/summary_step.yml"

# OPENROUTER_API_KEY is bound exactly once in the whole file (whole-word
# occurrences; the secrets.* name does not count), the secret reference
# secrets.OPENROUTER_API_KEY_E2E appears exactly once in the whole file, and
# that binding is the exact env line of the agent job's Agent check step.
ork_count="$(grep -ow 'OPENROUTER_API_KEY' "${e2e_wf}" | wc -l || true)"
ork_secret_count="$(grep -oF 'secrets.OPENROUTER_API_KEY_E2E' "${e2e_wf}" | wc -l || true)"
ork_step_line="$(grep -cxF '          OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY_E2E }}' "${root}/agent_step.yml" || true)"
if [ "${ork_count}" -eq 1 ] && [ "${ork_secret_count}" -eq 1 ] && [ "${ork_step_line}" -eq 1 ]; then
  pass "wiring: OPENROUTER_API_KEY bound exactly once, in the agent job's Agent check step env (secret reference appears exactly once)"
else
  fail "wiring: OPENROUTER_API_KEY bound exactly once, in the agent job's Agent check step env (whole-file word occurrences: ${ork_count}, secret reference occurrences: ${ork_secret_count}, exact env line in Agent check step: ${ork_step_line})"
fi

# The summary run block is pure bash: no workflow expressions survive into
# it, so the extracted logic is what the matrix above executes.
gh_exprs="$(awk '{ n += gsub(/[$][{][{]/, "") } END { print n + 0 }' "${root}/summary.sh")"
if [ "${gh_exprs}" -eq 0 ]; then
  pass 'wiring: summary run block contains no ${{ }} expressions'
else
  fail "wiring: summary run block contains no \${{ }} expressions (found ${gh_exprs})"
fi

if [ "${fails}" -ne 0 ]; then
  echo "${fails} check(s) failed"
  exit 1
fi
echo "all cases passed"
