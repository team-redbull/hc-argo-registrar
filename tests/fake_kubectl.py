#!/usr/bin/env python3
"""A stand-in for kubectl, for the tests of hooks/register.sh. It keeps an MCE ("hub")
and any number of hosted clusters ("guests", keyed by API server URL) in a JSON state
file (FAKE_STATE), answers the calls the hook makes, records every call and every
manifest applied (FAKE_LOG), and never talks to a cluster.

The model is just deep enough to test behaviour, not kubectl:

  hub.objects     {"<namespace>/<Kind>/<name>": object}
  guests[server]  {"objects": {...}, "tokens": {token: {"anchor": uid, "sa": uid, "exp": n}},
                   "down": bool, "max_seconds": n}
  hub_fail        substrings: a hub call whose arguments contain one fails

A token authenticates while its guest is up, kube-system/argocd-manager and the anchor
Secret it was bound to still exist with the same uids, and it has not expired
(time is HC_ARGO_REGISTRAR_NOW, like the hook's).
"""
import base64
import json
import os
import sys
import uuid

STATE = os.environ["FAKE_STATE"]
LOG = os.environ["FAKE_LOG"]
NOW = int(os.environ.get("HC_ARGO_REGISTRAR_NOW", "1800000000"))

args = sys.argv[1:]
with open(STATE) as fh:
    state = json.load(fh)


def save() -> None:
    with open(STATE, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)


def record(stdin: str = "") -> None:
    with open(LOG, "a") as fh:
        fh.write(json.dumps(args) + "\n")
        if stdin:
            fh.write("---stdin---\n" + stdin + "\n---end---\n")


def fail(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    sys.exit(code)


def opt(flag: str) -> str | None:
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


VALUED = {"--kubeconfig", "--server", "-n", "-o", "-l", "-p", "--type", "-f", "--field-manager",
          "--duration", "--bound-object-kind", "--bound-object-name", "--request-timeout"}


def words() -> list[str]:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a in VALUED:
            skip = True
            continue
        if a.startswith("-"):
            continue
        out.append(a)
    return out


KINDS = {
    "secret": "Secret", "secrets": "Secret", "serviceaccount": "ServiceAccount",
    "clusterrolebinding": "ClusterRoleBinding", "clusterrole": "ClusterRole",
    "hostedclusters.hypershift.openshift.io": "HostedCluster", "hostedcluster": "HostedCluster",
}
CLUSTER_SCOPED = {"ClusterRoleBinding", "ClusterRole"}


def key(kind: str, ns: str, name: str) -> str:
    return f"{'' if kind in CLUSTER_SCOPED else ns}/{kind}/{name}"


def label_match(obj: dict, selector: str | None) -> bool:
    if not selector:
        return True
    labels = obj.get("metadata", {}).get("labels") or {}
    for term in selector.split(","):
        k, v = term.split("=", 1)
        if labels.get(k) != v:
            return False
    return True


def jwt(payload: dict) -> str:
    def enc(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.c2lnbmF0dXJl"


def valid(guest: dict, token: str) -> bool:
    t = guest.get("tokens", {}).get(token)
    if guest.get("down") or not t or t["exp"] <= NOW:
        return False
    objs = guest.get("objects", {})
    anchor = objs.get("kube-system/Secret/argocd-manager-token-anchor")
    sa = objs.get("kube-system/ServiceAccount/argocd-manager")
    return bool(anchor and sa) and anchor["metadata"]["uid"] == t["anchor"] and sa["metadata"]["uid"] == t["sa"]


def read_kubeconfig(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)  # the tests write kubeconfigs as JSON, which is YAML too


if os.environ.get("FAKE_ENV_LOG"):
    with open(os.environ["FAKE_ENV_LOG"], "a") as fh:
        fh.write(json.dumps({"KUBECONFIG": os.environ.get("KUBECONFIG", ""), "args": args}) + "\n")

w = words()
ns = opt("-n") or ""
kubeconfig = opt("--kubeconfig")

# --- kubectl config view (local, no cluster) -----------------------------------------
if w[:2] == ["config", "view"]:
    record()
    kc = read_kubeconfig(kubeconfig)
    print(kc["clusters"][0]["cluster"].get("certificate-authority-data", ""), end="")
    sys.exit(0)

# --- auth whoami with a token kubeconfig ----------------------------------------------
if w[:2] == ["auth", "whoami"]:
    record()
    kc = read_kubeconfig(kubeconfig)
    server = kc["clusters"][0]["cluster"]["server"]
    user = kc["users"][0]["user"]
    guest = state.get("guests", {}).get(server)
    if guest is None or guest.get("down"):
        fail(f"Unable to connect to the server: dial tcp: lookup {server}: no such host")
    if "token" in user and valid(guest, user["token"]):
        print("system:serviceaccount:kube-system:argocd-manager", end="")
        sys.exit(0)
    fail("error: You must be logged in to the server (Unauthorized)")

# --- which cluster -------------------------------------------------------------------
if kubeconfig:
    server = opt("--server")
    guest = state.setdefault("guests", {}).get(server)
    if guest is None or guest.get("down"):
        record()
        fail(f"Unable to connect to the server: dial tcp {server}: connect: connection refused")
    if not os.path.exists(kubeconfig):
        fail("error: stat kubeconfig: no such file")
    objects = guest.setdefault("objects", {})
else:
    guest = None
    for s in state.get("hub_fail", []):
        if s in " ".join(args):
            record()
            fail(f"Error from server (Forbidden): {s} is forbidden")
    objects = state.setdefault("hub", {}).setdefault("objects", {})

# --- apply ---------------------------------------------------------------------------
if "apply" in w:
    body = sys.stdin.read()
    record(body)
    assert "--server-side" in args, "the hook must apply server-side"
    doc = json.loads(body)
    for item in doc["items"] if doc.get("kind") == "List" else [doc]:
        kind = item["kind"]
        md = item["metadata"]
        k = key(kind, md.get("namespace", ""), md["name"])
        old = objects.get(k)
        new = json.loads(json.dumps(item))
        new["metadata"]["uid"] = (old or {}).get("metadata", {}).get("uid") or str(uuid.uuid4())
        if old and old["metadata"].get("ownerReferences"):
            new["metadata"]["ownerReferences"] = old["metadata"]["ownerReferences"]
        if old:  # SSA keeps fields other managers own; enough for these tests: labels
            merged = dict(old["metadata"].get("labels") or {})
            merged.update(new["metadata"].get("labels") or {})
            new["metadata"]["labels"] = merged
        objects[k] = new
    save()
    sys.exit(0)

record()

# --- create token ----------------------------------------------------------------------
if w[:2] == ["create", "token"]:
    anchor = objects.get(f"{ns}/Secret/{opt('--bound-object-name')}")
    if not anchor:
        fail('error: failed to create token: secrets "argocd-manager-token-anchor" not found')
    if f"{ns}/ServiceAccount/{w[2]}" not in objects:
        fail(f'error: failed to create token: serviceaccounts "{w[2]}" not found')
    dur = opt("--duration")
    seconds = int(dur[:-1]) * {"h": 3600, "m": 60, "s": 1}[dur[-1]]
    seconds = min(seconds, guest.get("max_seconds", seconds))
    exp = NOW + seconds
    token = jwt({"sub": f"system:serviceaccount:{ns}:{w[2]}", "exp": exp, "n": str(uuid.uuid4())})
    guest.setdefault("tokens", {})[token] = {"anchor": anchor["metadata"]["uid"], "exp": exp,
                                             "sa": objects[f"{ns}/ServiceAccount/{w[2]}"]["metadata"]["uid"]}
    save()
    print(token)
    sys.exit(0)

# --- get -----------------------------------------------------------------------------
if w[:1] == ["get"]:
    kind = KINDS[w[1]]
    out = opt("-o") or ""
    if len(w) >= 3:  # one object
        obj = objects.get(key(kind, ns, w[2]))
        if obj is None:
            fail(f'Error from server (NotFound): {w[1]} "{w[2]}" not found')
        if out == "name":
            print(f"{w[1]}/{w[2]}")
        elif out == "json":
            print(json.dumps(obj))
        elif out == "jsonpath={.data.kubeconfig}":
            print(obj.get("data", {}).get("kubeconfig", ""), end="")
        else:
            fail(f"fake kubectl: unsupported output {out!r}")
        sys.exit(0)
    # a list
    every = "-A" in args
    items = [o for k, o in sorted(objects.items())
             if k.split("/")[1] == kind and (every or kind in CLUSTER_SCOPED or k.split("/")[0] == ns)
             and label_match(o, opt("-l"))]
    if out == "name":
        for o in items:
            print(f"clusterrolebinding.rbac.authorization.k8s.io/{o['metadata']['name']}")
    else:
        print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
    sys.exit(0)

# --- delete --------------------------------------------------------------------------
if w[:1] == ["delete"]:
    if len(w) == 2:  # kind.group/name, as `get -o name` prints it
        kind_word, name = w[1].split("/", 1)
        kind = KINDS[kind_word.split(".")[0]]
    else:
        kind, name = KINDS[w[1]], w[2]
    k = key(kind, ns, name)
    if k not in objects and "--ignore-not-found" not in args:
        fail(f'Error from server (NotFound): "{name}" not found')
    objects.pop(k, None)
    save()
    sys.exit(0)

# --- patch (only: remove ownerReferences) ---------------------------------------------
if w[:1] == ["patch"]:
    obj = objects.get(key(KINDS[w[1]], ns, w[2]))
    if obj is None:
        fail(f'Error from server (NotFound): "{w[2]}" not found')
    ops = json.loads(opt("-p"))
    assert ops == [{"op": "remove", "path": "/metadata/ownerReferences"}], ops
    obj["metadata"].pop("ownerReferences", None)
    save()
    sys.exit(0)

fail(f"fake kubectl: unsupported call {args}")
