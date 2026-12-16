# JAD policy profile seed

Kubernetes Job installed by the JAD UI Helm chart in `ops/`, intended to move
into the JAD `jad-dataspace-profile` chart later. It uses the existing platform
`seed-jobs` service account.

## What it registers

After control-plane readiness and jwtlet token exchange, it checks the required
APIs, then creates or updates these resources in order:

1. **CachedDocument** `jad-policy-profile-v1-schema`: the shared
   [`jad-profile.json`](jad-profile.json), cached as `JSON_SCHEMA` with URL
   `urn:jad:policy-profile:v1` and pull strategy `NEVER`.
2. **CEL expressions**, from [`cel-expressions.json`](cel-expressions.json):
   - `membership_expr` → `MembershipCredential` (JAD Bruno registration).
   - `manufacturer_expr` → `ManufacturerCredential` (JAD Bruno registration).
   - `cert-partner-access-policy-expression` → `CounterPartyId` (historical UI
     upload registration).
3. **SchemaValidatorRegistration** `jad-policy-profile-v1-validator`, bound to
   `v4:PolicyDefinition` with `profiles: []`, so the JAD schema applies to all
   policy-definition creation requests, including requests without a profile.

`v4` is deliberate: the v5 policy-definition creation endpoint still uses the
v4 schema-validation key. `inForceDate` is a built-in EDC evaluator, so this Job
registers no CEL replacement for it.

A rerun POSTs each resource and, on HTTP 409, PUTs its desired content under the
same ID. Thus reruns converge instead of silently retaining stale definitions.
Updating the validator binding last also evicts its compiled schema cache after
changes to the cached JSON document. These are not atomic cross-resource writes;
a failed run can leave earlier resources updated, and can be retried safely.
The Job manages only these five IDs and never deletes EDC resources. Existing
records must use those IDs; a schema URL already cached under a different ID
causes the Job to fail rather than overwrite an unrelated record.

## Prerequisites

- The `edc-v` namespace, control plane, jwtlet, and the platform-created
  `seed-jobs` service account must already exist.
- The service account must have the platform's jwtlet mapping to the `issuer`
  participant context with scope `admin` and audience `edcv`. The exchanged token
  must grant `management-api:admin`.
- The control-plane image must include the document-cache, CEL API and
  schema-validation extensions, with persistent stores where persistence across
  restarts is needed. Required Management API endpoints are
  `/v5/cacheddocuments`, `/v5/celexpressions` and `/v5/schemavalidators`.
  Readiness alone does not prove these APIs are installed; the Job fails on a
  missing API or insufficient permission rather than claiming success.
- The existing JAD DCP scope configuration must request the membership and
  manufacturer credentials. This Job does not seed DCP scopes or issue VCs.

## Deploy / rerun

Prepare the chart dependencies as described in the
[deployment instructions](../../README.md#deploy-kubernetes-dev-services). From
the repository root, deploy the chart and follow the seed:

```bash
helm upgrade --install jad-ui ./ops --namespace edc-v
kubectl -n edc-v logs -f job/jad-profile-seed
kubectl -n edc-v wait --for=condition=complete job/jad-profile-seed --timeout=900s
```

To deploy only the seed, use a separate release and disable the other
components (`ui.enabled`, `keycloak.enabled`, `keycloakAgent.enabled`,
`file-sharing-app.enabled`, and `edc-administration-api-client.enabled`). Do not
install a second seed release if one is already present in the namespace.
The chart generates its schema ConfigMap from [`jad-profile.json`](jad-profile.json),
the same JSON file published by Angular at `config/jad-profile.json`.

Upgrading an existing Job does not run it again. For an immediate rerun, wait for
the current run to finish, then delete only the seed Job and upgrade with the
same values overrides:

```bash
kubectl -n edc-v delete job jad-profile-seed --ignore-not-found --wait=true
helm upgrade jad-ui ./ops --namespace edc-v
```

Otherwise, upgrading after TTL cleanup creates a new run. ConfigMap names stay
stable so changes to the schema, script, expressions or settings do not change
the Job's immutable pod template. If changing the Job's pod template while the
Job still exists, delete it before upgrading.

Defaults target `controlplane.edc-v.svc.cluster.local:8081/api/mgmt` and
`jwtlet.edc-v.svc.cluster.local:8080/token`. Override `profileSeed.settings` for a different
host, resource, scope, audience or timeout. For a different release namespace,
update namespace-specific endpoint values as needed. Set `profileSeed.subjectTokenAudience`
and `profileSeed.serviceAccountName` to match the platform's mapping.
Tokens are projected by Kubernetes and exchanged inside the Pod; no admin token
is stored in a manifest or logged. Transport errors, HTTP 429 and 5xx responses
have bounded retries; HTTP 401 triggers one token refresh. The Pod runs non-root
with a read-only root filesystem and no runtime package installation.

Finished Jobs (successful or failed) are removed after one hour; code, settings
and schema ConfigMaps remain. Retrieve logs before TTL cleanup. The deadline is
15 minutes.

## Troubleshooting token exchange

If `POST /token` returns 500 and JWTlet logs a Vault 403 while reading signing-key
metadata, the failure is in JWTlet's Vault authentication or Transit permissions,
not the seed Job's Kubernetes token. With the default platform names, check:

```bash
kubectl -n edc-v logs deploy/jwtlet -c vault-agent --since=30m
kubectl -n edc-v logs deploy/jwtlet -c jwtlet --since=30m
kubectl -n edc-v get pods,jobs
```

`invalid token` means Vault rejected the credential JWTlet used. Check the agent's
login and renewal logs and whether Vault restarted. The bundled development Vault
is in-memory: after a restart, rerun the platform's Vault bootstrap to restore
its auth configuration, policies, and signing key. If the agent can authenticate
but JWTlet still reports an invalid credential, restart the JWTlet Deployment to
recreate the pod and its shared token volume.

If Vault accepts the token but denies the key read, verify the `jwtlet-role`
Kubernetes auth role is bound to the `jwtlet-sa` service account in the platform
namespace and grants `jwtlet-policy`. With the platform defaults, that policy
allows `read` on `transit/keys/signing-jwtlet_pc` and `update` on
`transit/sign/signing-jwtlet_pc`. Restore the scoped policy through the platform;
do not give the seed Job a Vault token. After JWTlet recovers, rerun the seed as
shown above.

## Validation and scope

The binding has an empty profile filter, so every `v4:PolicyDefinition` creation
request is checked against the JAD schema. `policy.profile` is optional; if
supplied, the schema requires the string `urn:jad:policy-profile:v1`. Existing
stored policies are not retroactively validated. Rerun the Job as described above
to update an older, profile-filtered binding in the control plane.

To test schema rejection without a profile, POST this one-permission body to
`/v5/participants/{participantContextId}/policydefinitions`:

```json
{"@context":["https://w3id.org/edc/connector/management/v2"],"@type":"PolicyDefinition","@id":"jad-schema-negative-test","policy":{"@type":"Set","permission":[{"action":"use","constraint":[{"leftOperand":"CounterPartyId","operator":"gteq","rightOperand":"test"}]}]}}
```

The operand is registered, but `gteq` violates the JAD schema's counterparty
operator restriction. Expect a schema-validation rejection. Change `gteq` to
`eq` for a valid control request (use a different ID if it already exists).
Policy creation does not verify that `test` identifies a real participant or
that a counterparty would satisfy this constraint at evaluation time.

This binding does not associate participants with a DSP runtime profile or
install a policy-builder UI. CEL registrations are global to the control plane
and apply in `catalog`, `contract.negotiation` and `transfer.process`, not
`policy.monitor`. Reruns overwrite manual edits to these managed expression IDs;
review the payloads before applying to production.

## Local checks

Requires Python, Helm and the chart dependencies (see the
[deployment instructions](../../README.md#deploy-kubernetes-dev-services)); no
Chrome or Kubernetes cluster is required:

```bash
helm lint --strict ./ops
python3 -B -m unittest discover -s ops/jad-profile-seed -p 'test_*.py' -v
```

Tests use a local HTTP server to check request bodies, jwtlet exchange,
registration order, convergent reruns, token refresh, retries, and failure paths.
Manifest tests render the JAD UI Helm chart and check the bundled resources,
ConfigMap contents and references, and the schema-only Angular asset mapping.
Run after the platform's jwtlet/issuer seeds; no participant provisioning is
required for these global registrations.
