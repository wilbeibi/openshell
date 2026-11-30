#!/usr/bin/env bash

# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

# Keyless-sign the images and charts this run built, then require a valid
# signature on every tag it publishes. Image digests come from the build
# archives and chart digests from helm push (PUSHED_CHARTS). A tag is verified
# and never signed, so an artifact this run did not build cannot obtain a
# signature.

REGISTRY="quay.io/ai-openshell"
WORKFLOWS="https://github.com/ai-openshell/openshell/.github/workflows"

case "${RELEASE_CHANNEL}" in
  dev) identity=(--certificate-identity "${WORKFLOWS}/release-dev.yml@refs/heads/main") ;;
  stable) identity=(--certificate-identity "${WORKFLOWS}/release-publish.yml@refs/heads/main") ;;
  # cosign matches the regexp unanchored, hence ^...$ and the escaped dots.
  prerelease) identity=(--certificate-identity-regexp '^https://github\.com/ai-openshell/openshell/\.github/workflows/release-publish\.yml@refs/(heads/main|tags/v[0-9]+\.[0-9]+\.[0-9]+-pre\.[1-9][0-9]*)$') ;;
  *) echo "::error::Unknown RELEASE_CHANNEL '${RELEASE_CHANNEL}'."; exit 1 ;;
esac

# Quay can briefly return 404 for a manifest or signature it just accepted.
retry() { "$@" || { sleep 15; "$@"; } || { sleep 45; "$@"; }; }

read -ra digests <<<"${PUSHED_CHARTS}"
tags=()
for image in gateway sandbox supervisor; do
  digest="$(tar -xOf "artifacts/images/${image}.tar" index.json | jq -er '.manifests[0].digest')"
  # A kept image is another run's build. This run's digest is then not in the
  # registry and stays unsigned; the tag check requires that run's signature.
  if docker buildx imagetools inspect "${REGISTRY}/${image}@${digest}" >/dev/null 2>&1; then
    digests+=("${REGISTRY}/${image}@${digest}")
  fi
  tags+=("${REGISTRY}/${image}:${IMAGE_TAG}")
done
for version in ${CHART_VERSIONS}; do
  tags+=("${REGISTRY}/charts/openshell:${version}" "${REGISTRY}/charts/openshell-workspace:${version}")
done

for ref in "${digests[@]}"; do
  if [[ ! "${ref}" =~ ^quay\.io/ai-openshell/(gateway|sandbox|supervisor|charts/openshell(-workspace)?)@sha256:[0-9a-f]{64}$ ]]; then
    echo "::error::Refusing to sign '${ref}': not a digest in a published repository."
    exit 1
  fi
  retry cosign sign --yes "${ref}"
done

for tag in "${tags[@]}"; do
  if ! retry cosign verify "${identity[@]}" --certificate-oidc-issuer https://token.actions.githubusercontent.com "${tag}" >/dev/null; then
    echo "::error::${tag} has no valid ${RELEASE_CHANNEL} signature. Re-run the failed jobs of the run that published it; another run cannot sign it."
    exit 1
  fi
done
