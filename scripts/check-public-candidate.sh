#!/usr/bin/env bash
set -euo pipefail
umask 077
mode=${2:-strict}
[[ "$mode" == strict || "$mode" == --prepare ]] || exit 2

output=${1:?Indiquer le répertoire absolu de sortie à créer}
[[ "$output" == /* ]] || exit 2
scratch=$(mktemp -d)
scratch=$(cd "$scratch" && pwd -P)
test_image=suprabox-public:tests-${scratch##*.}
candidate_image=suprabox-public:candidate-${scratch##*.}
cleanup() {
    docker image rm "$test_image" "$candidate_image" >/dev/null 2>&1 || true
    rm -rf "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/source" "$scratch/cache"
revision=$(git rev-parse --verify HEAD)
git archive HEAD | tar -xpf - -C "$scratch/source"

scanner=ghcr.io/aquasecurity/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
docker pull "$scanner"
trivy() {
    if ! docker run --rm --pull never --read-only --cap-drop ALL \
        --user "$(id -u):$(id -g)" --security-opt no-new-privileges:true \
        --tmpfs /tmp:rw,noexec,nosuid,nodev \
        --mount "type=bind,source=$scratch/cache,target=/cache" \
        "$@" >"$scratch/cache/trivy.log" 2>&1; then
        echo 'Échec de Trivy. Examiner les diagnostics dans un environnement privé.' >&2
        return 1
    fi
}
common=(--cache-dir /cache --disable-telemetry --skip-version-check --no-progress)
touch "$scratch/cache/ignore"
printf '{}\n' > "$scratch/cache/secret.yaml"
policy=(--ignorefile /cache/ignore --secret-config /cache/secret.yaml)
check_secrets() {
    local count
    count=$(jq -er 'if .SchemaVersion == 2 then [.Results[]?.Secrets[]?] | length else error("Rapport invalide") end' "$1")
    printf 'Correspondances de secrets (%s) : %s\n' "$2" "$count"
    [[ "$count" == 0 ]]
}

trivy --network none \
    --mount "type=bind,source=$scratch/source,target=/source,readonly" \
    "$scanner" fs "${common[@]}" "${policy[@]}" --scanners secret \
    --format json --output /cache/source.json /source
check_secrets "$scratch/cache/source.json" sources

cd "$scratch/source"
python3 -B scripts/test_public_vex.py
python3 -B scripts/test_noble.py
python3 -B scripts/test_beta_review.py
python3 -B tests/beta_profiles.py
docker buildx build --platform linux/amd64 --target runtime \
    --build-arg DEV_FIXTURES_ONLY=0 --provenance=false --sbom=false \
    --label "org.opencontainers.image.source=https://github.com/SupraBox/suprabox" \
    --label "org.opencontainers.image.revision=$revision" \
    --tag "$candidate_image" --output "type=docker,dest=$scratch/suprabox-amd64.tar" .

trivy "$scanner" image "${common[@]}" --download-db-only
image_scan() {
    trivy --network none \
        --mount "type=bind,source=$scratch/suprabox-amd64.tar,target=/image.tar,readonly" \
        "$scanner" image "${common[@]}" --input /image.tar \
        --skip-db-update --skip-java-db-update --offline-scan "$@"
}
image_scan "${policy[@]}" --scanners vuln,secret --list-all-pkgs \
    --format json --output /cache/image.json
report=$scratch/cache/image.json
check_secrets "$report" image
jq -e 'any(.Results[]?; .Type == "ubuntu" and ((.Packages | length) > 0))
    and any(.Results[]?; .Type == "python-pkg" and ((.Packages | length) > 0))' "$report" >/dev/null
jq -er '[
    .Results[]?.Vulnerabilities[]? | select(.Severity == "HIGH" or .Severity == "CRITICAL")
] | if length == 0 then "Aucun avis HIGH ou CRITICAL"
    else group_by([.Severity, ((.FixedVersion // "") != "")])[]
    | "\(length) avis \(.[0].Severity), \(if ((.[0].FixedVersion // "") != "") then "correctif disponible" else "correctif non indiqué" end)"
    end' "$report"
curl --fail --silent --show-error --max-time 60 --retry 2 \
    https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json \
    -o "$scratch/cache/kev.json"
review="$output.review"
set -- "$scratch/cache" "$scratch/suprabox-amd64.tar" "$review"
if [[ "$mode" == --prepare ]]; then set -- --prepare "$@"; fi
status=0
python3 -I scripts/public_vex.py "$@" || status=$?
if [[ "$mode" == --prepare ]]; then
    # Preparation only. Never copy a blocked candidate to the distribution path.
    [[ "$status" == 2 ]] || exit 1
    jq -e '.prepare == true and .distributable == false and .blocked == [] and
        (.pending == [] or (.approval_request.sha256 | test("^[a-f0-9]{64}$")))' "$output.review/decision.json" >/dev/null
else
    [[ "$status" == 0 ]] || exit "$status"
    jq -e '.distributable == true and .blocked == [] and .pending == []' "$output.review/decision.json" >/dev/null
fi

docker build --platform linux/amd64 --target tests --tag "$test_image" .
docker run --rm --pull never --network none --cap-drop ALL \
    --security-opt no-new-privileges:true "$test_image"
sh tests/state.sh "$test_image"

docker image load --input "$scratch/suprabox-amd64.tar"
docker run --rm -i --pull never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true "$candidate_image" python -B - < tests/noble_runtime.py
python3 -B tests/beta_profiles.py --smoke "$candidate_image"
docker run --rm --pull never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true "$candidate_image" python -c '
from pathlib import Path
import json
import os

assert os.geteuid() == 1000
assert not Path("/app/.fixtures-only").exists()
manifest = json.loads(Path("static/app.webmanifest").read_text())
assert all(Path(icon["src"].lstrip("/")).is_file() for icon in manifest["icons"])
assert Path("static/icon-180.png").is_file()
assert Path("static/install.js").is_file()
'

image_scan --format spdx-json --output /cache/suprabox.spdx.json
jq -e '(.spdxVersion | startswith("SPDX-")) and ((.packages | length) > 0)' \
    "$scratch/cache/suprabox.spdx.json" >/dev/null
if [[ "$mode" == --prepare ]]; then
    output="$output.private-review"
    echo "Revue privée uniquement. Publication interdite à cette étape."
fi
mkdir "$output"
cp "$review/"*.json "$output/"
mv "$scratch/suprabox-amd64.tar" "$scratch/cache/suprabox.spdx.json" "$output/"
cp deploy/compose.*.yaml "$output/"
if [[ "$mode" == --prepare ]]; then exit 2; fi
