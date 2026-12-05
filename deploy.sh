#!/usr/bin/env bash
# Deploy (or redeploy) Raasta to Cloud Run. Usage: PROJECT=your-project-id ./deploy.sh
# One-time setup (APIs and the two service accounts) is in README.md.
set -euo pipefail
: "${PROJECT:?set PROJECT=your-project-id}"
REGION=${REGION:-asia-south1}

# Reuse the live service's access token on redeploys, so links already shared keep working.
TOKEN=${ACCESS_TOKEN:-$(gcloud run services describe raasta --project "$PROJECT" --region "$REGION" --format=json 2>/dev/null |
  python3 -c 'import json, sys; env = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"][0]["env"]; print(next(e["value"] for e in env if e["name"] == "ACCESS_TOKEN"))' 2>/dev/null ||
  python3 -c 'import secrets; print(secrets.token_urlsafe(16))')}

gcloud run deploy raasta --source . --project "$PROJECT" --region "$REGION" \
  --build-service-account "projects/$PROJECT/serviceAccounts/raasta-build@$PROJECT.iam.gserviceaccount.com" \
  --service-account "raasta-run@$PROJECT.iam.gserviceaccount.com" --allow-unauthenticated \
  --timeout=3600 --max-instances=1 --min-instances=1 --session-affinity --quiet \
  --set-env-vars "GOOGLE_GENAI_USE_VERTEXAI=True,GOOGLE_CLOUD_PROJECT=$PROJECT,GOOGLE_CLOUD_LOCATION=$REGION,LIVE_MODEL=gemini-3.8-live,ACCESS_TOKEN=$TOKEN"

echo "Access link: $(gcloud run services describe raasta --project "$PROJECT" --region "$REGION" --format 'value(status.url)')/?k=$TOKEN"
