#!/usr/bin/env bash
# Offline tests for the inline verification steps of the release pipeline.
# Each consumer's `run:` block (id: verify) is extracted and executed
# as-is, so the production logic is what is tested:
#   - build.yml  attest job  "Verify artifact"
#   - release.yml release job "Verify artifact"
#   - release.yml pypi job    "Verify release artifact"
# The pypi job additionally owns the attestation validator
# ("Validate attestations") and the pre-attestation guard ("Reject
# pre-existing attestations"); those cases run only there. Static
# assertions trace the step -> job -> workflow -> caller output chain and
# the decision-7 control-flow guarantees (existing tag, failed signing,
# substituted verifier) with grep/awk, plus the pypi setup-uv checksum pin
# (require-checksums plus the known-good 64-hex digest). Also covers the
# round-1 review fixes: main-gated build caller, fail-closed publish
# recording, canonical manifest lines and exact distribution names, and the
# checkout-free gh-release --repo scan (inline python3 stdlib). Also covers
# the S2 publish guard, scoped to the pypi job: the bounded Publish step's
# single active exact trusted-publishing run command, the unique pinned
# 'Validate attestations' step, the WHEEL/SDIST verify-output bindings,
# 'Validate attestations' sitting immediately before 'Publish to PyPI'
# (anonymous step items detected), and no if/continue-on-error bypass
# (quoted-key spellings counted; multi-line/folded publish scalars
# rejected). No YAML lib, no network, no dependencies beyond bash. Temp
# files only under ${TMPDIR:-/tmp}.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Workflow paths overridable so mutation tests can point the harness at
# temp copies without touching the tracked files.
build_wf="${BUILD_WF:-${here}/../.github/workflows/build.yml}"
release_wf="${RELEASE_WF:-${here}/../.github/workflows/release.yml}"
root="$(mktemp -d "${TMPDIR:-/tmp}/verify-release-test.XXXXXX")"
trap 'rm -rf "${root}"' EXIT

VERSION="1.2.3"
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

# One line per step item of a job block: the '- name:' value, or
# "<anonymous>" for an item without one. Only the 6-space step-list indent
# counts, so job-level keys and block-scalar content cannot interfere. Used
# for order checks where a nameless inserted step must not slip through.
step_names() { # file
  awk '
    /^      - / {
      if (started) print name
      started = 1
      name = "<anonymous>"
      if ($0 ~ /^      - name: /) {
        name = $0
        sub(/^      - name: /, "", name)
      }
      next
    }
    END { if (started) print name }
  ' "$1"
}

# name<TAB>value pairs of the on.workflow_call.outputs block.
wc_pairs() {
  awk '
    $0 == "  workflow_call:" { wc = 1; next }
    wc && /^(  [^ ]|[^ ])/ { exit }
    wc && $0 == "    outputs:" { o = 1; next }
    o && $0 ~ /^      [^ ]+:$/ { n = $0; sub(/^      /, "", n); sub(/:$/, "", n); next }
    o && n != "" && $0 ~ /^        value:/ { v = $0; sub(/^        value: */, "", v); print n "\t" v; n = "" }
  ' "$1"
}

# Fixed-string link checks; a miss names the missing link.
grep_link() { # desc, needle, file
  if grep -qF -- "$2" "$3"; then
    pass "$1"
  else
    fail "$1 (missing link: '$2' not found in ${3##*/})"
  fi
}
text_check() { # desc, needle, text
  if grep -qF -- "$2" <<<"$3"; then
    pass "$1"
  else
    fail "$1 (missing link: '$2')"
  fi
}

# Extract each consumer's verify step and sanity-check it.
extract "${build_wf}" "Verify artifact" > "${root}/step_build.sh"
if [ "$(wc -l < "${root}/step_build.sh")" -lt 10 ] || ! grep -q 'sha256sum --check --strict' "${root}/step_build.sh"; then
  echo "FAIL: could not extract 'Verify artifact' from build.yml"
  exit 1
fi
extract "${release_wf}" "Verify artifact" > "${root}/step_release.sh"
if [ "$(wc -l < "${root}/step_release.sh")" -lt 10 ] || ! grep -q 'sha256sum --check --strict' "${root}/step_release.sh"; then
  echo "FAIL: could not extract 'Verify artifact' from release.yml"
  exit 1
fi
extract "${release_wf}" "Verify release artifact" > "${root}/step_pypi.sh"
if [ "$(wc -l < "${root}/step_pypi.sh")" -lt 10 ] || ! grep -q 'sha256sum --check --strict' "${root}/step_pypi.sh"; then
  echo "FAIL: could not extract 'Verify release artifact' from release.yml"
  exit 1
fi
extract "${release_wf}" "Validate attestations" > "${root}/attest.sh"
if [ "$(wc -l < "${root}/attest.sh")" -lt 10 ] || ! grep -q 'hashlib' "${root}/attest.sh"; then
  echo "FAIL: could not extract attestation step from release.yml"
  exit 1
fi
extract "${release_wf}" "Reject pre-existing attestations" > "${root}/preatt.sh"
if ! grep -q 'publish.attestation' "${root}/preatt.sh"; then
  echo "FAIL: could not extract pre-attestation guard from release.yml"
  exit 1
fi

# Fresh fixture: sets $case (case root), $dir (case/dist), $digest.
make_dist() {
  case="$(mktemp -d "${root}/case.XXXXXX")"
  dir="${case}/dist"
  mkdir "${dir}"
  printf 'wheel' > "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl"
  printf 'sdist' > "${dir}/roamr_mcp-${VERSION}.tar.gz"
  printf '{}' > "${dir}/sbom.cdx.json"
  remanifest
}

# (Re)build SHA256SUMS the way the build job does, and its digest.
remanifest() {
  rm -f "${dir}/SHA256SUMS"
  (cd "${dir}" && sha256sum -- * > SHA256SUMS)
  redigest
}
redigest() { digest="$(sha256sum "${dir}/SHA256SUMS" | cut -d' ' -f1)"; }

# run_step -> sets rc; stdout/stderr in ${case}/out, ${case}/err; outputs in ${case}/gh_out
run_step() {
  : > "${case}/gh_out"
  rc=0
  (cd "${case}" && VERSION="${VERSION}" MANIFEST_DIGEST="${digest}" GITHUB_OUTPUT="${case}/gh_out" \
    bash "${step_sh}" > "${case}/out" 2> "${case}/err") || rc=$?
}

expect_fail() {
  run_step
  if [ "${rc}" -ne 0 ] && [ ! -s "${case}/gh_out" ]; then pass "$suite_label: $1 (exit ${rc})"; else fail "$suite_label: $1 (exit ${rc}, output written: $(cat "${case}/gh_out"))"; fi
}

# The full fixture suite, run against one consumer's extracted verify step.
run_verify_suite() {
  suite_label="$1"
  step_sh="$2"

  # 1 success
  make_dist
  run_step
  want="wheel=roamr_mcp-${VERSION}-py3-none-any.whl
sdist=roamr_mcp-${VERSION}.tar.gz"
  if [ "${rc}" -eq 0 ] && [ "$(cat "${case}/gh_out")" = "${want}" ]; then pass "$suite_label: success (exit 0)"; else fail "$suite_label: success (exit ${rc})"; cat "${case}/err"; fi

  # 2 wrong manifest digest
  make_dist
  digest="0000000000000000000000000000000000000000000000000000000000000000"
  expect_fail "wrong manifest digest"

  # 3 malformed / incomplete manifest (digest recomputed so only manifest logic can catch it)
  make_dist
  grep -v '\.tar\.gz$' "${dir}/SHA256SUMS" > "${dir}/m" && mv "${dir}/m" "${dir}/SHA256SUMS"
  redigest
  expect_fail "manifest missing a listed entry"
  make_dist
  head -c 40 "${dir}/SHA256SUMS" > "${dir}/m" && mv "${dir}/m" "${dir}/SHA256SUMS"
  redigest
  expect_fail "truncated manifest line"

  # 4 tampered file
  make_dist
  printf 'x' >> "${dir}/roamr_mcp-${VERSION}.tar.gz"
  expect_fail "tampered file"

  # 5 extra distribution (listed in a fresh, correct manifest)
  make_dist
  printf 'other' > "${dir}/roamr_mcp-9.9.9-py3-none-any.whl"
  remanifest
  expect_fail "extra distribution"

  # 6 wrong version
  make_dist
  saved="${VERSION}"; VERSION="2.0.0"
  expect_fail "version mismatch"
  VERSION="${saved}"

  # 7 symlink wheel
  make_dist
  mv "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl" "${case}/real.whl"
  ln -s "../real.whl" "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl"
  remanifest
  expect_fail "symlinked wheel"
  # 7b symlink sdist
  make_dist
  mv "${dir}/roamr_mcp-${VERSION}.tar.gz" "${case}/real.tgz"
  ln -s "../real.tgz" "${dir}/roamr_mcp-${VERSION}.tar.gz"
  remanifest
  expect_fail "symlinked sdist"

  # 8 unsafe manifest entries: otherwise valid manifest plus a correctly hashed
  # line for a file outside dist/. Must be rejected for the unsafe name, before
  # any checksum run could read it.
  for bad in "../x" "./x" ".." "-x"; do
    make_dist
    printf 'secret' > "${case}/x"
    h="$(sha256sum "${case}/x" | cut -d' ' -f1)"
    printf '%s  %s\n' "${h}" "${bad}" >> "${dir}/SHA256SUMS"
    redigest
    expect_fail "unsafe manifest entry ${bad}"
    if grep -q 'unsafe manifest entry' "${case}/err" && ! grep -q 'OK' "${case}/err"; then
      pass "$suite_label: unsafe entry ${bad} rejected by name check, path not read"
    else
      fail "$suite_label: unsafe entry ${bad} not rejected by name check"
    fi
  done

  # 9 exact file set and manifest contents
  make_dist
  printf 'extra' > "${dir}/notes.txt"
  remanifest
  expect_fail "extra non-distribution file"

  make_dist
  printf '{}' > "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl.publish.attestation"
  remanifest
  expect_fail "preloaded attestation file"

  make_dist
  mv "${dir}/sbom.cdx.json" "${case}/real.json"
  ln -s "../real.json" "${dir}/sbom.cdx.json"
  remanifest
  expect_fail "symlinked sbom"

  make_dist
  mv "${dir}/SHA256SUMS" "${case}/real.sums"
  ln -s "../real.sums" "${dir}/SHA256SUMS"
  expect_fail "symlinked SHA256SUMS"

  make_dist
  head -n 1 "${dir}/SHA256SUMS" >> "${dir}/SHA256SUMS"
  redigest
  expect_fail "duplicate manifest entry"

  make_dist
  grep -v 'sbom.cdx.json$' "${dir}/SHA256SUMS" > "${dir}/m" && mv "${dir}/m" "${dir}/SHA256SUMS"
  redigest
  expect_fail "manifest missing sbom entry"

  make_dist
  printf 'more' > "${case}/other.txt"
  h="$(sha256sum "${case}/other.txt" | cut -d' ' -f1)"
  printf '%s  %s\n' "${h}" "other.txt" >> "${dir}/SHA256SUMS"
  redigest
  expect_fail "manifest extra safe-named entry"

  # Canonical manifest lines (round-1 finding 3): a comment line is data,
  # not a directive; a wheel entry hidden behind a "# " prefix does not make
  # the manifest canonical, and a malformed record line is rejected.
  make_dist
  printf '# a comment line\n' >> "${dir}/SHA256SUMS"
  redigest
  expect_fail "comment line in manifest"
  if grep -qF 'non-canonical manifest line' "${case}/err"; then
    pass "$suite_label: comment line rejected as non-canonical"
  else
    fail "$suite_label: comment line not rejected as non-canonical"
  fi

  make_dist
  wh="$(sha256sum "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl" | cut -d' ' -f1)"
  printf '# %s  roamr_mcp-%s-py3-none-any.whl\n' "${wh}" "${VERSION}" >> "${dir}/SHA256SUMS"
  printf 'x' >> "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl"
  redigest
  expect_fail "wheel entry hidden behind a comment line, wheel tampered"

  make_dist
  grep -v '\.tar\.gz$' "${dir}/SHA256SUMS" > "${dir}/m" && mv "${dir}/m" "${dir}/SHA256SUMS"
  printf 'abc  roamr_mcp-%s.tar.gz\n' "${VERSION}" >> "${dir}/SHA256SUMS"
  redigest
  expect_fail "manifest line with short hex digest"
  if grep -qF 'non-canonical manifest line' "${case}/err"; then
    pass "$suite_label: short-hex line rejected as non-canonical"
  else
    fail "$suite_label: short-hex line not rejected as non-canonical"
  fi

  make_dist
  sh="$(sha256sum "${dir}/roamr_mcp-${VERSION}.tar.gz" | cut -d' ' -f1)"
  grep -v '\.tar\.gz$' "${dir}/SHA256SUMS" > "${dir}/m" && mv "${dir}/m" "${dir}/SHA256SUMS"
  printf '%s roamr_mcp-%s.tar.gz\n' "${sh}" "${VERSION}" >> "${dir}/SHA256SUMS"
  redigest
  expect_fail "manifest line with single-space separator"

  # No glob into subject names (round-1 finding 4): distribution names are
  # matched exactly, so a wheel named with a glob metacharacter or with
  # whitespace is not the verified wheel.
  make_dist
  mv "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl" "${dir}/roamr_mcp-${VERSION}-*.whl"
  remanifest
  expect_fail "wheel name with glob metacharacter"

  make_dist
  mv "${dir}/roamr_mcp-${VERSION}-py3-none-any.whl" "${dir}/roamr_mcp-${VERSION}-py3 none-any.whl"
  remanifest
  expect_fail "wheel name with whitespace"

  # Mutation self-check (substituted-verifier defense): delete the whole
  # digest-comparison if/fi block from a temp copy (literal index() match,
  # no regex escaping). The wrong-digest fixture must then succeed, which
  # proves the comparison in the real step is what rejects it. The weakened
  # copy never leaves the temp dir and is asserted removed below.
  awk -v pat='if [ "${actual}" != "${MANIFEST_DIGEST}" ]; then' '
    index($0, pat) { skip = 1; next }
    skip && $0 == "fi" { skip = 0; next }
    !skip { print }
  ' "${step_sh}" > "${root}/mutant.sh"
  if cmp -s "${step_sh}" "${root}/mutant.sh"; then
    fail "$suite_label: digest mutation did not change the extracted step"
  else
    make_dist
    digest="0000000000000000000000000000000000000000000000000000000000000000"
    step_sh="${root}/mutant.sh"
    run_step
    step_sh="$2"
    if [ "${rc}" -eq 0 ]; then
      pass "$suite_label: digest check proven (wrong digest passes without the comparison)"
    else
      fail "$suite_label: digest mutation still rejected wrong digest (exit ${rc})"
      cat "${case}/err"
    fi
  fi
  rm -f "${root}/mutant.sh"
  if [ ! -e "${root}/mutant.sh" ]; then
    pass "$suite_label: weakened mutant copy removed"
  else
    fail "$suite_label: weakened mutant copy left behind"
  fi
}

run_verify_suite "build.yml attest 'Verify artifact'" "${root}/step_build.sh"
run_verify_suite "release.yml release 'Verify artifact'" "${root}/step_release.sh"
run_verify_suite "release.yml pypi 'Verify release artifact'" "${root}/step_pypi.sh"

# 10 attestation validation (extracted "Validate attestations" step, pypi job).
# make_att <dist-file> <subject-name> <sha256>: writes a PEP 740 file whose
# in-toto statement carries the given subject. File shape is the bare PEP 740
# Attestation object (version, verification_material, envelope), as written
# by astral-sh/attest-action; not a Provenance bundle wrapper.
make_att() {
  python3 - "$1" "$2" "$3" <<'PY'
import base64, json, sys
dist_file, name, sha = sys.argv[1:4]
stmt = {
    "_type": "https://in-toto.io/Statement/v1",
    "subject": [{"name": name, "digest": {"sha256": sha}}],
    "predicateType": "https://docs.pypi.org/attestations/publish/v1",
    "predicate": {},
}
doc = {
    "version": 1,
    "verification_material": {"certificate": "", "transparency_entries": []},
    "envelope": {
        "statement": base64.b64encode(json.dumps(stmt).encode()).decode(),
        "signature": "",
    },
}
open(dist_file + ".publish.attestation", "w").write(json.dumps(doc))
PY
}

W="roamr_mcp-${VERSION}-py3-none-any.whl"
S="roamr_mcp-${VERSION}.tar.gz"
sha_of() { sha256sum "${dir}/$1" | cut -d' ' -f1; }

# run_att -> sets rc
run_att() {
  rc=0
  (cd "${dir}" && WHEEL="${W}" SDIST="${S}" bash "${root}/attest.sh" > "${case}/out" 2> "${case}/err") || rc=$?
}
att_fail() {
  run_att
  if [ "${rc}" -ne 0 ] && grep -q '^FAIL:' "${case}/err"; then pass "$1 (exit ${rc})"; else fail "$1 (exit ${rc})"; fi
}

make_dist
make_att "${dir}/${W}" "${W}" "$(sha_of "${W}")"
make_att "${dir}/${S}" "${S}" "$(sha_of "${S}")"
run_att
if [ "${rc}" -eq 0 ]; then pass "valid attestations (exit 0)"; else fail "valid attestations (exit ${rc})"; cat "${case}/err"; fi

make_dist
make_att "${dir}/${W}" "${W}" "$(sha_of "${W}")"
printf 'not json{' > "${dir}/${S}.publish.attestation"
att_fail "malformed attestation JSON"

make_dist
make_att "${dir}/${W}" "${S}" "$(sha_of "${S}")"
make_att "${dir}/${S}" "${S}" "$(sha_of "${S}")"
att_fail "swapped attestation subject name"

make_dist
make_att "${dir}/${W}" "${W}" "$(printf 'x' | sha256sum | cut -d' ' -f1)"
make_att "${dir}/${S}" "${S}" "$(sha_of "${S}")"
att_fail "wrong attestation digest"

make_dist
make_att "${dir}/${W}" "${W}" "$(sha_of "${W}")"
att_fail "missing attestation file"

make_dist
make_att "${dir}/${W}" "${W}" "$(sha_of "${W}")"
: > "${dir}/${S}.publish.attestation"
att_fail "empty attestation file"

make_dist
make_att "${dir}/${W}" "evil.whl" "$(sha_of "${W}")"
make_att "${dir}/${S}" "${S}" "$(sha_of "${S}")"
att_fail "unexpected attestation subject name"

# pre-attestation guard (extracted "Reject pre-existing attestations" step)
make_dist
rc=0; (cd "${case}" && bash "${root}/preatt.sh" > /dev/null 2>&1) || rc=$?
if [ "${rc}" -eq 0 ]; then pass "guard passes on clean dist"; else fail "guard passes on clean dist (exit ${rc})"; fi
printf '{}' > "${dir}/${W}.publish.attestation"
rc=0; (cd "${case}" && bash "${root}/preatt.sh" > /dev/null 2>&1) || rc=$?
if [ "${rc}" -ne 0 ]; then pass "guard rejects pre-existing attestation (exit ${rc})"; else fail "guard rejects pre-existing attestation"; fi

# Static: CI runs this harness.
ci="${here}/../.github/workflows/ci.yml"
if grep -qE 'run: .*scripts/test_verify_release\.sh' "${ci}"; then
  pass "ci.yml runs the verify harness"
else
  fail "ci.yml does not run scripts/test_verify_release.sh"
fi

# Static: no workflow executes or ships artifact-supplied code, and no
# workflow references a .sh file. Covers build.yml (the signing consumer)
# as well as release.yml.
for pair in "build.yml:${build_wf}" "release.yml:${release_wf}"; do
  name="${pair%%:*}"; file="${pair#*:}"
  if grep -nE 'bash dist/|sh dist/|\./dist/|source dist/|chmod \+x dist/|cp scripts/[^ ]*\.sh dist' "${file}"; then
    fail "${name} executes or ships artifact scripts"
  else
    pass "${name} executes no artifact code"
  fi
  if grep -nE '\.sh\b' "${file}"; then
    fail "${name} references a .sh file"
  else
    pass "${name} references no .sh file"
  fi
done

# Static: output-mapping trace, step -> job -> workflow_call -> caller.
# build.yml: the three steps produce their outputs...
grep_link "build.yml: step 'Read version' emits value output" 'echo "value=${version}" >> "$GITHUB_OUTPUT"' "${build_wf}"
grep_link "build.yml: step 'Skip if tag exists' emits eligible=true branch" 'echo "eligible=true" >> "$GITHUB_OUTPUT"' "${build_wf}"
grep_link "build.yml: step 'Skip if tag exists' emits eligible=false branch" 'echo "eligible=false" >> "$GITHUB_OUTPUT"' "${build_wf}"
grep_link "build.yml: step 'Compute manifest digest' emits value output" 'echo "value=${digest}" >> "$GITHUB_OUTPUT"' "${build_wf}"
# ...job build exposes them as outputs...
grep_link "build.yml: job build output version <- steps.version.outputs.value" 'version: ${{ steps.version.outputs.value }}' "${build_wf}"
grep_link "build.yml: job build output manifest-digest <- steps.manifest.outputs.value" 'manifest-digest: ${{ steps.manifest.outputs.value }}' "${build_wf}"
grep_link "build.yml: job build output eligible <- steps.tag.outputs.eligible" 'eligible: ${{ steps.tag.outputs.eligible }}' "${build_wf}"
# ...and workflow_call re-exports them to the caller.
wc_out="$(wc_pairs "${build_wf}")"
for out_name in version manifest-digest eligible; do
  needle="$(printf '%s\t${{ jobs.build.outputs.%s }}' "${out_name}" "${out_name}")"
  text_check "build.yml: workflow_call output ${out_name} <- jobs.build.outputs.${out_name}" "${needle}" "${wc_out}"
done

# release.yml: the thin build caller pulls in build.yml...
grep_link "release.yml: thin build caller uses build.yml" 'uses: ./.github/workflows/build.yml' "${release_wf}"
# ...and stays gated on main. The release job carries the same `if:` string,
# so the gate check is scoped to the build job's own block, which cannot be
# satisfied by the release job's copy.
job_block "${release_wf}" build > "${root}/build_caller.yml"
grep_link "release.yml: build caller job uses build.yml" 'uses: ./.github/workflows/build.yml' "${root}/build_caller.yml"
grep_link "release.yml: build caller gated on main ref" "if: github.ref == 'refs/heads/main'" "${root}/build_caller.yml"
# ...the release job consumes build outputs...
grep_link "release.yml: release job env VERSION <- needs.build.outputs.version" 'VERSION: ${{ needs.build.outputs.version }}' "${release_wf}"
grep_link "release.yml: verify step env MANIFEST_DIGEST <- needs.build.outputs.manifest-digest" 'MANIFEST_DIGEST: ${{ needs.build.outputs.manifest-digest }}' "${release_wf}"
grep_link "release.yml: 'Record publish result' env ELIGIBLE <- needs.build.outputs.eligible" 'ELIGIBLE: ${{ needs.build.outputs.eligible }}' "${release_wf}"
step_body "${release_wf}" "Record publish result" > "${root}/record_step.yml"
grep_link "release.yml: 'Record publish result' env PUBLISHED <- steps.publish.outcome" 'PUBLISHED: ${{ steps.publish.outcome }}' "${root}/record_step.yml"
step_body "${release_wf}" "Publish release" > "${root}/publish_step.yml"
grep_link "release.yml: 'Publish release' step has id: publish" 'id: publish' "${root}/publish_step.yml"
# ...forwards version and manifest-digest to its caller...
grep_link "release.yml: release output version <- needs.build.outputs.version" 'version: ${{ needs.build.outputs.version }}' "${release_wf}"
grep_link "release.yml: release output manifest-digest <- needs.build.outputs.manifest-digest" 'manifest-digest: ${{ needs.build.outputs.manifest-digest }}' "${release_wf}"
# ...and the pypi job reads them back through needs.release...
grep_link "release.yml: pypi job needs release" 'needs: release' "${release_wf}"
grep_link "release.yml: pypi verify env VERSION <- needs.release.outputs.version" 'VERSION: ${{ needs.release.outputs.version }}' "${release_wf}"
grep_link "release.yml: pypi verify env MANIFEST_DIGEST <- needs.release.outputs.manifest-digest" 'MANIFEST_DIGEST: ${{ needs.release.outputs.manifest-digest }}' "${release_wf}"

# Static: decision-7 control flow. Existing tag -> eligible=false -> all
# build/release work gated, pypi gated on published.
step_gated() { # file, step-name, desc
  body="$(step_body "$1" "$2")"
  if grep -qF "eligible == 'true'" <<<"${body}"; then
    pass "$3"
  else
    fail "$3 (step '$2' in ${1##*/} carries no eligible == 'true' gate)"
  fi
}
step_gated "${build_wf}" "Build distributions" "build.yml: 'Build distributions' gated on eligible"
step_gated "${build_wf}" "Prepare reports directory" "build.yml: 'Prepare reports directory' gated on eligible"
step_gated "${build_wf}" "Export locked runtime requirements" "build.yml: 'Export locked runtime requirements' gated on eligible"
step_gated "${build_wf}" "Generate SBOM" "build.yml: 'Generate SBOM' gated on eligible"
step_gated "${build_wf}" "Generate checksums" "build.yml: 'Generate checksums' gated on eligible"
step_gated "${build_wf}" "Compute manifest digest" "build.yml: 'Compute manifest digest' gated on eligible"
step_gated "${build_wf}" "Upload release artifact" "build.yml: 'Upload release artifact' gated on eligible"
grep_link "build.yml: attest job gated on needs.build.outputs.eligible" "if: needs.build.outputs.eligible == 'true'" "${build_wf}"
step_gated "${release_wf}" "Verify artifact" "release.yml: 'Verify artifact' gated on eligible"
step_gated "${release_wf}" "Check gh attestation support" "release.yml: 'Check gh attestation support' gated on eligible"
step_gated "${release_wf}" "Verify GitHub attestation (wheel)" "release.yml: 'Verify GitHub attestation (wheel)' gated on eligible"
step_gated "${release_wf}" "Verify GitHub attestation (sdist)" "release.yml: 'Verify GitHub attestation (sdist)' gated on eligible"
step_gated "${release_wf}" "Verify GitHub attestation (SBOM)" "release.yml: 'Verify GitHub attestation (SBOM)' gated on eligible"
step_gated "${release_wf}" "Create draft GitHub release" "release.yml: 'Create draft GitHub release' gated on eligible"
step_gated "${release_wf}" "Publish release" "release.yml: 'Publish release' gated on eligible"
grep_link "release.yml: pypi job gated on needs.release.outputs.published == 'true'" "needs.release.outputs.published == 'true'" "${release_wf}"

# Static: the pypi job's setup-uv step pins its uv download. Scoped to the
# pypi job block so a setup-uv step in another job cannot satisfy the guard.
job_block "${release_wf}" pypi > "${root}/pypi_job.yml"
step_body "${root}/pypi_job.yml" "Set up uv and Python" > "${root}/setup_uv_step.yml"
if grep -qE '^[[:space:]]*require-checksums:[[:space:]]*true[[:space:]]*$' "${root}/setup_uv_step.yml"; then
  pass "pypi setup-uv: require-checksums enabled"
else
  fail "pypi setup-uv: require-checksums enabled"
fi
if grep -qE '^[[:space:]]*checksum:[[:space:]]*"[0-9a-f]{64}"[[:space:]]*$' "${root}/setup_uv_step.yml"; then
  pass "pypi setup-uv: explicit 64-hex checksum present"
else
  fail "pypi setup-uv: explicit 64-hex checksum present"
fi
if grep -qE '^[[:space:]]*checksum:[[:space:]]*"f5721ccf97321af0b405ca7d615a830a332848e3dfb293bcd93e95c829ab37a9"[[:space:]]*$' "${root}/setup_uv_step.yml"; then
  pass "pypi setup-uv: checksum matches known-good uv 0.13.13 pin"
else
  fail "pypi setup-uv: checksum matches known-good uv 0.13.13 pin"
fi

# Static: the S2 publish guard, scoped to the pypi job block above. Every
# check here works on whole-line exact or fixed matches, so a commented-out
# or reindented copy of a line can never satisfy them.
#
# One genuine 'Publish to PyPI' step: exactly one active step item carries
# this name inside the pypi job, so a decoy in another job or a duplicate
# cannot satisfy (or shadow) the publish checks.
publish_step_lines="$(grep -cxF '      - name: Publish to PyPI' "${root}/pypi_job.yml" || true)"
if [ "${publish_step_lines}" -eq 1 ]; then
  pass "pypi: exactly one 'Publish to PyPI' step"
else
  fail "pypi: exactly one 'Publish to PyPI' step (found ${publish_step_lines})"
fi

# The publish command, bounded to the actual Publish step: the step must
# carry exactly one active run field and that run must be exactly the
# trusted-publishing uv publish invocation listing both distributions with
# their attestation sidecars. A job-wide line count alone is not enough:
# the same line living in another step of the job must not satisfy the
# guard (regression: command moved to a decoy step). Whole-line fixed-
# string matching means a commented line, an extra path, a dropped sidecar
# or a block-scalar rewrite all fail; the job-wide active 'uv publish'
# tally rejects a second publish command anywhere else in the job.
#
# Arbiter round-1 finding 1: the exact match above sees only the first
# physical line, so a multi-line publish scalar — a YAML block scalar
# ('run: |' or 'run: >') or a plain-scalar continuation line indented past
# the key — can append to the logical command undetected. No YAML library
# is available offline, so instead of emulating the parser the guard
# rejects both forms explicitly: the run field must not start with a
# block-scalar indicator, and nothing but blank or comment lines may follow
# the run line in the step. With both rejected, the one exact run line is
# the full logical command, which is what the fixed-string match compares.
publish_run='        run: uv publish --trusted-publishing always "dist/${WHEEL}" "dist/${WHEEL}.publish.attestation" "dist/${SDIST}" "dist/${SDIST}.publish.attestation"'
step_body "${root}/pypi_job.yml" "Publish to PyPI" > "${root}/publish_step_s2.yml"
publish_step_runs="$(awk '!/^[[:space:]]*#/ && /^ {8}run:/ { n++ } END { print n + 0 }' "${root}/publish_step_s2.yml")"
publish_step_exact="$(grep -cxF -- "${publish_run}" "${root}/publish_step_s2.yml" || true)"
publish_step_block="$(awk '!/^[[:space:]]*#/ && /^ {8}run:[[:space:]]*[|>]/ { n++ } END { print n + 0 }' "${root}/publish_step_s2.yml")"
publish_step_tail="$(awk '
  !seen && !/^[[:space:]]*#/ && /^ {8}run:/ { seen = 1; next }
  seen {
    line = $0
    sub(/^[[:space:]]+/, "", line)
    if (line == "" || substr(line, 1, 1) == "#") next
    print
  }
' "${root}/publish_step_s2.yml" | wc -l)"
uv_publish_lines="$(awk '!/^[[:space:]]*#/ && index($0, "uv publish") { n++ } END { print n + 0 }' "${root}/pypi_job.yml")"
if [ "${publish_step_runs}" -eq 1 ] && [ "${publish_step_exact}" -eq 1 ] \
  && [ "${publish_step_block}" -eq 0 ] && [ "${publish_step_tail}" -eq 0 ] \
  && [ "${uv_publish_lines}" -eq 1 ]; then
  pass "pypi: 'Publish to PyPI' runs the exact single active uv publish command with both attestation sidecars"
else
  fail "pypi: 'Publish to PyPI' runs the exact single active uv publish command with both attestation sidecars (run fields in step: ${publish_step_runs}, exact run lines in step: ${publish_step_exact}, block-scalar run lines in step: ${publish_step_block}, non-blank non-comment lines after the run line: ${publish_step_tail}, active uv publish lines in job: ${uv_publish_lines})"
fi

# The validator itself: exactly one 'Validate attestations' step in the
# job, carrying exactly one active run field, the inline stdlib python
# invocation, and the dist working directory, on exact whole lines.
# extract() above is bounded on the same step items, so the runtime
# attestation fixture executes this exact step and nothing else.
validate_step_lines="$(grep -cxF '      - name: Validate attestations' "${root}/pypi_job.yml" || true)"
if [ "${validate_step_lines}" -eq 1 ]; then
  pass "pypi: exactly one 'Validate attestations' step"
else
  fail "pypi: exactly one 'Validate attestations' step (found ${validate_step_lines})"
fi
step_body "${root}/pypi_job.yml" "Validate attestations" > "${root}/validate_step_s2.yml"
validate_step_runs="$(awk '!/^[[:space:]]*#/ && /^ {8}run:/ { n++ } END { print n + 0 }' "${root}/validate_step_s2.yml")"
if [ "${validate_step_runs}" -eq 1 ] \
  && grep -qxF '        working-directory: dist' "${root}/validate_step_s2.yml" \
  && grep -qxF "          python3 - <<'PY'" "${root}/validate_step_s2.yml"; then
  pass "pypi: 'Validate attestations' runs the pinned inline validator in dist"
else
  fail "pypi: 'Validate attestations' runs the pinned inline validator in dist (run fields in step: ${validate_step_runs})"
fi

# The publish inputs trace to the verified files: both the validation and
# the publish step bind WHEEL/SDIST to the 'Verify release artifact' step's
# outputs (id: verify inside this job), on exact whole lines.
step_body "${root}/pypi_job.yml" "Verify release artifact" > "${root}/pypi_verify_step.yml"
if grep -qxF '        id: verify' "${root}/pypi_verify_step.yml"; then
  pass "pypi: 'Verify release artifact' step has id: verify"
else
  fail "pypi: 'Verify release artifact' step has id: verify"
fi
for pair in "Validate attestations:${root}/pypi_job.yml" "Publish to PyPI:${root}/pypi_job.yml"; do
  label="${pair%%:*}"; file="${pair#*:}"
  step_body "${file}" "${label}" > "${root}/s2_step.yml"
  bindings_ok=1
  for needle in '          WHEEL: ${{ steps.verify.outputs.wheel }}' '          SDIST: ${{ steps.verify.outputs.sdist }}'; do
    if ! grep -qxF -- "${needle}" "${root}/s2_step.yml"; then
      fail "pypi: '${label}' binds WHEEL/SDIST to steps.verify outputs (missing: '${needle}')"; bindings_ok=0
    fi
  done
  if [ "${bindings_ok}" -eq 1 ]; then
    pass "pypi: '${label}' binds WHEEL/SDIST to steps.verify outputs"
  fi
done

# Step order: 'Validate attestations' must be the step item immediately
# before 'Publish to PyPI'. Every item is counted, nameless ones included
# (step_names prints "<anonymous>"), so an inserted anonymous step between
# validation and publish breaks the adjacency instead of hiding behind it.
step_names "${root}/pypi_job.yml" > "${root}/pypi_step_names"
if awk '
  prev == "Validate attestations" && $0 == "Publish to PyPI" { ok = 1 }
  { prev = $0 }
  END { exit ok ? 0 : 1 }
' "${root}/pypi_step_names"; then
  pass "pypi: 'Validate attestations' is the step immediately before 'Publish to PyPI'"
else
  fail "pypi: 'Validate attestations' is the step immediately before 'Publish to PyPI' (step order: $(tr '\n' ' ' < "${root}/pypi_step_names"))"
fi

# No failure bypass: no step of the pypi job carries a step-level 'if:'
# (8-space step-key indent, or as a step item's first key after '- '), and
# no 'continue-on-error:' anywhere in the job, in either position. A step
# written '- if: always()' or '- continue-on-error: true' as its first key
# is caught by the same counts. Arbiter round-1 finding 2: YAML accepts
# quoted keys and whitespace around the colon, so '"continue-on-error":
# true' and 'continue-on-error : true' are the same bypass; the patterns
# below allow one optional quote layer on each side of the key and optional
# whitespace before the colon (sq passes the single-quote character, which
# cannot be written literally inside this single-quoted awk program). The
# job-level gate on the job's own 'if:' is the intended control and stays
# allowed. Comment lines are inert and ignored.
bypass_lines="$(awk -v sq="'" '
  BEGIN { qc = "[" sq "\"]" }
  /^[[:space:]]*#/ { next }
  {
    if (match($0, "^ {8}" qc "?if" qc "?" "[[:space:]]*:") \
        || match($0, "^ {6}-[[:space:]]+" qc "?if" qc "?" "[[:space:]]*:") \
        || match($0, "^[[:space:]]+" qc "?continue-on-error" qc "?" "[[:space:]]*:") \
        || match($0, "^ {6}-[[:space:]]+" qc "?continue-on-error" qc "?" "[[:space:]]*:")) {
      n++
    }
  }
  END { print n + 0 }
' "${root}/pypi_job.yml")"
if [ "${bypass_lines}" -eq 0 ]; then
  pass "pypi: no failure bypass (step-level if or continue-on-error) in the pypi job"
else
  fail "pypi: no failure bypass (step-level if or continue-on-error) in the pypi job (${bypass_lines} bypass line(s))"
fi

# Static: a job without actions/checkout has no repository context for gh,
# so every gh release call in it must name the repo explicitly with
# --repo "${GITHUB_REPOSITORY}". Jobs are split on 2-space-indented job
# headings under "jobs:"; backslash continuations are joined before each
# gh release invocation is checked. Inline python3 stdlib only (the yaml
# package is not available and not needed).
gh_release_repo_scan() { # label, file
  local violations
  if violations="$(python3 - "$2" "$1" <<'PY'
import re
import sys

path, label = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as fh:
    lines = fh.read().splitlines()

# Split into jobs: 2-space-indented "  <job>:" headings under "jobs:".
jobs = {}
order = []
in_jobs = False
cur = None
for line in lines:
    if line == "jobs:":
        in_jobs = True
        continue
    if not in_jobs:
        continue
    if line and not line.startswith(" "):
        in_jobs = False
        cur = None
    m = re.match(r"^  ([A-Za-z0-9_-]+):(\s*(#.*)?)?$", line)
    if m:
        cur = m.group(1)
        jobs[cur] = []
        order.append(cur)
    elif cur is not None:
        jobs[cur].append(line)

checkout = re.compile(r"uses:\s*actions/checkout\b")
call = re.compile(r"\bgh\s+release\b")
repo_flag = '--repo "${GITHUB_REPOSITORY}"'

problems = []
for name in order:
    block = [l for l in jobs[name] if not l.strip().startswith("#")]
    if any(checkout.search(l) for l in block):
        continue
    # Join backslash continuations into logical commands, then check each
    # gh release invocation for the explicit repo flag.
    joined = []
    buf = ""
    for raw in block:
        line = raw.strip()
        if not line:
            continue
        buf = (buf + " " + line) if buf else line
        if buf.endswith("\\"):
            buf = buf[:-1]
            continue
        joined.append(buf)
        buf = ""
    if buf:
        joined.append(buf)
    for cmd in joined:
        if call.search(cmd) and repo_flag not in cmd:
            problems.append("%s job '%s': %s" % (label, name, cmd))

if problems:
    print("\n".join(problems))
    sys.exit(1)
PY
)"
  then
    pass "$1: gh release calls in checkout-free jobs pass --repo"
  else
    fail "$1: gh release call in a checkout-free job lacks --repo \"\${GITHUB_REPOSITORY}\""
    printf '%s\n' "${violations}"
  fi
}
gh_release_repo_scan "release.yml" "${release_wf}"
gh_release_repo_scan "build.yml" "${build_wf}"

# The tag-existence step derives eligibility from the tag, and the publish
# result records published=true only for an eligible build whose publish
# step succeeded; every other combination fails closed to false.
tag_body="$(extract "${build_wf}" "Skip if tag exists")"
text_check "build.yml: 'Skip if tag exists' tests the tag ref" 'grep -qx "refs/tags/v${VERSION}"' "${tag_body}"
text_check "build.yml: 'Skip if tag exists' writes eligible=false when tag exists" 'echo "eligible=false" >> "$GITHUB_OUTPUT"' "${tag_body}"
text_check "build.yml: 'Skip if tag exists' writes eligible=true when tag absent" 'echo "eligible=true" >> "$GITHUB_OUTPUT"' "${tag_body}"
extract "${release_wf}" "Record publish result" > "${root}/record.sh"
if [ "$(wc -l < "${root}/record.sh")" -lt 4 ] || ! grep -q 'GITHUB_OUTPUT' "${root}/record.sh"; then
  echo "FAIL: could not extract 'Record publish result' from release.yml"
  exit 1
fi
record_body="$(cat "${root}/record.sh")"
text_check "release.yml: 'Record publish result' requires ELIGIBLE=true and PUBLISHED=success" 'if [ "${ELIGIBLE}" = "true" ] && [ "${PUBLISHED}" = "success" ]; then' "${record_body}"
text_check "release.yml: 'Record publish result' writes value=true when eligible and published" 'echo "value=true" >> "$GITHUB_OUTPUT"' "${record_body}"
text_check "release.yml: 'Record publish result' writes value=false otherwise" 'echo "value=false" >> "$GITHUB_OUTPUT"' "${record_body}"

# Runtime: the extracted "Record publish result" step, executed with
# ELIGIBLE/PUBLISHED set and GITHUB_OUTPUT pointing at a temp file, must
# emit value=true only for the eligible + successful pair and value=false
# for every other combination (round-1 finding 2: fail closed).
record_case() { # eligible, published, want
  rc=0
  : > "${root}/record_out"
  ELIGIBLE="$1" PUBLISHED="$2" GITHUB_OUTPUT="${root}/record_out" \
    bash "${root}/record.sh" > "${root}/record_run_out" 2> "${root}/record_run_err" || rc=$?
  if [ "${rc}" -eq 0 ] && [ "$(cat "${root}/record_out")" = "$3" ]; then
    pass "record publish result: ELIGIBLE='${1}' PUBLISHED='${2}' -> $3"
  else
    fail "record publish result: ELIGIBLE='${1}' PUBLISHED='${2}' -> got '$(cat "${root}/record_out")' want $3 (exit ${rc})"
  fi
}
record_case true success 'value=true'
record_case true skipped 'value=false'
record_case false success 'value=false'
record_case '' success 'value=false'
record_case garbage success 'value=false'

# Failed signing: the release job needs the (attest-gated) build caller, so
# a signing failure fails `build` and blocks release; pypi needs release.
grep_link "release.yml: release job needs [checks, build] so attest failure blocks release" 'needs: [checks, build]' "${release_wf}"

if [ "${fails}" -ne 0 ]; then
  echo "${fails} check(s) failed"
  exit 1
fi
echo "all cases passed"
