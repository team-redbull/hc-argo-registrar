# shell-operator: how it works, and why we use it

## What it is

[shell-operator](https://github.com/flant/shell-operator) (Flant, Apache-2.0) is one Go
program in a pod that **runs your script when something in Kubernetes changes**. It does
the watching, queueing and retrying. The script, called a hook, does the work with
`kubectl` and `jq`. There is no controller to write in Go and no CRD to install.

Our image is shell-operator's image plus one file, [`hooks/register.sh`](../hooks/register.sh).

## How it works

```text
pod starts
 │  register.sh --config ──► prints what to watch, as JSON
 ▼
shell-operator watches the API server and the clock
 │  HostedCluster with the opt-in label changed ─┐
 │  one of our Argo CD Secrets changed ──────────┼─► queue "main" ──► register.sh
 │  every 10 minutes (resyncCron) ───────────────┘    one at a time
 ▼
exit 0: done, wait for the next event      not 0: run it again in 5 seconds
```

1. **Configuration.** At startup it runs every executable in `/hooks` with `--config`. Ours prints two watches and a schedule (`print_config` in the script).
2. **Start.** It lists the existing objects and runs the hook once for them, so nothing that happened while the pod was down is missed.
3. **Events.** Each change puts a run in a queue, and a queue runs one hook at a time: two runs never race on the same Secret.
4. **Filters.** A `jqFilter` says which fields matter. A HostedCluster's status changes all the time; only its `redbull.io/argo-*` annotations, its deletion, `Available` and its kubeconfig name start a run.
5. **Bursts.** Both watches are in one `group`, so waiting events become a single run, and runs start at most every 5 seconds.
6. **Errors.** A run that exits with an error is repeated every 5 seconds until it succeeds.

shell-operator's own reference is [HOOKS.md](https://github.com/flant/shell-operator/blob/v1.21.10/docs/src/HOOKS.md).

## How our hook uses it

- **An event only says "look now".** The hook ignores what the event contains, lists the HostedClusters and the Secrets again, and compares. A lost or repeated event does no harm.
- **It keeps no state in the pod.** When a token was issued and when it expires are annotations on the Argo CD Secret. Restarting the pod is always safe.
- **If it cannot list, it stops.** The run fails before anything is deleted, and shell-operator repeats it.
- **One broken cluster does not block the others.** Its failure is logged and counted, the run still ends well, and the next event or schedule tries again.
- **There is one replica.** shell-operator has no leader election. While the pod is down, Argo CD keeps working with the Secrets it has.

## Why we chose it

The registration has to:
- work **before the hosted cluster has nodes**, because Argo CD installs the network plugin (Cilium);
- **keep checking**: renew tokens, restore a deleted Secret, clean up after a deleted cluster;
- give Argo CD **an identity that can be revoked**, not the cluster's admin certificate;
- add as little as possible to a disconnected network.

Argo CD has no such feature: the request, [argo-cd#9033](https://github.com/argoproj/argo-cd/issues/9033), has been open since 2022.

| Option | Before nodes | Keeps checking | Why not |
|---|---|---|---|
| **shell-operator** | yes | yes | **chosen**: one image, one script, one pod per MCE |
| A Job per cluster (day1 chart, `mode: job`) | yes | no | runs once: no token renewal or repair. Still there for an MCE without the registrar |
| Crossplane | yes | yes | Argo CD's config JSON needs workarounds, and deletion hangs once the hosted cluster is gone |
| MCE's managed-serviceaccount add-on | no | yes | its agent runs on the hosted cluster's nodes |
| Kyverno copying the admin kubeconfig | yes | yes | gives Argo CD the admin certificate, which cannot be revoked |
| Argo CD agent | no | yes | runs Argo CD components in every hosted cluster |
| Our own operator in Go | yes | yes | a code base to build and maintain for a few hundred lines of logic |

**What it costs us:** bash is harder to keep correct than Go, so the script has tests that
run it against a fake MCE (`tests/`), and `shellcheck` in CI. The runs are sequential:
a slow hosted cluster delays the others by at most `clusterTimeoutSeconds`.
