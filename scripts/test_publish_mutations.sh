#!/usr/bin/env bash
# Offline mutation tests for the S2 publish guard in
# scripts/test_verify_release.sh. Each case copies release.yml to an
# isolated temp file, applies one surgical mutation to the copy (never to
# the tracked workflow), and runs the harness against it via the RELEASE_WF
# override. Every mutant must exit nonzero and name its targeted FAIL;
# the clean copy must pass. Nothing here executes uv or publishes: the
# guard under test is static, and the publish run line is never run.
# Temp files only under ${TMPDIR:-/tmp}.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
wf="${here}/../.github/workflows/release.yml"
harness="${here}/test_verify_release.sh"
root="$(mktemp -d "${TMPDIR:-/tmp}/publish-mutations.XXXXXX")"
trap 'rm -rf "${root}"' EXIT

fails=0

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; fails=$((fails + 1)); }

# The tracked workflow must not move during the run: hash it before and
# after and compare at the end.
before="$(sha256sum "${wf}" | cut -d' ' -f1)"

# The exact publish run line as it appears in the workflow.
RUN_LINE='        run: uv publish --trusted-publishing always "dist/${WHEEL}" "dist/${WHEEL}.publish.attestation" "dist/${SDIST}" "dist/${SDIST}.publish.attestation"'

# mutate <file> <from> <to>
# Replaces the first literal occurrence of <from> on a single line with
# <to> (index/substr, no regex escaping). A missing fragment is a hard
# error: the mutation must always apply.
mutate() { # file, from, to
  awk -v from="$2" -v to="$3" '
    !done && index($0, from) {
      i = index($0, from)
      print substr($0, 1, i - 1) to substr($0, i + length(from))
      done = 1
      next
    }
    { print }
    END { if (!done) exit 3 }
  ' "$1" > "$1.mut" && mv "$1.mut" "$1" || {
    echo "mutation did not apply: fragment not found in $1" >&2
    exit 1
  }
}

# expect <label> <copy> <zero|nonzero> <target-FAIL fragment>
# For mutants: the targeted fragment is matched only on lines starting
# with 'FAIL: ' (the same text also appears on PASS lines), and both the
# child exit code and the exact targeted failure line are reported.
expect() { # label, copy, want-rc, targeted FAIL text
  rc=0
  RELEASE_WF="$2" bash "${harness}" > "${root}/out" 2> "${root}/err" || rc=$?
  cat "${root}/out" "${root}/err" > "${root}/combined"
  if [ "$3" = zero ]; then
    if [ "${rc}" -eq 0 ]; then
      pass "$1: clean workflow passes the harness (child rc 0)"
    else
      fail "$1: clean workflow exits with child rc ${rc}"
      grep '^FAIL:' "${root}/combined" || tail -n 20 "${root}/combined"
    fi
  else
    targeted="$(grep '^FAIL:' "${root}/combined" | grep -F -- "$4" | head -n 1 || true)"
    if [ "${rc}" -eq 0 ]; then
      fail "$1: mutant passes the harness (child rc 0)"
    elif [ -n "${targeted}" ]; then
      pass "$1: child rc ${rc}, targeted FAIL line: ${targeted}"
    else
      fail "$1: child rc ${rc} but no FAIL line contains '$4'"
      grep '^FAIL:' "${root}/combined" || tail -n 20 "${root}/combined"
    fi
  fi
}

# 0 baseline: an untouched copy must pass.
cp "${wf}" "${root}/clean.yml"
expect "baseline" "${root}/clean.yml" zero ""

# 1 drop the wheel attestation sidecar from the publish command.
cp "${wf}" "${root}/wheel_sidecar.yml"
mutate "${root}/wheel_sidecar.yml" '"dist/${WHEEL}.publish.attestation" ' ''
expect "drop wheel sidecar" "${root}/wheel_sidecar.yml" nonzero \
  "runs the exact single active uv publish command"

# 2 drop the sdist attestation sidecar from the publish command.
cp "${wf}" "${root}/sdist_sidecar.yml"
mutate "${root}/sdist_sidecar.yml" ' "dist/${SDIST}.publish.attestation"' ''
expect "drop sdist sidecar" "${root}/sdist_sidecar.yml" nonzero \
  "runs the exact single active uv publish command"

# 3 add an extra path to the publish command.
cp "${wf}" "${root}/extra_path.yml"
mutate "${root}/extra_path.yml" '"dist/${SDIST}.publish.attestation"' \
  '"dist/${SDIST}.publish.attestation" "dist/sbom.cdx.json"'
expect "extra path" "${root}/extra_path.yml" nonzero \
  "runs the exact single active uv publish command"

# 4 bypass the validation step: continue-on-error on 'Validate attestations'.
cp "${wf}" "${root}/bypass.yml"
mutate "${root}/bypass.yml" '      - name: Validate attestations' \
  '      - name: Validate attestations
        continue-on-error: true'
expect "bypass validation" "${root}/bypass.yml" nonzero \
  "no failure bypass"

# 5 comment-only: the publish run line is commented out, so nothing active
# remains; comments must not satisfy the guard.
cp "${wf}" "${root}/comment_only.yml"
mutate "${root}/comment_only.yml" "${RUN_LINE}" "# ${RUN_LINE}"
expect "comment-only" "${root}/comment_only.yml" nonzero \
  "runs the exact single active uv publish command"

# 6 regression: the exact uv publish command moves to a decoy step appended
# to the pypi job while the Publish step's command is replaced. A job-wide
# line count would still find the exact line once; the check bounded to the
# actual Publish step must fail.
cp "${wf}" "${root}/moved_command.yml"
mutate "${root}/moved_command.yml" "${RUN_LINE}" '        run: echo moved-away'
{
  echo '      - name: Decoy publisher'
  echo "${RUN_LINE}"
} >> "${root}/moved_command.yml"
expect "moved command" "${root}/moved_command.yml" nonzero \
  "runs the exact single active uv publish command"

# 7 regression: a validation bypass written as a step item's first key,
# '- continue-on-error: true', on its own step between validation and
# publish; the bypass count must catch the first-key position.
cp "${wf}" "${root}/first_key_bypass.yml"
mutate "${root}/first_key_bypass.yml" '      - name: Publish to PyPI' \
  '      - continue-on-error: true
        run: echo swallowed
      - name: Publish to PyPI'
expect "first-key bypass" "${root}/first_key_bypass.yml" nonzero \
  "no failure bypass"

# 8 arbiter round-1 finding 1: a YAML plain-scalar continuation line under
# the Publish run key folds into the logical command, appending an extra
# path the exact first-physical-line match cannot see. The first line stays
# exactly the expected run line; the guard must compare the full logical
# command (by rejecting multi-line/folded publish scalars), so the exact-
# command FAIL must fire.
cp "${wf}" "${root}/continuation.yml"
mutate "${root}/continuation.yml" '"dist/${SDIST}.publish.attestation"' \
  '"dist/${SDIST}.publish.attestation"
          dist/sbom.cdx.json'
expect "continuation line" "${root}/continuation.yml" nonzero \
  "runs the exact single active uv publish command"

# 9 arbiter round-1 finding 2: the validation bypass in quoted-key spelling,
# '"continue-on-error": true' on the 'Validate attestations' step. YAML
# parses the quoted key to the same bypass key; the guard must reject
# quoted spellings, not only the bare key.
cp "${wf}" "${root}/quoted_bypass.yml"
mutate "${root}/quoted_bypass.yml" '      - name: Validate attestations' \
  '      - name: Validate attestations
        "continue-on-error": true'
expect "quoted bypass" "${root}/quoted_bypass.yml" nonzero \
  "no failure bypass"

# Isolation: the tracked workflow is byte-identical after the run.
after="$(sha256sum "${wf}" | cut -d' ' -f1)"
if [ "${before}" = "${after}" ]; then
  pass "tracked release.yml untouched by the mutation run"
else
  fail "tracked release.yml changed during the mutation run"
fi

if [ "${fails}" -ne 0 ]; then
  echo "${fails} check(s) failed"
  exit 1
fi
echo "all mutation cases behaved as targeted"
