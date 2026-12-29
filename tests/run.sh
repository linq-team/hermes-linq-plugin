#!/bin/bash
# Runs every test inside Hermes' own Docker image: tests/run.sh [Hermes version] [part of a test's name]
# The version is a release such as 1.1.1, "minimum" (the oldest one plugin.yaml allows) or "latest".
set -euo pipefail

pinned=1.1.1 # the release that pull requests are tested on, besides the oldest one

cd "$(dirname "$0")/.."
version=${1:-$pinned}
only=${2:-}
case $version in
  pinned) version=$pinned ;;
  minimum) version=$(sed -n 's/^requires_hermes: ">=\(.*\)"$/\1/p' plugin.yaml) ;;
esac
[ "$version" = latest ] || version=v${version#v}
image=nousresearch/hermes-agent:$version
logs=$PWD/logs
rm -rf "$logs"
mkdir -p "$logs"
chmod 777 "$logs" # the container writes there as another user

echo "Hermes image: $image"
docker run --rm --user hermes --cap-drop ALL --security-opt no-new-privileges --entrypoint "" \
  -e HOME=/opt/data -e LOGS=/logs -v "$PWD:/plugin:ro" -v "$logs:/logs" -w /plugin "$image" \
  timeout 600 sh -c '
    hermes --version
    if [ -z "$1" ]; then
      # Here every unit test can run, also the ones that need Hermes.
      (unset HERMES_HOME; HERMES_REQUIRED=1 PYTHONPATH=/opt/hermes "$HERMES_PYTHON" -m unittest discover -s tests) || exit 1
    fi
    exec "$HERMES_PYTHON" tests/gateway/test_gateway.py -v ${1:+-k "$1"}
  ' sh "$only"
