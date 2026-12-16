#!/bin/bash
set -euo pipefail
source_tree=/mnt/amc-data/Speech-annotator-
release=/opt/annotation-frontend/releases/20261201-recovery-f1071e6
if [ -f "$release/release-info.txt" ]; then
  printf 'Refusing to overwrite a completed release; choose a new release directory.\n' >&2
  exit 1
fi
printf 'Copying deployed frontend source to local storage\n'
mkdir -p "$release/apps/frontend" "$release/packages/shared-types"
rsync -a --exclude=node_modules --exclude=.next --exclude='.env*' --exclude=frontend.log "$source_tree/apps/frontend/" "$release/apps/frontend/"
rsync -a "$source_tree/packages/shared-types/" "$release/packages/shared-types/"
cp "$source_tree/package.json" "$release/package.json"
printf 'Copying existing installed dependency versions\n'
rsync -a "$source_tree/apps/frontend/node_modules/" "$release/apps/frontend/node_modules/"
cd "$release/apps/frontend"
printf 'Building production frontend on local storage\n'
export NEXT_PUBLIC_API_URL=https://annotation.outcomes.ai/api/v1
export NEXT_TELEMETRY_DISABLED=1
export NODE_OPTIONS=--max-old-space-size=3072
export NODE_ENV=production
npm run build
printf 'Preparing standalone runtime assets\n'
cp -a .next/static .next/standalone/apps/frontend/.next/static
if [ -d public ]; then cp -a public .next/standalone/apps/frontend/public; fi
sha256sum package-lock.json > "$release/package-lock.sha256"
printf 'source_commit=f1071e69d2e7e306a38aad01d77eef1727121e3f\nsource=/mnt/amc-data/Speech-annotator-\napi_url=https://annotation.outcomes.ai/api/v1\n' > "$release/release-info.txt"
printf 'BUILD_COMPLETE\n'
