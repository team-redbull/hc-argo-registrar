"""Rendering tests of charts/hc-argo-registrar.

What matters: one replica that never overlaps itself, a pod that runs under
OpenShift's restricted-v2 with only memory-backed scratch space, RBAC no wider than
the README says, the hook's configuration reaching it, and values that would break
every registration refused at render time.

Requirements: helm on PATH, PyYAML.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "charts" / "hc-argo-registrar"
FIXTURES = ROOT / "hack" / "chart"
NS = "hc-argo-registrar"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="needs helm")


def render(values: str = "example", *sets: str, check: bool = True):
    args = ["helm", "template", "hc-argo-registrar", str(CHART), "-n", NS,
            "-f", str(FIXTURES / f"{values}-values.yaml")]
    for s in sets:
        args += ["--set-json" if s.startswith("json:") else "--set", s.removeprefix("json:")]
    p = subprocess.run(args, capture_output=True, text=True)
    if not check:
        return p
    assert p.returncode == 0, p.stderr
    return [d for d in yaml.safe_load_all(p.stdout) if d]


def get(docs, kind, name=None):
    return next(d for d in docs if d["kind"] == kind and (name is None or d["metadata"]["name"] == name))


def env(docs) -> dict:
    c = get(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e["value"] for e in c["env"]}


def test_helm_lint_strict_on_every_example():
    for f in FIXTURES.glob("*-values.yaml"):
        p = subprocess.run(["helm", "lint", "--strict", str(CHART), "-f", str(f)], capture_output=True, text=True)
        assert p.returncode == 0, p.stdout + p.stderr


def test_one_replica_recreate_restricted_and_memory_backed():
    docs = render()
    d = get(docs, "Deployment")
    assert d["spec"]["replicas"] == 1 and d["spec"]["strategy"] == {"type": "Recreate"}
    pod = d["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert "runAsUser" not in pod["securityContext"], "OpenShift picks the UID"
    c = pod["containers"][0]
    assert c["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}}
    tmp = next(v for v in pod["volumes"] if v["name"] == "tmp")
    assert tmp["emptyDir"]["medium"] == "Memory"
    e = env(docs)
    for var in ("WORK", "HOME", "SHELL_OPERATOR_TMP_DIR", "DEBUG_UNIX_SOCKET"):
        assert e[var].startswith("/tmp"), var
    assert c["livenessProbe"]["httpGet"]["path"] == c["readinessProbe"]["httpGet"]["path"] == "/"
    assert c["image"] == "registry.example.internal:5000/team-redbull/hc-argo-registrar:0.1.0"


def test_the_hook_gets_its_configuration():
    docs = render("example", "tokenDuration=24h", "resyncCron=*/5 * * * *")
    e = env(docs)
    assert e["ARGO_NAMESPACE"] == "openshift-gitops"
    assert e["OPT_IN_LABEL"] == "redbull.io/argo-register"
    assert e["ARGO_CLUSTER_NAME_PREFIX"] == "ocp4-"
    assert e["TOKEN_DURATION"] == "24h" and e["RESYNC_CRON"] == "*/5 * * * *"
    assert e["GUEST_CLUSTER_ROLE"] == "cluster-admin"
    assert env(render("example", "argo.clusterNamePrefix="))["ARGO_CLUSTER_NAME_PREFIX"] == ""
    assert "ARGO_CLUSTER_NAME_PREFIX" not in env(render("example", "argo.clusterNamePrefix=null"))
    cm = get(docs, "ConfigMap")
    assert json.loads(cm["data"]["guest-rules.json"]) == []
    assert json.loads(cm["data"]["secret-labels.json"]) == {"day2.gitops/mce": "example-mce"}
    # a config change rolls the pod
    other = render("example", "json:secretLabels={\"x\":\"y\"}")
    def checksum(ds):
        return get(ds, "Deployment")["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
    assert checksum(docs) != checksum(other)


def test_rbac_is_only_what_the_readme_says():
    docs = render()
    cr = get(docs, "ClusterRole")
    assert cr["rules"] == [{"apiGroups": ["hypershift.openshift.io"], "resources": ["hostedclusters"],
                            "verbs": ["get", "list", "watch"]},
                           {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}]
    role = get(docs, "Role")
    assert role["metadata"]["namespace"] == "openshift-gitops"
    assert role["rules"] == [{"apiGroups": [""], "resources": ["secrets"],
                              "verbs": ["get", "list", "watch", "create", "patch", "update", "delete"]}]
    for b in (get(docs, "ClusterRoleBinding"), get(docs, "RoleBinding")):
        assert b["subjects"] == [{"kind": "ServiceAccount", "name": "hc-argo-registrar", "namespace": NS}]
    assert get(docs, "ServiceAccount")["metadata"]["name"] == "hc-argo-registrar"
    assert not any(d["kind"] in ("ClusterPolicy", "Service") for d in docs)


def test_guardrail_example_digest_kyverno_and_metrics():
    docs = render("guardrail")
    c = get(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
    assert c["image"].endswith("@sha256:" + "0" * 64)
    assert env(docs)["GUEST_CLUSTER_ROLE"] == "argocd-manager-guardrail"
    assert json.loads(get(docs, "ConfigMap")["data"]["guest-rules.json"])[0]["verbs"] == ["get", "list", "watch"]
    pol = get(docs, "ClusterPolicy")
    assert pol["spec"]["validationFailureAction"] == "Enforce"
    rules = {r["name"]: r for r in pol["spec"]["rules"]}
    assert set(rules) == {"create-own", "update-own", "delete-own"}
    for r in rules.values():
        m = r["match"]["any"][0]
        assert m["resources"]["namespaces"] == ["gitops-redbull"] and m["resources"]["kinds"] == ["Secret"]
        assert m["subjects"] == [{"kind": "ServiceAccount", "name": "hc-argo-registrar", "namespace": NS}]
    keys = [c["key"] for c in rules["update-own"]["validate"]["deny"]["conditions"]["any"]]
    assert any("request.oldObject" in k for k in keys) and all(k.startswith("{{ ") for k in keys)
    assert get(docs, "Service")["spec"]["ports"][0]["port"] == 9115


def test_values_shared_between_charts_are_accepted():
    docs = render("example", "global.env=prod", "clusterName=mce1", "json:image.tag=1.5")
    c = get(docs, "Deployment")["spec"]["template"]["spec"]["containers"][0]
    assert c["image"].endswith(":1.5")


@pytest.mark.parametrize("sets, message", [
    (["json:guest.rules=[{\"verbs\":[\"get\"]}]"], "would rewrite the built-in ClusterRole \"cluster-admin\""),
    (["json:secretLabels={\"apps.open-cluster-management.io/acm-cluster\":\"true\"}"], "secretLabels must not set"),
    (["tokenDuration=7d"], "tokenDuration 7d"),
])
def test_bad_values_are_refused(sets, message):
    p = render("example", *sets, check=False)
    assert p.returncode != 0 and message in p.stderr, p.stderr
