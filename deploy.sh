#!/usr/bin/env bash
# Deploy the backend: push main to GitHub. GitHub Actions (.github/workflows/deploy.yml) builds the
# image, pushes it to ghcr.io/benjamin-prince/tehtek-backend and redeploys it on the VPS.
# Docker Hub (boulaz2002/tehtek-backend) is no longer used.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

echo "==> Pushing code to GitHub..."
git push origin main
echo "==> GitHub builds and deploys it: https://github.com/benjamin-prince/backend_teh_erp/actions"
if command -v gh >/dev/null; then
  sleep 5
  gh run watch "$(gh run list -b main -L1 --json databaseId -q '.[0].databaseId')" --exit-status
fi
