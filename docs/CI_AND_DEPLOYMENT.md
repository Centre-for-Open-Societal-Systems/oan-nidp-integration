# CI and deployment

One multibranch Jenkins job reads the [`Jenkinsfile`](../Jenkinsfile), as oan-land-api-integration's and
oan-pula-integration's do. The Helm chart and the environments' values are in
[oan-helm](https://github.com/Centre-for-Open-Societal-Systems/oan-helm): `charts/oan-nidp-integration` and
`environments/<dev|staging>/values/oan-nidp-integration.yaml`.

| Branch | Test | Build | Publish to ECR | Deploy |
|---|---|---|---|---|
| `develop` (a push or a merge) | yes | yes | yes | dev |
| `staging` (a merge of `develop`) | yes | yes | no: the image `develop` built from the same tree | staging (QA) |
| Pull requests and other branches | yes | yes | no | no |

* **Test**: [`ci/test.Dockerfile`](../ci/test.Dockerfile) with the locked requirements, then
  `python -m unittest discover -s tests`. The tests mock every database and HTTP call.
* **Build**: the [`Dockerfile`](../Dockerfile) image (BuildKit), then a check that the app, its CLI and the Gen 2
  worker load in it, offline and without settings.
* **Publish** (`develop`): `aws-ecr-creds`, `ap-south-1`, repository `eoan/nidp-integration/farmer-profile-dedup`,
  tag `<version>-develop.<build>` (version from `pyproject.toml`), plus the tag `tree-<git tree hash>` on the same
  image. [`ci/ecr_repository.py`](../ci/ecr_repository.py) creates the repository the first time, with immutable tags
  and scan on push.
* **Find the develop image** (`staging`): [`ci/tree_image.py`](../ci/tree_image.py) finds the image tagged with the
  merged tree, so staging runs exactly the build dev ran. The build fails if `develop` never built that tree: merge
  into `staging` only after `develop`'s build has finished.
* **Deploy**: on the `oan-ci-deploy` agent, [`ci/deploy.sh`](../ci/deploy.sh) `dev|staging` clones oan-helm `main`
  and runs `helm upgrade --install oan-nidp-integration` in namespace `farmer-services`, pinned to the image digest.
  Staging adds `--reset-values --atomic`.

| | dev | staging (QA) |
|---|---|---|
| Jenkins credential (ServiceAccount farmer/farmer-ci) | `farmer-dev-kubeconfig` | `staging-farmer-kubeconfig` |
| Namespace and deployer rights | oan-pula-integration `ci/k8s/farmer-services-deploy-rbac.yaml` | oan-helm `environments/staging/rbac/farmer-services-deployer-rbac.yaml` |
| Partner key id | `nidp-dev-1` | `nidp-staging-1` |

## What gets installed in `farmer-services`

| Pod | Kind | What it does |
|---|---|---|
| `oan-nidp-integration-api` | Deployment + Service (8001) | The API, and the background workers that are on |
| `oan-nidp-integration-postgres-0` | StatefulSet + 5 Gi volume | The service's own database (run logs, Gen 2 retry attempts) |
| `oan-nidp-integration-ecr-refresh` | CronJob, every 6 hours | Keeps the ECR pull secret `oan-nidp-integration-ecr` fresh |

Only `farmer-services` is read or changed. Every job that writes to a registry is off
(`FARMER_DEDUP_GEN2_BACKGROUND_ENABLED`, `FARMER_DEDUP_BACKGROUND_ENABLED`, `FARMER_DEDUP_APPROVAL_BACKGROUND_ENABLED`
are `false` in the chart), so a deploy changes nothing in the `farmer` namespace or the registry database.

## Before the first deploy

Done once, by an administrator.

1. **Jenkins**: a multibranch job for this repository, like oan-land-api-integration's. It uses the existing
   credentials `aws-ecr-creds`, `farmer-dev-kubeconfig` and `staging-farmer-kubeconfig`, and the `oan-ci-deploy`
   agent.
2. **ECR**: `aws-ecr-creds` may create and push to `eoan/nidp-integration/*`; the nodes' IAM role may pull it.
3. **oan-helm**: the chart change is merged into `main` (the deploy stops with a clear message until then).
4. **Namespace and access**: `farmer-services` already exists on dev and staging with `farmer-ci`'s rights (made for
   oan-pula-integration and oan-land-api-integration). Nothing more is needed.

The first deploy creates the Secret `oan-nidp-integration` with `POSTGRES_PASSWORD` only. The service starts, keeps
its own database and answers `GET /health`.

## Turning on the Gen 2 retries

Only once it is agreed. The registry accounts first:

* Partner Management: partner `nidp-dedup-partner` with an RS256 public key, key id `nidp-dev-1` (staging:
  `nidp-staging-1`), approved.
* Registry database: a login with `UPDATE` on `g2p_intake_form_farmers`.

Then add to the Secret, keeping `POSTGRES_PASSWORD`:

```bash
kubectl -n farmer-services patch secret oan-nidp-integration --type merge -p "{\"data\": {
  \"FARMER_DEDUP_GEN2_DB_DATASOURCE\": \"$(printf '%s' 'postgresql+asyncpg://<user>:<password>@<registry db host>:5432/<registry db>' | base64 -w0)\",
  \"FARMER_DEDUP_NIDP_GET_DATA_BY_ID_URL\": \"$(printf '%s' '<NIDP getDataById URL>' | base64 -w0)\",
  \"FARMER_DEDUP_GEN2_SIGNING_KEY_PEM\": \"$(base64 -w0 nidp.key)\"
}}"
```

The key is mounted as `/secrets/gen2/key.pem`.

and set `FARMER_DEDUP_GEN2_BACKGROUND_ENABLED: "true"` in oan-helm's values for that environment.

## Checking a deploy

```bash
kubectl get pods -n farmer-services -l app.kubernetes.io/instance=oan-nidp-integration -o wide
kubectl logs -n farmer-services deploy/oan-nidp-integration-api --tail=50
kubectl port-forward -n farmer-services svc/oan-nidp-integration-api 8001:8001
curl http://localhost:8001/health        # {"status":"ok",...}
```
