#!/usr/bin/env bash
# Deploy the oan-helm chart charts/oan-nidp-integration to dev or staging: the Jenkinsfile's deploy stages, run in a
# checkout of this repository. Usage: ci/deploy.sh dev|staging
#
# Values: oan-helm environments/<env>/values/oan-nidp-integration.yaml, read from OAN_HELM_REF. Staging also gets
# --reset-values and --atomic, as oan-helm delivers staging: git alone describes the release, and a failed upgrade
# rolls back and fails the build.
#
# Only namespace HELM_NAMESPACE (farmer-services) is read or changed: the Secret, then the release.
#
# Env (from the Jenkinsfile): KUBECONFIG (the environment's deployer, ServiceAccount farmer/farmer-ci), HELM_RELEASE,
# HELM_NAMESPACE, APP_SECRET, OAN_HELM_REPO, OAN_HELM_REF, HELM_CHART, ECR_REGISTRY, ECR_REPOSITORY, IMAGE_TAG and
# IMAGE_DIGEST (dev: the image just published; staging: the one develop published from the same source tree).
set -euo pipefail
target=${1:-}
case "$target" in
  dev) upgrade_flags=() ;;
  staging) upgrade_flags=(--reset-values --atomic) ;;
  *) echo "usage: ci/deploy.sh dev|staging" >&2; exit 2 ;;
esac
for name in KUBECONFIG HELM_RELEASE HELM_NAMESPACE APP_SECRET OAN_HELM_REPO OAN_HELM_REF HELM_CHART \
            ECR_REGISTRY ECR_REPOSITORY IMAGE_TAG IMAGE_DIGEST; do
  if [ -z "${!name:-}" ]; then echo "$name is not set" >&2; exit 1; fi
done
if ! [[ "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "IMAGE_DIGEST is not a sha256 digest: '$IMAGE_DIGEST'" >&2
  exit 1
fi
values="environments/$target/values/oan-nidp-integration.yaml"

# farmer-ci may not read namespaces at cluster scope, so it looks for the Secret inside the namespace instead
# (dev: made by oan-pula-integration's ci/k8s/farmer-services-deploy-rbac.yaml; staging: oan-helm
# environments/staging/rbac/farmer-services-deployer-rbac.yaml).
if ! found=$(kubectl get secret "$APP_SECRET" -n "$HELM_NAMESPACE" -o name 2>&1); then
  case "$found" in
    *NotFound*)
      # A first deploy: a starter Secret with what CI can make itself, the service's own database password. The
      # pod starts with every registry job off; an administrator adds the registry and NIDP keys
      # (docs/CI_AND_DEPLOYMENT.md) and keeps this value. No value reaches the log.
      echo "Secret $APP_SECRET not found: creating a starter one (registry and NIDP keys are added by an administrator)"
      dir=$(mktemp -d)
      trap 'rm -rf "$dir"' EXIT
      head -c 24 /dev/urandom | od -An -tx1 | tr -d '[:space:]' > "$dir/POSTGRES_PASSWORD"
      kubectl create secret generic "$APP_SECRET" -n "$HELM_NAMESPACE" --from-file="$dir/POSTGRES_PASSWORD"
      ;;
    *)
      echo "$found" >&2
      echo "Cannot read Secret $APP_SECRET in namespace $HELM_NAMESPACE: the namespace or the deployer's access to it is missing, see docs/CI_AND_DEPLOYMENT.md" >&2
      exit 1
      ;;
  esac
fi

oan_helm="${WORKSPACE:-$PWD}/.oan-helm"
rm -rf "$oan_helm"
git clone --quiet --depth 1 --branch "$OAN_HELM_REF" "$OAN_HELM_REPO" "$oan_helm"
echo "oan-helm $OAN_HELM_REF at $(git -C "$oan_helm" rev-parse --short HEAD)"
if [ ! -f "$oan_helm/$HELM_CHART/Chart.yaml" ] || [ ! -f "$oan_helm/$values" ]; then
  echo "oan-helm $OAN_HELM_REF has no $HELM_CHART or $values yet: merge the oan-helm change first" >&2
  exit 1
fi
echo "deploying $ECR_REPOSITORY:$IMAGE_TAG ($IMAGE_DIGEST) to $target"
helm upgrade --install "$HELM_RELEASE" "$oan_helm/$HELM_CHART" \
  --namespace "$HELM_NAMESPACE" \
  -f "$oan_helm/$values" \
  --set image.repository="$ECR_REGISTRY/$ECR_REPOSITORY" \
  --set image.tag="$IMAGE_TAG" \
  --set image.digest="$IMAGE_DIGEST" \
  ${upgrade_flags[@]+"${upgrade_flags[@]}"} \
  --wait --timeout 10m
kubectl get pods -n "$HELM_NAMESPACE" -l app.kubernetes.io/instance="$HELM_RELEASE" -o wide
