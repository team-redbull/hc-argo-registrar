# hc-argo-registrar

Registers the hosted clusters of an MCE in that MCE's Argo CD, without ACM. It does what
ACM's GitOpsCluster did: each opted-in HostedCluster becomes an Argo CD cluster Secret,
so day2 Applications can target it by name (`destination.name: ocp4-<cluster>`).

It is one small pod per MCE: [shell-operator](https://github.com/flant/shell-operator)
running one bash hook, [`hooks/register.sh`](hooks/register.sh)
([how shell-operator works and why we use it](docs/shell-operator.md)). The day1 chart
([hostedclusters-setup](https://github.com/team-redbull/helm-charts-hostedclusters-setup),
`argoRegistration.mode: registrar`) opts each cluster in with a label. Nothing runs in
the hosted clusters, which have no Argo CD of their own.

- [How it works](#how-it-works)
- [When a cluster is registered, and when it is removed](#when-a-cluster-is-registered-and-when-it-is-removed)
- [shell-operator: how it works, and why we use it](docs/shell-operator.md)
- [The opt-in contract](#the-opt-in-contract)
- [What Argo CD may do in a hosted cluster](#what-argo-cd-may-do-in-a-hosted-cluster)
- [If someone deletes the registrar's objects in a hosted cluster](#if-someone-deletes-the-registrars-objects-in-a-hosted-cluster)
- [Install as a day2 default of the MCEs](#install-as-a-day2-default-of-the-mces)
- [Values](#values)
- [Security model](#security-model)
- [Tokens](#tokens)
- [Migrating from ACM's GitOpsCluster](#migrating-from-acms-gitopscluster)
- [Migrating from the day1 chart's Job](#migrating-from-the-day1-charts-job)
- [Troubleshooting](#troubleshooting)
- [Development, CI and releases](#development-ci-and-releases)

## How it works

```text
MCE hub
 ├─ hcp-<c>/HostedCluster openshift-<c>           (day1 chart)
 │    label      redbull.io/argo-register: "true"
 │    Secret     openshift-<c>-admin-kubeconfig     (HyperShift)
 │
 ├─ hc-argo-registrar/Deployment (1 pod: shell-operator + hooks/register.sh)
 │    watches HostedClusters with the label, its own Secrets, and a 10-minute schedule
 │      │
 │      │ reads the admin kubeconfig with its own ClusterRole (get on Secrets), and
 │      │ connects to https://kube-apiserver.hcp-<c>-openshift-<c>.svc:6443
 │      ▼
 │    hosted cluster <c>: kube-system/argocd-manager, its anchor Secret,
 │                        ClusterRoleBinding to cluster-admin (or your role)
 │      │ bound token (TokenRequest, 7 days)
 │      ▼
 └─ openshift-gitops/Secret cluster-ocp4-<c>   argocd.argoproj.io/secret-type: cluster
                                              ──► Argo CD: destination.name ocp4-<c>
```

Every run reconciles all opted-in clusters from live state, whatever event started it:
the label or an annotation changing, a cluster turning Available, a deletion, one of its
Secrets being deleted, or the schedule. For each Available HostedCluster that is not
being deleted:

1. **Read the admin kubeconfig** named in `status.kubeconfig`, on the MCE. The chart's
   ClusterRole allows get on every Secret there, so a new hosted cluster needs no Role or
   RoleBinding of its own ([what that opens](#security-model)).
2. **Give Argo CD its own identity** in the hosted cluster, by server-side apply:
   - `kube-system/argocd-manager`;
   - `kube-system/argocd-manager-token-anchor`, the Secret its tokens are bound to;
   - a ClusterRoleBinding to the configured role.

   Any older binding of that ServiceAccount is removed, so moving to a narrower role
   really narrows what Argo CD may do.
3. **Mint a bound token** (`kubectl create token --bound-object-kind Secret`). It must
   authenticate as `system:serviceaccount:kube-system:argocd-manager` before it is used.
4. **Write the Argo CD cluster Secret** `cluster-<argo name>` in the Argo CD namespace,
   by server-side apply. It holds the server (the in-MCE Service), the hosted cluster's
   CA and the token.

The run is cheap when nothing changed. A cluster whose Secret is current costs no call
to the hosted cluster. The scheduled run, and the first run after the pod starts, is the
full check: it re-applies the guest objects and tests the token, replacing it if it
stopped working.

**Never touched:**
- a Secret carrying ACM's `apps.open-cluster-management.io/acm-cluster` label;
- any cluster Secret the registrar did not write.

The day1 chart's Job-written Secret is the one exception: it is taken over (see
[below](#migrating-from-the-day1-charts-job)). While another Secret registers the same
Argo CD name, the cluster waits and the log says which Secret is in the way. Two
cluster Secrets with one name make Argo CD refuse every Application that targets it.

**One cluster cannot hold up the others.** Each registration runs under its own timeout
(`clusterTimeoutSeconds`). A failure is logged and counted, and retried on the next
event or schedule.

## When a cluster is registered, and when it is removed

**`Available` is needed only for the first registration.** It is about the hosted control
plane (etcd, the API server and the other control-plane pods on the MCE), not about nodes
or the network plugin. So a cluster without a CNI is registered too, and Argo CD can
install Cilium:

```text
HostedCluster created
 └─► control plane up: Available=True       no nodes yet
      └─► registered in Argo CD
           └─► Argo CD applies Cilium       its pods wait for nodes
                └─► nodes join, Cilium starts on them, nodes turn Ready
```

On a real MCE, a HostedCluster was Available about 10 minutes before its first node joined.

**A registered cluster is never removed for being unhealthy:**

| The HostedCluster | Its Argo CD Secret |
|---|---|
| `Available` is `False`, `Unknown` or missing | **kept**, untouched. If the token expired meanwhile, it is replaced as soon as the cluster is back |
| its API does not answer, or a step fails | **kept**, tried again on the next event or schedule |
| has an invalid annotation | **kept** as it was, the error is logged |
| cannot be listed, because the MCE's API has a problem | **kept**: the run stops before it deletes anything |
| gets another `argo-cluster-name` | the old one is **kept** until the new one is written |
| is being deleted, or is gone | **removed** |
| loses the opt-in label | **removed**, and its tokens are revoked |

While a cluster is down, Argo CD shows its Applications as `Unknown` and changes nothing
in it.

**What to be careful with:** removing the label, `argoRegistration.enabled: false` in day1,
or another `optInLabel` here unregisters every cluster it touches at once. Another
`argo.clusterNamePrefix` renames them all, so every `destination.name` must follow. The workloads
keep running, but an ApplicationSet with a cluster generator deletes the Applications it
made for a cluster whose Secret is gone.

## The opt-in contract

The registrar reads only these, on the HostedCluster. **Only the label is needed**; every
annotation is an override. The day1 chart writes them from its `argoRegistration` values,
so a cluster file never sets them by hand.

| On the HostedCluster | Meaning | Default |
|---|---|---|
| label `redbull.io/argo-register: "true"` | register this cluster | not registered |
| annotation `redbull.io/argo-cluster-name` | override: this cluster's name in Argo CD, also in the Secret's name `cluster-<name>` | from the HostedCluster: `openshift-<c>` is `ocp4-<c>` (`argo.clusterNamePrefix`) |
| `redbull.io/argo-server` | the API URL Argo CD uses | `https://kube-apiserver.<ns>-<name>.svc:6443` (no DNS, ingress or load balancer; the certificate is signed by the admin kubeconfig's CA) |
| `redbull.io/argo-cluster-role` | the ClusterRole Argo CD gets in the hosted cluster | `guest.clusterRole` |
| `redbull.io/argo-cluster-role-rules` | JSON rules: the registrar creates that role first. Refused for `cluster-admin` and `system:*` | none |
| `redbull.io/argo-secret-labels` | JSON object: extra labels on the Secret | none |
| `redbull.io/argo-secret-annotations` | JSON object: extra annotations on the Secret | none |
| `redbull.io/argo-replaces-secrets` | more Secret names to wait for, besides ACM's two | none |
| `redbull.io/argo-token-rotation` | change it to revoke every token and mint a new one | `""` |

The registrar sets the reserved Secret labels (`argocd.argoproj.io/secret-type`,
`app.kubernetes.io/managed-by`) itself. A cluster whose annotations ask for one of them,
or for ACM's label, is refused. A cluster with an invalid annotation keeps its current
registration, and the error is logged on every run.

HyperShift keeps labels and annotations on the HostedCluster as written, so they cause
no OutOfSync in the day1 Application.

## What Argo CD may do in a hosted cluster

Argo CD works there as the ServiceAccount `kube-system/argocd-manager`. Its permissions
are **one ClusterRole**, `cluster-admin` by default. Choose another at either level:

| | For every cluster of the MCE | For one cluster |
|---|---|---|
| Where | this chart's `values.yaml` | the cluster's day1 file |
| Which ClusterRole | `guest.clusterRole` | `argoRegistration.clusterRole` |
| Its rules | `guest.rules` | `argoRegistration.clusterRoleRules` |

One cluster's setting wins over the MCE's, with one exception: day1 does not write
`cluster-admin`, its default. To raise one cluster to it on an MCE with a narrower role, set
the annotation `redbull.io/argo-cluster-role: cluster-admin` on its HostedCluster.

**A role of your own, created by the registrar.** With rules, it creates the ClusterRole in
the hosted cluster and keeps it as written:

```yaml
guest:
  clusterRole: argocd-manager-limited      # not cluster-admin or system:*, which are refused
  rules:
    - {apiGroups: ["*"], resources: ["*"], verbs: [get, list, watch]}
    - {apiGroups: [apps], resources: [deployments, statefulsets], verbs: ["*"]}
```

**A role that already exists there.** Give only its name, without rules. The registrar binds
it and never creates it: if it does not exist, Argo CD logs in but may do nothing.

**When you change the role,** the next run binds the new one and removes the old binding, so
less really means less. The token stays the same. An old ClusterRole the registrar had
created stays behind, bound to nobody.

**Before you go below `cluster-admin`:**
- Argo CD watches every kind of object in the cluster. If the role cannot read them all, set [`resource.respectRBAC`](https://argo-cd.readthedocs.io/en/stable/operator-manual/declarative-setup/) in Argo CD, or its sync fails.
- To install Cilium or an operator, Argo CD creates CRDs and ClusterRoles. Kubernetes lets it grant only what it holds itself, so those clusters need close to `cluster-admin`.
- The rules apply to the whole cluster. Rights in some namespaces only are not supported.

## If someone deletes the registrar's objects in a hosted cluster

Nothing in the hosted cluster is watched. The **full check, every 10 minutes**
(`resyncCron`), puts back what is missing:

| Deleted in the hosted cluster | Until the full check | The full check |
|---|---|---|
| ServiceAccount `kube-system/argocd-manager` | its tokens stop working within seconds: Argo CD is locked out | creates it again, with a new token |
| Secret `kube-system/argocd-manager-token-anchor` | the same: every token is bound to it | creates it again, with a new token |
| ClusterRoleBinding `argocd-manager-<role>` | Argo CD logs in, but everything is forbidden | creates it again, same token |
| ClusterRole made from your rules | the same | creates it again, same token |
| ClusterRole that you made yourself (no rules) | the same | **does not create it**: put it back yourself |

- **Workloads keep running.** Argo CD cannot sync the cluster meanwhile, and deletes nothing there.
- **Edits are undone too:** changed rules or subjects are written back.
- **To repair it now,** restart the registrar: `oc -n hc-argo-registrar rollout restart deploy/hc-argo-registrar`.
- **To remove Argo CD's access for good,** do not delete these objects. Remove the cluster's opt-in label (day1: `argoRegistration.enabled: false`).

## Install as a day2 default of the MCEs

The registrar runs on every MCE, so it belongs in the day2 sigs repo under
`defaults/mces/` (one chart folder, deployed to every MCE's in-cluster). The chart is in
this repository, like herzi's, so the disconnected network needs a mirror of this repo
and of the image.

**1. Mirror into the disconnected network:**

| What | From | To |
|---|---|---|
| the image | `ghcr.io/team-redbull/hc-argo-registrar:X.Y.Z` (one per release, linux/amd64) | the mirror registry, e.g. `<registry>/team-redbull/hc-argo-registrar:X.Y.Z` |
| the chart | this repository, tag `vX.Y.Z` (the chart is `charts/hc-argo-registrar`) | the GitLab mirror, e.g. `redbull/helm-charts/hc-argo-registrar` |

The base image ([shell-operator](https://hub.docker.com/r/flant/shell-operator)) is
inside the image, so there is nothing else to mirror:

```bash
oc image mirror --filter-by-os=linux/amd64 \
  ghcr.io/team-redbull/hc-argo-registrar:0.2.0 <registry>/team-redbull/hc-argo-registrar:0.2.0
```

**2. Add the chart folder** to the sigs repo. Copy
[`examples/day2/defaults/mces/hc-argo-registrar/`](examples/day2/defaults/mces/hc-argo-registrar/)
to `sigs/<team>/defaults/mces/hc-argo-registrar/` and set:
- **`hc-argo-registrar.yaml`:** `repourl` (the GitLab mirror) and `targetRevision` (`vX.Y.Z`);
- **`values.yaml`:** `image.repository`, `image.tag` (the same `X.Y.Z`) and `argo.namespace`, the namespace of the Argo CD instance that syncs day2 onto the hosted clusters.

Per-env and per-MCE differences go in `values-<env>.yaml` / `values-<mce>.yaml` next to
it, never under an MCE's `in-cluster/` (the folder's XOR rule).

**3. Check the AppProject.** The leaf Application must be allowed to create:
- a ClusterRole and ClusterRoleBinding;
- a Role and RoleBinding in `argo.namespace`, besides its own `projectNamespace`.

**4. Opt clusters in from day1.** In hostedclusters-setup, `argoRegistration.enabled:
true` (mode `registrar` is the default), fleet-wide in `sites/configValues.yaml`, makes
each cluster's Application label its HostedCluster. Nothing else is needed per cluster.

**5. Check it:**

```bash
oc -n hc-argo-registrar logs deploy/hc-argo-registrar | grep -E 'registered|waiting|reconciled'
oc -n openshift-gitops get secret -l app.kubernetes.io/managed-by=hc-argo-registrar \
  -o custom-columns=NAME:.metadata.name,CLUSTER:.metadata.annotations.hc-argo-registrar\\.redbull\\.io/hosted-cluster
```

Without GitOps, the same install by hand:

```bash
helm upgrade --install hc-argo-registrar charts/hc-argo-registrar -n hc-argo-registrar --create-namespace \
  --set image.repository=<registry>/team-redbull/hc-argo-registrar --set image.tag=0.2.0 \
  --set argo.namespace=openshift-gitops
```

## Values

[`values.yaml`](charts/hc-argo-registrar/values.yaml) documents each value. Values that would
make every registration fail are refused at render time (`registrar.validate` in `_helpers.tpl`).

| Value | Default | |
|---|---|---|
| `image.repository`, `image.tag`, `image.digest` | GHCR, the appVersion, none | a digest wins over the tag |
| `serviceAccount.name` | `hc-argo-registrar` | |
| `argo.namespace` | `openshift-gitops` | where the cluster Secrets go |
| `argo.clusterNamePrefix` | `ocp4-` | HostedCluster `openshift-<c>` is `<prefix><c>` in Argo CD |
| `optInLabel` | `redbull.io/argo-register` | |
| `resyncCron` | `*/10 * * * *` | the full check |
| `tokenDuration` | `168h` | replaced at half-life |
| `clusterTimeoutSeconds`, `requestTimeout` | `120`, `20s` | per cluster, per request |
| `guest.clusterRole`, `guest.rules` | `cluster-admin`, none | [what Argo CD may do](#what-argo-cd-may-do-in-a-hosted-cluster) in every hosted cluster |
| `secretLabels` | none | on every Secret |
| `kyverno.enabled` | `false` | a ClusterPolicy narrowing writes to its own Secrets |
| `metrics.service` | `false` | a Service on port 9115 |

## Security model

- **The admin kubeconfigs never leave the pod.** Each lives only in memory (`/tmp` is a memory-backed emptyDir) and is used only to create Argo CD's own identity.
- **Argo CD gets a dedicated, bound token** for `kube-system/argocd-manager`, bound to `guest.clusterRole`. It sits in the cluster Secret and nowhere else: never in a log, never on a command line.
- **What the registrar's ServiceAccount may do on the MCE:**
  - get, list and watch HostedClusters;
  - get any Secret, in every namespace;
  - in `argo.namespace`, every verb on Secrets.

  **Get on every Secret is the broad one**, and it includes pull secrets and BMC passwords. The admin kubeconfigs are in one namespace per hosted cluster and RBAC has no name patterns, so the alternative is a Role and a RoleBinding for each cluster. There is no list outside `argo.namespace`: a Secret can be read only by its exact name. Whoever can run a pod or `exec` in the registrar's namespace has this access too, so give nobody else rights there. Whoever installs the chart, Argo CD's controller included, must hold these rights itself, or Kubernetes refuses the ClusterRole.

  In `argo.namespace`, listing is how it finds its own Secrets and the ones that would clash with them, and `create` cannot be narrowed to a name. So it can read the other Secrets in the Argo CD namespace, as ACM's controller could. `kyverno.enabled` narrows its writes:
  - it may create, change and delete only Secrets labelled `app.kubernetes.io/managed-by: hc-argo-registrar`;
  - never one carrying ACM's label.
- **The pod is restricted:**
  - restricted-v2: any UID, no capabilities, read-only root;
  - no Service unless you ask for one;
  - one replica with `Recreate`, so two registrars never race.

## Tokens

- **Lifetime.** `tokenDuration` (7 days). The hosted API server may cap it; the real expiry is read from the token.
- **Refresh.** Past half its life, the next run mints a new token and writes it into the Secret. Argo CD picks the new one up on its own. The registrar can be down for half `tokenDuration` before Argo CD holds an expired token.
- **Old tokens.** A token replaced at half-life stays valid until it expires. To cut every token off at once, change the HostedCluster's `redbull.io/argo-token-rotation` (day1: `argoRegistration.tokenRotation`). The registrar then deletes the anchor Secret in the hosted cluster, which revokes all tokens bound to it, and mints a new one.
- **Emergency revoke by hand:** `oc -n kube-system delete secret argocd-manager-token-anchor` in the hosted cluster. The next full check notices that the token no longer works and registers again.
- **Watching expiry:** the metric `hc_argo_registrar_token_expiry_timestamp_seconds{cluster}` holds each token's expiry, and `hc_argo_registrar_cluster_status{cluster,status}` each cluster's state (`registered`, `pending`, `waiting`, `error`). For example, alert on `hc_argo_registrar_token_expiry_timestamp_seconds - time() < 86400`.

## Migrating from ACM's GitOpsCluster

What ACM does (its GitOpsCluster controller):

- **Its Secrets:** `<cluster>-cluster-secret` or `<cluster>-application-manager-cluster-secret`, labelled `apps.open-cluster-management.io/acm-cluster: "true"`.
- **The orphan sweep:** it deletes every such Secret that no GitOpsCluster still produces.
- **Non-ACM Secrets:** it won't create a Secret for a cluster that already has a non-ACM Secret with the same name.

So the registrar never takes over ACM's Secret: ACM would sweep it as an orphan. It waits
until ACM's Secret is gone, then writes its own. Per MCE:

1. **Compare names (read-only).** The Argo CD names must stay the same, or every Application aimed at a cluster loses it:
   ```bash
   oc -n openshift-gitops get secret -l apps.open-cluster-management.io/acm-cluster=true \
     -o go-template='{{range .items}}{{.metadata.name}}  {{base64decode .data.name}}{{"\n"}}{{end}}'
   ```
   The second column must be the name the registrar gives (`ocp4-<c>` for HostedCluster `openshift-<c>`). If not, set `argo.clusterNamePrefix`, or the annotation on that cluster.
2. **Copy labels.** Copy the labels any ApplicationSet cluster generator selects on into `secretLabels` here, or into `argoRegistration.secretLabels` per cluster.
3. **Install the registrar and opt the clusters in.** Each cluster logs that it waits for its ACM Secret.
4. **Remove the GitOpsCluster** (and its Placement). ACM deletes its Secrets, and each deletion is an event for the registrar. The next run, a few seconds later, writes the new Secrets.

## Migrating from the day1 chart's Job

hostedclusters-setup's `argoRegistration.mode: job` registers each cluster from a Job,
with a long-lived token. Switching a cluster to `mode: registrar`:

- **The Secret name is the same** (`cluster-<argo name>`), so Applications see no change.
- **The registrar takes over the Job's Secret:**
  - it relabels it as its own;
  - it drops the Job ServiceAccount's ownerReference, so pruning the Job's objects does not delete it;
  - it writes a bound token.
- **The old token is revoked:** on that takeover, and only then, the Job's long-lived token Secret in the hosted cluster (`kube-system/argocd-manager-token`) is deleted.

Do not run both modes for one cluster: they would take the Secret back and forth.

## Troubleshooting

| Log line | Meaning, fix |
|---|---|
| `waiting for the hosted control plane to be Available` | normal while a cluster comes up |
| `cannot read Secret hcp-<c>/<name>-admin-kubeconfig (...)` | the Secret is not there, or the chart's ClusterRole or ClusterRoleBinding is missing on the MCE |
| `waiting: another cluster Secret registers <name>: <secret>` | ACM's (remove the GitOpsCluster) or someone else's Secret for the same name |
| `waiting: Secret cluster-<name> exists and was not written by ...` | delete or rename that Secret; the registrar never overwrites it |
| `not registered: ...` | an invalid annotation; the message names it |
| `cannot apply ... in the hosted cluster` | the hosted API is unreachable from the MCE at `redbull.io/argo-server` |
| `the Argo CD name ... is used by more than one HostedCluster` | one's `redbull.io/argo-cluster-name` is another's name |

- **Every run ends with one line:** `reconciled: N registered, N pending, N waiting, N failed, N unregistered`.
- **Run a full check now:** restart the pod; the first run after a start is a full check. A deleted managed Secret comes back on its own at once.
- **Inspect a Secret without printing the token:**
  ```bash
  oc -n openshift-gitops get secret cluster-ocp4-<c> -o json \
    | jq '{name: (.data.name|@base64d), server: (.data.server|@base64d), annotations: .metadata.annotations}'
  ```

## Development, CI and releases

- **Tools:** bash, jq, shellcheck, Helm 4, Python 3 for the tests, Docker or Podman for the image.
- **Tests without a cluster:** the hook tests run `hooks/register.sh` against [`tests/fake_kubectl.py`](tests/fake_kubectl.py), a small model of an MCE and its hosted clusters, including tokens, anchors and expiry. Every test also checks that no token appears in output or on a command line.

```bash
make venv
make ci            # shellcheck, ruff, helm lint, hook and chart tests
make docker-build image-smoke
```

**CI.** `.github/workflows/ci.yml` runs `lint`, `test` and `image` on every pull request
and push to `main`. `image` builds the image and runs the hook inside it, and never
pushes.

**Releases.** When every job is green on `main`, `publish`:
1. computes the next version from the Conventional Commit subjects since the last `vX.Y.Z` tag (`feat!:` or `BREAKING CHANGE:` is major, `feat:` minor, anything else patch);
2. tags it and creates a GitHub release;
3. pushes `ghcr.io/team-redbull/hc-argo-registrar` as `X.Y.Z`, `X.Y`, `X` (not for 0.x), `sha-<7 chars>` and `latest`.

**Tested on a real MCE** (OpenShift 5.0.6, an Agent hosted cluster, 0.1.3), opted in by
`helm upgrade` of the cluster's day1 release (helm-charts-hostedclusters-setup, mode
registrar), with the Secrets going to a test namespace (no OpenShift GitOps there):
- the Secret appeared within seconds of the label;
- its token authenticated against the hosted cluster as `argocd-manager` with full rights;
- a deleted Secret came back within 2 s;
- removing the label deleted the Secret, the anchor and the binding;
- a `token-rotation` change made the old token Unauthorized at once;
- a 12-minute token was replaced at half its life by the scheduled check.

Not run on a cluster: the ACM wait, the takeover of a Job-written Secret, the Kyverno
policy, and Argo CD installing Cilium into a cluster without nodes.

**0.2.0 before its release, on the same MCE:** the upgrade from 0.1.4 kept the token; the
name taken from the HostedCluster; a rename and back, the new token still good on the next
full check.

Deploy a full version, together with the matching chart tag (`targetRevision: vX.Y.Z`,
`image.tag: X.Y.Z`).

**The base image** is `flant/shell-operator` v1.21.10, pinned by digest in the
[`Dockerfile`](Dockerfile). The image has no RUN step, so it builds for any platform
without emulation.

## License

Copyright (c) 2026 the Authors listed in [LICENSE](LICENSE). All rights reserved.
This repository is visible for viewing only: copying, running, modifying or using it
in any way requires written permission from all of the Authors.
