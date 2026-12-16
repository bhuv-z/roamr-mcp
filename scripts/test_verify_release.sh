#!/usr/bin/env bash
# Offline tests for the inline verification step of the `pypi` job in
# .github/workflows/release.yml. The step's `run:` block (id: verify) is
# extracted and executed as-is, so the production logic is what is tested.
# No network. Temp files only under ${TMPDIR:-/tmp}.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
wf="${here}/../.github/workflows/release.yml"
root="$(mktemp -d "${TMPDIR:-/tmp}/verify-release-test.XXXXXX")"
trap 'rm -rf "${root}"' EXIT

VERSION="1.2.3"
fails=0

# Extract the run block of the step with the given name.
extract() {
  awk -v want="      - name: $1" '
    $0 == want { instep = 1; next }
    instep && /^      - name:/ { exit }
    instep && /^        run: \|$/ { inrun = 1; next }
    inrun { sub(/^          /, ""); print }
  ' "${wf}"
}
{ echo 'set -euo pipefail'; extract "Verify release artifact"; } > "${root}/step.sh"
if [ "$(wc -l < "${root}/step.sh")" -lt 10 ] || ! grep -q 'sha256sum --check --strict' "${root}/step.sh"; then
  echo "FAIL: could not extract verify step from release.yml"
  exit 1
fi
extract "Validate attestations" > "${root}/attest.sh"
if [ "$(wc -l < "${root}/attest.sh")" -lt 10 ] || ! grep -q 'hashlib' "${root}/attest.sh"; then
  echo "FAIL: could not extract attestation step from release.yml"
  exit 1
fi
extract "Reject pre-existing attestations" > "${root}/preatt.sh"
if ! grep -q 'publish.attestation' "${root}/preatt.sh"; then
  echo "FAIL: could not extract pre-attestation guard from release.yml"
  exit 1
fi

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; fails=$((fails + 1)); }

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

# (Re)build SHA256SUMS the way the release job does, and its digest.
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
    bash "${root}/step.sh" > "${case}/out" 2> "${case}/err") || rc=$?
}

expect_fail() {
  run_step
  if [ "${rc}" -ne 0 ] && [ ! -s "${case}/gh_out" ]; then pass "$1 (exit ${rc})"; else fail "$1 (exit ${rc}, output written: $(cat "${case}/gh_out"))"; fi
}

# 1 success
make_dist
run_step
want="wheel=roamr_mcp-${VERSION}-py3-none-any.whl
sdist=roamr_mcp-${VERSION}.tar.gz"
if [ "${rc}" -eq 0 ] && [ "$(cat "${case}/gh_out")" = "${want}" ]; then pass "success (exit 0)"; else fail "success (exit ${rc})"; cat "${case}/err"; fi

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
    pass "unsafe entry ${bad} rejected by name check, path not read"
  else
    fail "unsafe entry ${bad} not rejected by name check"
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

# 10 attestation validation (extracted "Validate attestations" step).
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

# Static: release.yml never executes code from the downloaded artifact, and
# the uploaded artifact ships no scripts.
if grep -nE 'bash dist/|sh dist/|\./dist/|source dist/|chmod \+x dist/|cp scripts/[^ ]*\.sh dist' "${wf}"; then
  fail "release.yml executes or ships artifact scripts"
else
  pass "release.yml executes no artifact code"
fi
if grep -nE '\.sh\b' "${wf}"; then
  fail "release.yml references a .sh file"
else
  pass "release.yml references no .sh file"
fi

if [ "${fails}" -ne 0 ]; then
  echo "${fails} check(s) failed"
  exit 1
fi
echo "all cases passed"
