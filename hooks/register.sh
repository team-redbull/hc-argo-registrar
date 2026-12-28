#!/usr/bin/env bash
# hc-argo-registrar: registers this MCE's opted-in HostedClusters in its Argo CD.
#
# A shell-operator hook (README.md, "How it works"). One run reconciles every opted-in
# HostedCluster from live state, whatever event started it:
#
#   HostedClusters labelled redbull.io/argo-register=true  (watched, filtered)
#   Argo CD cluster Secrets this hook manages              (watched: a deleted one returns)
#   a schedule, every RESYNC_CRON                           (token refresh, drift)
#
# For each Available HostedCluster that is not being deleted:
#
#   1. reads its admin kubeconfig (status.kubeconfig) on the MCE
#   2. in the hosted cluster, server-side applies kube-system/argocd-manager, an anchor
#      Secret its tokens are bound to, and a ClusterRoleBinding to the configured role
#   3. mints a bound token (TokenRequest, TOKEN_DURATION) and checks it authenticates
#   4. server-side applies the Argo CD cluster Secret cluster-<argo name> in
#      ARGO_NAMESPACE, holding that token
#
# A token is replaced once past half its life, so Argo CD never holds an expired one
# while the registrar runs. Managed Secrets whose HostedCluster is gone, being deleted
# or no longer labelled are deleted. Available is only waited for before the first
# registration: a cluster that turns unavailable or Unknown keeps its Secret, and a
# renamed one keeps the old Secret until the new one is written.
#
# Never touched: a Secret carrying ACM's label, or any cluster Secret this hook did not
# write (the day1 chart's own Job-written Secret is taken over, ACM's never). While
# another cluster Secret registers the same Argo CD name, the cluster waits.
#
# The admin kubeconfig and the tokens live only under WORK (a memory-backed emptyDir)
# and in the Argo CD Secret; nothing here prints a token or passes one as an argument.
#
#   register.sh --config     the shell-operator binding configuration
#   register.sh              one reconcile (shell-operator sets BINDING_CONTEXT_PATH)
#   register.sh --ensure F   internal: register the one cluster described in file F
#   register.sh --revoke F   internal: best-effort revocation for an orphaned Secret
set -Eeuo pipefail

ARGO_NAMESPACE=${ARGO_NAMESPACE:-}
OPT_IN_LABEL=${OPT_IN_LABEL:-redbull.io/argo-register}
ARGO_CLUSTER_NAME_PREFIX=${ARGO_CLUSTER_NAME_PREFIX-ocp4-}  # may be empty
RESYNC_CRON=${RESYNC_CRON:-"*/10 * * * *"}
TOKEN_DURATION=${TOKEN_DURATION:-168h}
CLUSTER_TIMEOUT_SECONDS=${CLUSTER_TIMEOUT_SECONDS:-120}
REQUEST_TIMEOUT=${REQUEST_TIMEOUT:-20s}
GUEST_CLUSTER_ROLE=${GUEST_CLUSTER_ROLE:-cluster-admin}
CONFIG_DIR=${CONFIG_DIR:-/etc/hc-argo-registrar}
WORK=${WORK:-/tmp/hc-argo-registrar}
KUBECTL=${KUBECTL:-kubectl}
SA_DIR=${SA_DIR:-/var/run/secrets/kubernetes.io/serviceaccount}

readonly MANAGER=hc-argo-registrar
readonly P=hc-argo-registrar.redbull.io          # annotations on the Argo CD Secrets
readonly SA=argocd-manager
readonly ANCHOR=argocd-manager-token-anchor
readonly LEGACY_TOKEN_SECRET=argocd-manager-token # the day1 chart's Job made this one
readonly BINDING_LABEL=hostedclusters-setup/argocd-manager
readonly ACM_LABEL=apps.open-cluster-management.io/acm-cluster
readonly SELF="${BASH_SOURCE[0]}"
umask 077

log() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
now() { printf '%s\n' "${HC_ARGO_REGISTRAR_NOW:-$(date +%s)}"; }

hub() { "$KUBECTL" --request-timeout="$REQUEST_TIMEOUT" "$@"; }

# kubectl drops its in-cluster fallback as soon as a flag such as --request-timeout is
# given (it then dials localhost:8080). In a pod, give it an explicit kubeconfig built
# from the ServiceAccount mount; tokenFile makes it re-read the rotating token.
hub_kubeconfig() {
    [[ -z ${KUBECONFIG:-} && -n ${KUBERNETES_SERVICE_HOST:-} && -r $SA_DIR/token ]] || return 0
    local host=$KUBERNETES_SERVICE_HOST
    [[ $host == *:* ]] && host="[$host]"
    jq -n --arg server "https://$host:${KUBERNETES_SERVICE_PORT:-443}" \
        --arg ca "$SA_DIR/ca.crt" --arg token "$SA_DIR/token" '{
      apiVersion: "v1", kind: "Config",
      clusters: [{name: "hub", cluster: {server: $server, "certificate-authority": $ca}}],
      users: [{name: "hc-argo-registrar", user: {tokenFile: $token}}],
      contexts: [{name: "hub", context: {cluster: "hub", user: "hc-argo-registrar"}}],
      "current-context": "hub"
    }' > "$WORK/hub.kubeconfig"
    export KUBECONFIG="$WORK/hub.kubeconfig"
}

# 16 hex characters of SHA-256 over stdin (sha256sum in the image, shasum on a Mac).
digest() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -c1-16
    else shasum -a 256 | cut -c1-16
    fi
}

# Run a command, at most CLUSTER_TIMEOUT_SECONDS when timeout(1) is there.
bounded() {
    if command -v timeout >/dev/null 2>&1; then timeout "$CLUSTER_TIMEOUT_SECONDS" "$@"
    else "$@"
    fi
}

# Print kubectl's output on failure, without any line that could carry a token.
redact() { grep -v -i -e token -e bearer || true; }

# ---------------------------------------------------------------------------------
# shell-operator configuration
# ---------------------------------------------------------------------------------

# What a HostedCluster event must change to start a run: the opt-in annotations,
# deletion, Available and the kubeconfig reference. Status churn starts nothing.
HC_FILTER='{
  deleting: (.metadata.deletionTimestamp != null),
  annotations: ((.metadata.annotations // {}) | with_entries(select(.key | startswith("redbull.io/argo-")))),
  available: (([.status.conditions[]? | select(.type == "Available") | .status] | first) // "Unknown"),
  kubeconfig: (.status.kubeconfig.name // "")
}'
SECRET_FILTER='{config: (.metadata.annotations["hc-argo-registrar.redbull.io/config-hash"] // "")}'

print_config() {
    [[ -n $ARGO_NAMESPACE ]] || die "ARGO_NAMESPACE is required"
    jq -n --arg argo "$ARGO_NAMESPACE" --arg label "$OPT_IN_LABEL" --arg cron "$RESYNC_CRON" \
        --arg manager "$MANAGER" --arg hcFilter "$HC_FILTER" --arg secretFilter "$SECRET_FILTER" '{
      configVersion: "v1",
      settings: {executionMinInterval: "5s", executionBurst: 1},
      kubernetes: [
        {
          name: "hostedclusters",
          apiVersion: "hypershift.openshift.io/v1beta1",
          kind: "HostedCluster",
          labelSelector: {matchLabels: {($label): "true"}},
          jqFilter: $hcFilter,
          keepFullObjectsInMemory: false,
          executeHookOnSynchronization: true,
          group: "reconcile"
        },
        {
          name: "argo-cluster-secrets",
          apiVersion: "v1",
          kind: "Secret",
          namespace: {nameSelector: {matchNames: [$argo]}},
          labelSelector: {matchLabels: {"app.kubernetes.io/managed-by": $manager}},
          jqFilter: $secretFilter,
          keepFullObjectsInMemory: false,
          executeHookOnSynchronization: true,
          group: "reconcile"
        }
      ],
      schedule: [{name: "resync", crontab: $cron}]
    }'
}

# ---------------------------------------------------------------------------------
# The plan: desired state per HostedCluster, from the live lists (pure jq)
# ---------------------------------------------------------------------------------

# Inputs: $hcs (HostedClusterList), $secrets (the cluster Secrets in ARGO_NAMESPACE),
# $role, $rules (registrar-wide guest role and its rules, [] = an existing role),
# $labels (registrar-wide Secret labels), $prefix (of the Argo CD names). Output: {clusters: [...], orphans: [...]}; an
# orphan is renamed when its HostedCluster is still opted in, under another Argo CD name.
# shellcheck disable=SC2016  # a jq program, not shell
PLAN_JQ='
def ann($k): (.metadata.annotations // {})[$k] // "";
def json_ann($k; $default):
  ann($k) as $v | if $v == "" then {ok: true, value: $default}
  else (try {ok: true, value: ($v | fromjson)} catch {ok: false, value: $default}) end;
def strmap: type == "object" and all(.[]; type == "string");
def dnsname: test("^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$") and length <= 200;

($secrets.items // []) as $all
| [$all[] | {
    name: .metadata.name,
    labels: (.metadata.labels // {}),
    dataName: ((.data.name // "") | @base64d),
    owners: ((.metadata.ownerReferences // []) | length),
    annotations: (.metadata.annotations // {})
  }] as $sec
| [($hcs.items // [])[] |
    .metadata.namespace as $ns | .metadata.name as $n
    # HostedCluster openshift-<c> is <prefix><c> in Argo CD, unless its annotation says otherwise.
    | ($n | ltrimstr("openshift-") | if startswith($prefix) then . else $prefix + . end) as $derived
    | (ann("redbull.io/argo-cluster-name") | if . == "" then $derived else . end) as $argo
    | (ann("redbull.io/argo-cluster-role") | if . == "" then $role else . end) as $r
    | json_ann("redbull.io/argo-cluster-role-rules"; (if $r == $role then $rules else [] end)) as $ru
    | json_ann("redbull.io/argo-secret-labels"; {}) as $sl
    | json_ann("redbull.io/argo-secret-annotations"; {}) as $sa
    | ([.status.conditions[]? | select(.type == "Available") | .status] | first) as $avail
    | {
        key: "\($ns)/\($n)",
        namespace: $ns,
        name: $n,
        argoName: $argo,
        secretName: "cluster-\($argo)",
        server: (ann("redbull.io/argo-server") | if . == "" then "https://kube-apiserver.\($ns)-\($n).svc:6443" else . end),
        role: $r,
        rules: $ru.value,
        labels: ($labels + (if ($sl.value | strmap) then $sl.value else {} end)),
        annotations: (if ($sa.value | strmap) then $sa.value else {} end),
        replaces: ((["\($argo)-cluster-secret", "\($argo)-application-manager-cluster-secret"]
                   + (ann("redbull.io/argo-replaces-secrets") | [splits("[ ,]+")] | map(select(. != ""))))
                   | unique),
        rotation: ann("redbull.io/argo-token-rotation"),
        deleting: (.metadata.deletionTimestamp != null),
        kubeconfig: (.status.kubeconfig.name // ""),
        available: ($avail == "True"),
        errors: ([
          (if ($argo | dnsname) then empty else "the Argo CD name \($argo | tojson) is not a lowercase DNS name of at most 200 characters (annotation redbull.io/argo-cluster-name)" end),
          (if $ru.ok then empty else "annotation redbull.io/argo-cluster-role-rules is not JSON" end),
          (if ($ru.value | type) == "array" then empty else "the cluster role rules are not a JSON array" end),
          (if ($ru.value | length) > 0 and ($r == "cluster-admin" or ($r | startswith("system:"))) then "cluster role rules would rewrite the built-in ClusterRole \($r); name a role of your own" else empty end),
          (if $sl.ok and ($sl.value | strmap) then empty else "annotation redbull.io/argo-secret-labels is not a JSON object of strings" end),
          (if $sa.ok and ($sa.value | strmap) then empty else "annotation redbull.io/argo-secret-annotations is not a JSON object of strings" end),
          (($labels + (if ($sl.value | strmap) then $sl.value else {} end)) | keys[]
            | select(. == "apps.open-cluster-management.io/acm-cluster" or . == "argocd.argoproj.io/secret-type" or . == "app.kubernetes.io/managed-by")
            | "the Secret label \(.) is reserved")
        ])
      }
  ] as $clusters
| ($clusters | map(select(.deleting | not)) | group_by(.argoName) | map(select(length > 1))
   | map({key: .[0].argoName, value: (map(.key) | join(", "))}) | from_entries) as $dups
| [$clusters[]
    | . as $c
    | ($sec | map(select(.name == $c.secretName)) | first) as $own
    | .errors += (if $dups[$c.argoName] and ($c.deleting | not) then ["the Argo CD name \($c.argoName) is used by more than one HostedCluster: \($dups[$c.argoName])"] else [] end)
    | .existing = (if $own == null then {kind: "none"}
        elif ($own.labels[$acm] // "") != "" then {kind: "acm"}
        elif $own.labels["app.kubernetes.io/managed-by"] == $manager then {kind: "ours"}
        elif $own.labels["app.kubernetes.io/managed-by"] == "hostedclusters-setup" then {kind: "legacy"}
        else {kind: "foreign"} end)
      + (if $own == null then {} else {
          owners: $own.owners,
          configHash: ($own.annotations["\($p)/config-hash"] // ""),
          issued: (($own.annotations["\($p)/token-issued"] // "0") | tonumber? // 0),
          expires: (($own.annotations["\($p)/token-expires"] // "0") | tonumber? // 0),
          rotation: ($own.annotations["\($p)/token-rotation"] // "")
        } end)
    | .blockers = [$sec[] | select(.name != $c.secretName)
        | select(.dataName == $c.argoName or (.name | IN($c.replaces[])))
        | select(.labels["app.kubernetes.io/managed-by"] != $manager or (.labels[$acm] // "") != "")
        | .name]
  ] as $planned
| ([$planned[] | select((.deleting | not) and (.argoName | dnsname)) | .secretName]) as $keep
| ([$planned[] | select(.deleting | not) | .key]) as $optedIn
| {
    clusters: $planned,
    orphans: [$sec[]
      | select(.labels["app.kubernetes.io/managed-by"] == $manager and (.labels[$acm] // "") == "")
      | select(.name | IN($keep[]) | not)
      | {secretName: .name, hostedCluster: (.annotations["\($p)/hosted-cluster"] // ""), argoName: .dataName}
      | .renamed = (.hostedCluster | IN($optedIn[]))]
  }
'

# ---------------------------------------------------------------------------------
# One cluster (run as a child under timeout: --ensure FILE)
# ---------------------------------------------------------------------------------

# kubectl as the hosted cluster's admin, through the in-MCE Service.
guest() { "$KUBECTL" --kubeconfig "$DIR/admin.kubeconfig" --server "$SERVER" --request-timeout="$REQUEST_TIMEOUT" "$@"; }

# Server-side apply of a JSON manifest from stdin.
apply_json() {
    local out
    if ! out=$("$@" apply --server-side --force-conflicts --field-manager="$MANAGER" -f - 2>&1); then
        printf '%s\n' "$out" | redact >&2
        return 1
    fi
}

# whoami with the token in $1 (a file), against SERVER with CA (base64 PEM).
whoami_with() {
    jq -n --arg server "$SERVER" --arg ca "$CA" --rawfile token "$1" '{
      apiVersion: "v1", kind: "Config",
      clusters: [{name: "hosted", cluster: {server: $server, "certificate-authority-data": $ca}}],
      users: [{name: "argocd-manager", user: {token: ($token | rtrimstr("\n"))}}],
      contexts: [{name: "hosted", context: {cluster: "hosted", user: "argocd-manager"}}],
      "current-context": "hosted"
    }' > "$DIR/token.kubeconfig"
    local who
    who=$("$KUBECTL" --kubeconfig "$DIR/token.kubeconfig" --request-timeout="$REQUEST_TIMEOUT" \
        auth whoami -o jsonpath='{.status.userInfo.username}' 2>/dev/null) || who=""
    rm -f "$DIR/token.kubeconfig"
    [[ $who == "system:serviceaccount:kube-system:$SA" ]]
}

# The exp claim of the JWT in file $1.
token_exp() {
    jq -Rr 'split(".")[1] | gsub("-"; "+") | gsub("_"; "/")
            | . + ("=" * ((4 - (length % 4)) % 4)) | @base64d | fromjson | .exp // 0' "$1" 2>/dev/null || echo 0
}

result() { jq -n --arg status "$1" --arg detail "${2:-}" --argjson expires "${3:-0}" \
    '{status: $status, detail: $detail, expires: $expires}' > "$ENTRY.result"; }

ensure() {
    ENTRY=$1
    local e; e=$(cat "$ENTRY")
    local key ns kubeconfig role rules argo secret rotation kind
    key=$(jq -r .key <<<"$e"); ns=$(jq -r .namespace <<<"$e"); kubeconfig=$(jq -r .kubeconfig <<<"$e")
    SERVER=$(jq -r .server <<<"$e"); role=$(jq -r .role <<<"$e"); rules=$(jq -c .rules <<<"$e")
    argo=$(jq -r .argoName <<<"$e"); secret=$(jq -r .secretName <<<"$e")
    rotation=$(jq -r .rotation <<<"$e"); kind=$(jq -r .existing.kind <<<"$e")
    DIR="$ENTRY.d"; mkdir -p "$DIR"
    trap 'rm -rf "$DIR"' EXIT
    fail() { log "$key: $*"; result error "$*"; exit 0; }

    # 1. the admin kubeconfig
    local b64
    b64=$(hub -n "$ns" get secret "$kubeconfig" -o jsonpath='{.data.kubeconfig}' 2>&1) \
        || fail "cannot read Secret $ns/$kubeconfig (the chart's ClusterRole grants this ServiceAccount get on it): $(printf '%s' "$b64" | head -1)"
    printf '%s' "$b64" | base64 -d > "$DIR/admin.kubeconfig" 2>/dev/null \
        || fail "Secret $ns/$kubeconfig holds no valid kubeconfig"
    unset b64
    CA=$("$KUBECTL" config view --kubeconfig "$DIR/admin.kubeconfig" --raw \
        -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' 2>/dev/null) || CA=""
    [[ -n $CA ]] || fail "the admin kubeconfig carries no certificate-authority-data"

    # 2. Argo CD's identity in the hosted cluster
    if [[ $(jq 'length' <<<"$rules") -gt 0 ]]; then
        jq -n --arg name "$role" --arg m "$MANAGER" --argjson rules "$rules" '{
          apiVersion: "rbac.authorization.k8s.io/v1", kind: "ClusterRole",
          metadata: {name: $name, labels: {"app.kubernetes.io/managed-by": $m}},
          rules: $rules}' | apply_json guest || fail "cannot apply ClusterRole $role in the hosted cluster"
    fi
    local binding="argocd-manager-$role"
    binding=${binding//:/-}
    if [[ $kind == ours && $rotation != "$(jq -r '.existing.rotation // ""' <<<"$e")" ]]; then
        # A new tokenRotation: deleting the anchor revokes every token bound to it.
        guest -n kube-system delete secret "$ANCHOR" --ignore-not-found --wait=true >/dev/null 2>&1 \
            || fail "cannot delete kube-system/$ANCHOR to rotate the token"
        log "$key: token rotation \"$rotation\": every earlier token revoked"
    fi
    jq -n --arg sa "$SA" --arg anchor "$ANCHOR" --arg role "$role" --arg binding "$binding" \
        --arg bl "$BINDING_LABEL" --arg m "$MANAGER" '{
      apiVersion: "v1", kind: "List", items: [
        {apiVersion: "v1", kind: "ServiceAccount", metadata: {name: $sa, namespace: "kube-system"}},
        {apiVersion: "v1", kind: "Secret", type: "Opaque",
         metadata: {name: $anchor, namespace: "kube-system", labels: {"app.kubernetes.io/managed-by": $m},
                    annotations: {"hc-argo-registrar.redbull.io/purpose": "argocd-manager tokens are bound to this Secret; deleting it revokes them all"}}},
        {apiVersion: "rbac.authorization.k8s.io/v1", kind: "ClusterRoleBinding",
         metadata: {name: $binding, labels: {($bl): "true", "app.kubernetes.io/managed-by": $m}},
         roleRef: {apiGroup: "rbac.authorization.k8s.io", kind: "ClusterRole", name: $role},
         subjects: [{kind: "ServiceAccount", name: $sa, namespace: "kube-system"}]}
      ]}' | apply_json guest || fail "cannot apply kube-system/$SA, its anchor Secret and binding in the hosted cluster"
    # A binding to any other role is from an earlier role: remove it, so a narrower
    # role really narrows what Argo CD may do.
    local stale b
    stale=$(guest get clusterrolebinding -l "$BINDING_LABEL=true" -o name 2>/dev/null) \
        || fail "cannot list the argocd-manager bindings in the hosted cluster"
    for b in $stale; do
        [[ ${b##*/} == "$binding" ]] && continue
        guest delete "$b" --ignore-not-found >/dev/null 2>&1 || fail "cannot remove the old binding ${b##*/}"
        log "$key: removed the old binding ${b##*/}"
    done

    # 3. the token: the current one while it is valid and short of half its life
    local t issued expires minted=false reason=""
    t=$(now); issued=$(jq -r '.existing.issued // 0' <<<"$e"); expires=$(jq -r '.existing.expires // 0' <<<"$e")
    if [[ $kind != ours ]]; then reason="first registration"
    elif [[ $rotation != "$(jq -r '.existing.rotation // ""' <<<"$e")" ]]; then reason="token rotation"
    elif (( expires <= issued || t >= issued + (expires - issued) / 2 )); then reason="past half its life"
    else
        jq -r --arg s "$secret" '.items[] | select(.metadata.name == $s) | .data.config // ""' \
            "$WORK/secrets.json" | base64 -d 2>/dev/null | jq -r '.bearerToken // ""' > "$DIR/token" 2>/dev/null || :
        if [[ ! -s $DIR/token ]] || ! whoami_with "$DIR/token"; then reason="the current token no longer authenticates"; fi
    fi
    if [[ -n $reason ]]; then
        if ! guest -n kube-system create token "$SA" --duration "$TOKEN_DURATION" \
                --bound-object-kind Secret --bound-object-name "$ANCHOR" > "$DIR/token" 2>"$DIR/err"; then
            fail "cannot request a token for kube-system/$SA: $(redact < "$DIR/err" | head -1)"
        fi
        whoami_with "$DIR/token" || fail "the new token does not authenticate against $SERVER"
        issued=$t; expires=$(token_exp "$DIR/token")
        (( expires > issued )) || fail "the new token carries no usable expiry"
        minted=true
    fi

    # 4. the Argo CD cluster Secret
    local hash; hash=$(jq -cS '{argoName, server, role, rules, labels, annotations}' <<<"$e" | digest)
    jq -n --argjson e "$e" --arg ns "$ARGO_NAMESPACE" --arg m "$MANAGER" --arg p "$P" --arg ca "$CA" \
        --rawfile token "$DIR/token" --arg issued "$issued" --arg expires "$expires" --arg hash "$hash" '{
      apiVersion: "v1", kind: "Secret", type: "Opaque",
      metadata: {
        name: $e.secretName, namespace: $ns,
        labels: ($e.labels + {"argocd.argoproj.io/secret-type": "cluster", "app.kubernetes.io/managed-by": $m}),
        annotations: ($e.annotations + {
          ($p + "/hosted-cluster"): $e.key,
          ($p + "/config-hash"): $hash,
          ($p + "/token-issued"): $issued,
          ($p + "/token-expires"): $expires,
          ($p + "/token-rotation"): $e.rotation})
      },
      data: {
        name: ($e.argoName | @base64),
        server: ($e.server | @base64),
        config: ({bearerToken: ($token | rtrimstr("\n")), tlsClientConfig: {insecure: false, caData: $ca}} | tojson | @base64)
      }}' | apply_json hub || fail "cannot apply the Argo CD cluster Secret $ARGO_NAMESPACE/$secret"
    if [[ $kind == legacy && $(jq -r '.existing.owners // 0' <<<"$e") -gt 0 ]]; then
        # The day1 chart's Job made it, owned by the Job's ServiceAccount: drop the owner
        # (once the Secret is ours) so that pruning the Job's objects does not delete it.
        hub -n "$ARGO_NAMESPACE" patch secret "$secret" --type=json \
            -p '[{"op":"remove","path":"/metadata/ownerReferences"}]' >/dev/null 2>&1 \
            || fail "cannot drop the day1 chart Job's ownership of $secret"
        log "$key: took over Secret $secret from the day1 chart's Job"
    fi

    if [[ $kind == legacy ]]; then
        # The Secret taken over held the long-lived token the day1 chart's Job made:
        # revoke it now that Argo CD holds a bound one. (Only on a takeover: elsewhere
        # that token may still serve another Argo CD.)
        if guest -n kube-system get secret "$LEGACY_TOKEN_SECRET" -o name >/dev/null 2>&1; then
            guest -n kube-system delete secret "$LEGACY_TOKEN_SECRET" --ignore-not-found >/dev/null 2>&1 \
                && log "$key: revoked the day1 Job's long-lived token kube-system/$LEGACY_TOKEN_SECRET"
        fi
    fi
    if [[ $minted == true ]]; then
        log "$key: registered as $argo ($reason), token valid until $(date -u -d "@$expires" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "$expires")"
    fi
    result registered "" "$expires"
}

# Best-effort, for an orphaned Secret whose HostedCluster still exists (opted out):
# delete the anchor (revoking every token) and the binding. --revoke FILE
revoke() {
    ENTRY=$1
    local o hc ns name
    o=$(cat "$ENTRY"); hc=$(jq -r .hostedCluster <<<"$o")
    [[ $hc == */* ]] || exit 0
    ns=${hc%%/*}; name=${hc#*/}
    DIR="$ENTRY.d"; mkdir -p "$DIR"; trap 'rm -rf "$DIR"' EXIT
    local h kubeconfig
    h=$(hub -n "$ns" get hostedclusters.hypershift.openshift.io "$name" -o json 2>/dev/null) || exit 0
    [[ $(jq -r '.metadata.deletionTimestamp // ""' <<<"$h") == "" ]] || exit 0
    kubeconfig=$(jq -r '.status.kubeconfig.name // ""' <<<"$h")
    SERVER=$(jq -r --arg d "https://kube-apiserver.$ns-$name.svc:6443" \
        '.metadata.annotations["redbull.io/argo-server"] // $d' <<<"$h")
    [[ -n $kubeconfig ]] || exit 0
    hub -n "$ns" get secret "$kubeconfig" -o jsonpath='{.data.kubeconfig}' 2>/dev/null | base64 -d > "$DIR/admin.kubeconfig" 2>/dev/null \
        || { log "$hc: no access to its admin kubeconfig any more; its tokens expire on their own"; exit 0; }
    guest -n kube-system delete secret "$ANCHOR" --ignore-not-found >/dev/null 2>&1 \
        && log "$hc: tokens revoked (kube-system/$ANCHOR deleted)"
    local b
    for b in $(guest get clusterrolebinding -l "$BINDING_LABEL=true" -o name 2>/dev/null); do
        guest delete "$b" --ignore-not-found >/dev/null 2>&1 && log "$hc: removed binding ${b##*/}"
    done
}

# ---------------------------------------------------------------------------------
# The reconcile
# ---------------------------------------------------------------------------------

metric() { # name value labels-json
    [[ -n ${METRICS_PATH:-} ]] || return 0
    jq -cn --arg n "$1" --argjson v "$2" --argjson l "$3" \
        '{name: $n, group: "clusters", set: $v, labels: $l}' >> "$METRICS_PATH"
}

reconcile() {
    [[ -n $ARGO_NAMESPACE ]] || die "ARGO_NAMESPACE is required"
    rm -rf "$WORK"; mkdir -p "$WORK"
    hub_kubeconfig

    # The full check: on the schedule (outside the group, so its binding context names
    # it) and on the first run of this container (a grouped Synchronization arrives as
    # type Group, like any event). PID 1's start time tells one container from the next.
    local verify=${VERIFY:-0} boot
    if [[ -n ${BINDING_CONTEXT_PATH:-} && -r $BINDING_CONTEXT_PATH ]] \
        && jq -e 'any(.[]; .binding == "resync" or .type == "Synchronization")' "$BINDING_CONTEXT_PATH" >/dev/null 2>&1; then
        verify=1
    fi
    boot=$(awk '{print $22}' /proc/1/stat 2>/dev/null || echo unknown)
    if [[ ! -f $WORK.started || $(cat "$WORK.started") != "$boot" ]]; then
        verify=1
        printf '%s\n' "$boot" > "$WORK.started"
    fi

    hub get hostedclusters.hypershift.openshift.io -A -l "$OPT_IN_LABEL=true" -o json > "$WORK/hcs.json" \
        || die "cannot list HostedClusters labelled $OPT_IN_LABEL=true"
    hub -n "$ARGO_NAMESPACE" get secrets -l argocd.argoproj.io/secret-type=cluster -o json > "$WORK/secrets.json" \
        || die "cannot list the cluster Secrets in $ARGO_NAMESPACE"

    local rules='[]' labels='{}'
    [[ -s $CONFIG_DIR/guest-rules.json ]] && rules=$(jq -c . "$CONFIG_DIR/guest-rules.json")
    [[ -s $CONFIG_DIR/secret-labels.json ]] && labels=$(jq -c . "$CONFIG_DIR/secret-labels.json")
    jq -n --slurpfile hcs "$WORK/hcs.json" --slurpfile secrets "$WORK/secrets.json" \
        --arg role "$GUEST_CLUSTER_ROLE" --argjson rules "$rules" --argjson labels "$labels" \
        --arg prefix "$ARGO_CLUSTER_NAME_PREFIX" \
        --arg manager "$MANAGER" --arg acm "$ACM_LABEL" --arg p "$P" \
        "\$hcs[0] as \$hcs | \$secrets[0] as \$secrets | $PLAN_JQ" > "$WORK/plan.json" \
        || die "cannot compute the plan"

    local t n i c key status reason
    t=$(now)
    n=$(jq '.clusters | length' "$WORK/plan.json")
    local registered=0 waiting=0 errors=0 pending=0 unregistered=0
    : > "$WORK/registered"
    for (( i = 0; i < n; i++ )); do
        c=$(jq -c ".clusters[$i]" "$WORK/plan.json")
        key=$(jq -r .key <<<"$c")
        [[ $(jq -r .deleting <<<"$c") == true ]] && continue
        local labels_json; labels_json=$(jq -c '{cluster: .argoName, hosted_cluster: .key}' <<<"$c")
        status=""; reason=""
        if [[ $(jq '.errors | length' <<<"$c") -gt 0 ]]; then
            jq -r --arg k "$key" '.errors[] | "\($k): not registered: \(.)"' <<<"$c"
            status=error
        else
            case $(jq -r .existing.kind <<<"$c") in
                acm)     status=waiting; reason="Secret $(jq -r .secretName <<<"$c") is ACM's (remove the GitOpsCluster that selects this cluster)" ;;
                foreign) status=waiting; reason="Secret $(jq -r .secretName <<<"$c") exists and was not written by $MANAGER or the day1 chart" ;;
            esac
            if [[ -z $status && $(jq '.blockers | length' <<<"$c") -gt 0 ]]; then
                status=waiting
                reason="another cluster Secret registers $(jq -r .argoName <<<"$c"): $(jq -r '.blockers | join(", ")' <<<"$c") (ACM's? remove the GitOpsCluster that selects this cluster)"
            fi
            [[ -n $reason ]] && log "$key: waiting: $reason"
        fi
        if [[ -z $status && $(jq -r .available <<<"$c") != true ]]; then
            status=pending
            [[ $(jq -r .existing.kind <<<"$c") == ours ]] && status=registered
            [[ $status == pending ]] && log "$key: waiting for the hosted control plane to be Available"
        fi
        if [[ -z $status ]]; then
            local need=$verify hash
            hash=$(jq -cS '{argoName, server, role, rules, labels, annotations}' <<<"$c" | digest)
            local kind issued expires
            kind=$(jq -r .existing.kind <<<"$c"); issued=$(jq -r '.existing.issued // 0' <<<"$c"); expires=$(jq -r '.existing.expires // 0' <<<"$c")
            [[ $kind != ours ]] && need=1
            [[ $(jq -r '.existing.configHash // ""' <<<"$c") != "$hash" ]] && need=1
            [[ $(jq -r '.existing.rotation // ""' <<<"$c") != "$(jq -r .rotation <<<"$c")" ]] && need=1
            (( expires <= issued || t >= issued + (expires - issued) / 2 )) && need=1
            if [[ $need == 1 ]]; then
                printf '%s\n' "$c" > "$WORK/c$i.json"
                if bounded "$SELF" --ensure "$WORK/c$i.json"; then :; else log "$key: gave up after ${CLUSTER_TIMEOUT_SECONDS}s"; fi
                if [[ -s $WORK/c$i.json.result ]]; then
                    status=$(jq -r .status "$WORK/c$i.json.result")
                    expires=$(jq -r .expires "$WORK/c$i.json.result")
                else
                    status=error
                fi
            else
                status=registered
            fi
            [[ $status == registered ]] && metric hc_argo_registrar_token_expiry_timestamp_seconds "$expires" "$labels_json"
        fi
        case $status in
            registered) registered=$((registered + 1)); printf '%s\n' "$key" >> "$WORK/registered" ;;
            waiting) waiting=$((waiting + 1)) ;;
            pending) pending=$((pending + 1)) ;; *) errors=$((errors + 1)) ;;
        esac
        for s in registered waiting pending error; do
            metric hc_argo_registrar_cluster_status "$([[ $s == "$status" ]] && echo 1 || echo 0)" \
                "$(jq -c --arg s "$s" '. + {status: $s}' <<<"$labels_json")"
        done
    done

    # Orphans: managed Secrets whose HostedCluster is gone, being deleted, or opted out;
    # or renamed, whose old Secret goes once the new name is registered. Both names use
    # one identity in the hosted cluster, so a rename revokes nothing.
    local m o sname renamed
    m=$(jq '.orphans | length' "$WORK/plan.json")
    for (( i = 0; i < m; i++ )); do
        o=$(jq -c ".orphans[$i]" "$WORK/plan.json")
        sname=$(jq -r .secretName <<<"$o"); renamed=$(jq -r .renamed <<<"$o"); key=$(jq -r .hostedCluster <<<"$o")
        if [[ $renamed == true ]] && ! grep -qxF -- "$key" "$WORK/registered"; then
            log "$key: keeps its registration as $(jq -r .argoName <<<"$o") until its new name is registered"
            continue
        fi
        if hub -n "$ARGO_NAMESPACE" delete secret "$sname" --ignore-not-found >/dev/null 2>"$WORK/err"; then
            log "$(jq -r '.hostedCluster | if . == "" then "?" else . end' <<<"$o"): unregistered $(jq -r .argoName <<<"$o") (Secret $sname deleted)"
            unregistered=$((unregistered + 1))
            [[ $renamed == true ]] && continue
            printf '%s\n' "$o" > "$WORK/o$i.json"
            bounded "$SELF" --revoke "$WORK/o$i.json" || :
        else
            log "cannot delete Secret $ARGO_NAMESPACE/$sname: $(head -1 "$WORK/err")"
        fi
    done

    log "reconciled: $registered registered, $pending pending, $waiting waiting, $errors failed, $unregistered unregistered$([[ $verify == 1 ]] && echo ' (full check)')"
    rm -rf "$WORK"
}

case ${1:-} in
    --config) print_config ;;
    --ensure) ensure "$2" ;;
    --revoke) revoke "$2" ;;
    "") reconcile ;;
    *) die "unknown argument $1" ;;
esac
