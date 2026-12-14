#!/usr/bin/env bash
# Shared by CI (disposable loopback registry) and the release workflow.
set -euo pipefail
flags=()
case "${1:-}" in
  local)
    TAG=v0.0.0-ci
    image=127.0.0.1:5050/test/agco
    charts=oci://127.0.0.1:5050/test/charts
    flags=(--plain-http)
    ;;
  ghcr)
    image="ghcr.io/${GITHUB_REPOSITORY,,}"
    charts="oci://ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/charts"
    ;;
  *) echo 'Expected local or ghcr' >&2; exit 2 ;;
esac
version=${TAG#v}
revision=$(git rev-parse HEAD)
out=$(mktemp -d)
docker buildx build --platform linux/amd64 --push --metadata-file "$out/image.json" \
  --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
  --label "org.opencontainers.image.revision=$revision" --label "org.opencontainers.image.version=$version" \
  --build-arg VERSION="$TAG" --build-arg REVISION="$revision" --tag "$image:$version" .
digest=$(jq -er '."containerimage.digest"' "$out/image.json")
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
ref="$image@$digest"
docker pull "$ref"
test "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.licenses" }}' "$ref")" = MIT
run=(docker run --rm --read-only --cap-drop ALL --network none "$ref")
test "$("${run[@]}" --version)" = "agco $TAG $revision"
"${run[@]}" --profile --sku Standard_ND96asr_v4 | jq -e '.Family == "ndv4" and (.Pairs | length == 0)'
echo "Image: $ref" >> "$GITHUB_STEP_SUMMARY"
echo "image=$ref" >> "$GITHUB_OUTPUT"

python3 scripts/package-chart.py "$version" "$ref" "$out"
archive="azure-gpu-topology-$version.tgz"
helm push "$out/$archive" "$charts" "${flags[@]}"
mkdir "$out/fetched"
helm pull "$charts/azure-gpu-topology" --version "$version" --destination "$out/fetched" "${flags[@]}"
cmp "$out/$archive" "$out/fetched/$archive"
echo "chart=$out/fetched/$archive" >> "$GITHUB_OUTPUT"
tar -xOzf "$out/fetched/$archive" azure-gpu-topology/LICENSE | cmp LICENSE -
helm template agco "$out/fetched/$archive" --set-string 'imagePullSecrets[0].name=private-pull' |
  grep -F 'name: private-pull'
echo "Chart: $charts/azure-gpu-topology --version $version" >> "$GITHUB_STEP_SUMMARY"
