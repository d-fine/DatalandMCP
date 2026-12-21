#!/usr/bin/env bash
# Generates the Python clients of the Dataland APIs the MCP server uses (backend, users, data sourcing) from the
# public OpenAPI specs of a Dataland environment into ./clients.
#
# Runs at image build time (see Dockerfile) and for local development. Needs Java and curl.
#
#   DATALAND_BASE_URL       Dataland environment to take the specs from (default https://dataland.com). Use the
#                           same environment the server will call, otherwise the clients may not match its API.
#   OPENAPI_GENERATOR_JAR   Path of the openapi-generator-cli jar (default ./clients/openapi-generator-cli.jar);
#                           downloaded from Maven Central and checked against its SHA-256 if it does not exist.
set -euo pipefail

cd "$(dirname "$0")/.."

OPENAPI_GENERATOR_VERSION="7.7.0"
OPENAPI_GENERATOR_SHA256="3a757276c31d249a4f06a14651b1ff1f1a5cf46e110a70adcc4a6a2834f85561"

base_url="${DATALAND_BASE_URL:-https://dataland.com}"
base_url="${base_url%/}"
jar="${OPENAPI_GENERATOR_JAR:-./clients/openapi-generator-cli.jar}"
spec_dir="$(mktemp -d)"
trap 'rm -rf "$spec_dir"' EXIT

mkdir -p ./clients

if [[ ! -f "$jar" ]]; then
  echo "Downloading openapi-generator-cli ${OPENAPI_GENERATOR_VERSION}..."
  mkdir -p "$(dirname "$jar")"
  curl -fsSL --retry 3 -o "$jar.tmp" \
    "https://repo1.maven.org/maven2/org/openapitools/openapi-generator-cli/${OPENAPI_GENERATOR_VERSION}/openapi-generator-cli-${OPENAPI_GENERATOR_VERSION}.jar"
  echo "${OPENAPI_GENERATOR_SHA256}  $jar.tmp" | sha256sum -c --quiet -
  mv "$jar.tmp" "$jar"
fi

generate() { # directory below ./clients, path prefix of the service, python package name
  local name="$1" service_path="$2" package="$3"
  local spec_url="${base_url}/${service_path}/v3/api-docs/public"
  echo "Generating ${package} from ${spec_url}"
  curl -fsS --retry 3 --max-time 60 -o "${spec_dir}/${name}.json" "$spec_url"
  rm -rf "./clients/${name}"
  java -jar "$jar" generate \
    -i "${spec_dir}/${name}.json" \
    -g python \
    --additional-properties="packageName=${package}" \
    --type-mappings=date=str \
    --global-property=apiTests=false,modelTests=false,apiDocs=false,modelDocs=false \
    -o "./clients/${name}" > /dev/null
}

generate backend api dataland_backend
generate users users dataland_users
generate data-sourcing data-sourcing dataland_data_sourcing
