"""Tests of hooks/register.sh against tests/fake_kubectl.py.

What matters:

1. An Available, opted-in HostedCluster ends up as an Argo CD cluster Secret whose
   bearer token authenticates as kube-system/argocd-manager in that hosted cluster.
2. The reconcile is level-triggered and cheap: an unchanged cluster costs no call to
   the hosted cluster; a deleted Secret comes back; a token is replaced past half its
   life; a full check (resync) re-applies the guest objects but keeps a good token.
3. Opting out, or deleting the HostedCluster, removes the Secret and, when the hosted
   cluster is still there, revokes the tokens.
4. ACM's Secrets and any Secret the registrar did not write are never touched; a
   cluster waits while another Secret registers its name. The day1 chart's Job-written
   Secret is taken over cleanly.
5. Tokens never appear in the hook's output or in any command line.
"""
import base64
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "register.sh"
FAKE = ROOT / "tests" / "fake_kubectl.py"
ARGO = "openshift-gitops"
NOW = 1_800_000_000
DAY = 86_400


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def hosted_cluster(name="hc1", ns="hcp-hc1", available=True, labelled=True, annotations=None,
                   deleting=False) -> dict:
    hc_name = f"openshift-{name}"
    md = {"name": hc_name, "namespace": ns, "labels": {}, "annotations": dict(annotations or {})}
    if labelled:
        md["labels"]["redbull.io/argo-register"] = "true"
    if deleting:
        md["deletionTimestamp"] = "2026-12-26T00:00:00Z"
    return {"apiVersion": "hypershift.openshift.io/v1beta1", "kind": "HostedCluster", "metadata": md,
            "status": {"kubeconfig": {"name": f"{hc_name}-admin-kubeconfig"},
                       "conditions": [{"type": "Available", "status": "True" if available else "False"}]}}


def server_of(name="hc1", ns="hcp-hc1") -> str:
    return f"https://kube-apiserver.{ns}-openshift-{name}.svc:6443"


def admin_kubeconfig_secret(name="hc1", ns="hcp-hc1") -> dict:
    kc = {"apiVersion": "v1", "kind": "Config",
          "clusters": [{"name": "c", "cluster": {"server": f"https://api.{name}.example:6443",
                                                 "certificate-authority-data": b64(f"CA-{name}")}}],
          "users": [{"name": "admin", "user": {"client-certificate-data": "QURNSU4="}}],
          "contexts": [{"name": "c", "context": {"cluster": "c", "user": "admin"}}], "current-context": "c"}
    return {"apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": f"openshift-{name}-admin-kubeconfig", "namespace": ns, "uid": "kc"},
            "data": {"kubeconfig": b64(json.dumps(kc))}}


class Lab:
    """The fake MCE and hosted clusters, and a way to run the hook against them."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.state_file = tmp / "state.json"
        self.log_file = tmp / "calls.log"
        self.metrics = tmp / "metrics.json"
        self.now = NOW
        self.state = {"hub": {"objects": {}}, "guests": {}}
        self.save()
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "kubectl").symlink_to(FAKE)
        self.env = {"PATH": f"{bindir}:{os.environ['PATH']}", "ARGO_NAMESPACE": ARGO,
                    "FAKE_STATE": str(self.state_file), "FAKE_LOG": str(self.log_file),
                    "WORK": str(tmp / "work"), "CONFIG_DIR": str(tmp / "config"),
                    "CLUSTER_TIMEOUT_SECONDS": "30", "HOME": str(tmp)}
        (tmp / "config").mkdir()
        self.outputs: list[tuple[str, str]] = []

    def save(self):
        self.state_file.write_text(json.dumps(self.state))

    def load(self) -> dict:
        self.state = json.loads(self.state_file.read_text())
        return self.state

    @property
    def hub(self) -> dict:
        return self.load()["hub"]["objects"]

    def guest(self, name="hc1") -> dict:
        return self.load()["guests"][server_of(name)]

    def add(self, obj: dict):
        md = obj["metadata"]
        self.load()["hub"]["objects"][f"{md.get('namespace', '')}/{obj['kind']}/{md['name']}"] = obj
        self.save()

    def add_cluster(self, name="hc1", **kw):
        ns = kw.pop("ns", f"hcp-{name}")
        self.add(hosted_cluster(name, ns, **kw))
        self.add(admin_kubeconfig_secret(name, ns))
        self.load()["guests"].setdefault(server_of(name, ns), {"objects": {}, "tokens": {}})
        self.save()

    def hc(self, name="hc1") -> dict:
        return self.hub[f"hcp-{name}/HostedCluster/openshift-{name}"]

    def put_hc(self, hc: dict):
        self.add(hc)

    def argo_secret(self, argo_name="ocp4-hc1") -> dict | None:
        return self.hub.get(f"{ARGO}/Secret/cluster-{argo_name}")

    def token(self, argo_name="ocp4-hc1") -> str:
        cfg = json.loads(base64.b64decode(self.argo_secret(argo_name)["data"]["config"]))
        return cfg["bearerToken"]

    def run(self, *, verify=False, context=None, check=True, extra_env=None) -> subprocess.CompletedProcess:
        self.log_file.write_text("")
        env = dict(self.env, HC_ARGO_REGISTRAR_NOW=str(self.now), METRICS_PATH=str(self.metrics))
        self.metrics.write_text("")
        if verify:
            env["VERIFY"] = "1"
        if context is not None:
            ctx = self.tmp / "context.json"
            ctx.write_text(json.dumps(context))
            env["BINDING_CONTEXT_PATH"] = str(ctx)
        env.update(extra_env or {})
        p = subprocess.run(["bash", str(HOOK)], env=env, capture_output=True, text=True, timeout=120)
        self.outputs.append((p.stdout + p.stderr, self.log_file.read_text()))
        if check:
            assert p.returncode == 0, p.stdout + p.stderr
        return p

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log_file.read_text().splitlines() if line.startswith("[")]

    def guest_calls(self) -> list[list[str]]:
        return [c for c in self.calls() if "--server" in c]

    def metric_lines(self) -> list[dict]:
        return [json.loads(line) for line in self.metrics.read_text().splitlines() if line]

    def every_token(self) -> list[str]:
        return [t for g in self.load()["guests"].values() for t in g.get("tokens", {})]


@pytest.fixture
def lab(tmp_path):
    lab = Lab(tmp_path)
    yield lab
    # 5. no token, ever, in the hook's output or on a command line. (Applies carry the
    # Secret on stdin, which is how it reaches the API server.)
    tokens = lab.every_token()
    for output, log in lab.outputs:
        cmdlines = [line for line in log.splitlines() if line.startswith("[")]
        for t in tokens:
            assert t not in output, "a token leaked into the hook's output"
            assert not any(t in line for line in cmdlines), "a token on a command line"


def test_in_a_pod_the_hub_gets_an_explicit_kubeconfig_from_the_service_account(lab):
    # kubectl ignores its in-cluster config once --request-timeout is given.
    sa = lab.tmp / "sa"
    sa.mkdir()
    (sa / "token").write_text("projected")
    (sa / "ca.crt").write_text("ca")
    envlog = lab.tmp / "env.log"
    lab.add_cluster()
    lab.run(extra_env={"SA_DIR": str(sa), "KUBERNETES_SERVICE_HOST": "fd00::1",
                       "KUBERNETES_SERVICE_PORT": "443", "FAKE_ENV_LOG": str(envlog)})
    hub_calls = [json.loads(line) for line in envlog.read_text().splitlines()]
    hub_calls = [c for c in hub_calls if "--server" not in c["args"] and "--kubeconfig" not in c["args"]]
    assert hub_calls and {c["KUBECONFIG"] for c in hub_calls} == {str(lab.tmp / "work" / "hub.kubeconfig")}
    assert lab.argo_secret() is not None


def test_config_binds_the_opt_in_label_the_secrets_and_a_schedule(tmp_path):
    env = {"PATH": os.environ["PATH"], "ARGO_NAMESPACE": ARGO, "RESYNC_CRON": "*/5 * * * *"}
    cfg = json.loads(subprocess.run(["bash", str(HOOK), "--config"], env=env, capture_output=True,
                                    text=True, check=True).stdout)
    hcs, secrets = cfg["kubernetes"]
    assert hcs["kind"] == "HostedCluster" and hcs["labelSelector"] == {"matchLabels": {"redbull.io/argo-register": "true"}}
    assert secrets["namespace"] == {"nameSelector": {"matchNames": [ARGO]}}
    assert secrets["labelSelector"]["matchLabels"] == {"app.kubernetes.io/managed-by": "hc-argo-registrar"}
    # the schedule stays out of the group: its binding context must say "resync"
    assert cfg["schedule"] == [{"name": "resync", "crontab": "*/5 * * * *"}]
    assert {b["group"] for b in cfg["kubernetes"]} == {"reconcile"}
    assert not any(b["keepFullObjectsInMemory"] for b in cfg["kubernetes"])
    # the filter keeps status churn out: it must compile and drop unrelated fields
    hc = hosted_cluster(annotations={"unrelated": "x", "redbull.io/argo-cluster-name": "herzi"})
    hc["status"]["version"] = {"history": [1, 2, 3]}
    filtered = json.loads(subprocess.run(["jq", "-c", hcs["jqFilter"]], input=json.dumps(hc),
                                         capture_output=True, text=True, check=True).stdout)
    assert filtered == {"deleting": False, "annotations": {"redbull.io/argo-cluster-name": "herzi"},
                        "available": "True", "kubeconfig": "openshift-hc1-admin-kubeconfig"}
    missing = subprocess.run(["bash", str(HOOK), "--config"], env={"PATH": os.environ["PATH"]},
                             capture_output=True, text=True)
    assert missing.returncode != 0 and "ARGO_NAMESPACE" in missing.stderr


def test_first_registration_writes_a_working_argo_secret(lab):
    lab.add_cluster(annotations={"redbull.io/argo-secret-labels": json.dumps({"day2.gitops/mce": "mce-a"}),
                                 "redbull.io/argo-secret-annotations": json.dumps({"note": "x"})})
    p = lab.run()
    assert "registered as ocp4-hc1 (first registration)" in p.stdout
    s = lab.argo_secret()
    assert s["metadata"]["labels"] == {"argocd.argoproj.io/secret-type": "cluster",
                                       "app.kubernetes.io/managed-by": "hc-argo-registrar",
                                       "day2.gitops/mce": "mce-a"}
    ann = s["metadata"]["annotations"]
    assert ann["note"] == "x" and ann["hc-argo-registrar.redbull.io/hosted-cluster"] == "hcp-hc1/openshift-hc1"
    assert int(ann["hc-argo-registrar.redbull.io/token-issued"]) == NOW
    assert int(ann["hc-argo-registrar.redbull.io/token-expires"]) == NOW + 7 * DAY
    assert base64.b64decode(s["data"]["name"]).decode() == "ocp4-hc1"
    assert base64.b64decode(s["data"]["server"]).decode() == server_of()
    cfg = json.loads(base64.b64decode(s["data"]["config"]))
    assert cfg["tlsClientConfig"] == {"insecure": False, "caData": b64("CA-hc1")}
    # the token is a live one, bound to the anchor
    g = lab.guest()
    assert cfg["bearerToken"] in g["tokens"]
    assert g["tokens"][cfg["bearerToken"]]["anchor"] == g["objects"]["kube-system/Secret/argocd-manager-token-anchor"]["metadata"]["uid"]
    crb = g["objects"]["/ClusterRoleBinding/argocd-manager-cluster-admin"]
    assert crb["roleRef"]["name"] == "cluster-admin"
    assert crb["subjects"] == [{"kind": "ServiceAccount", "name": "argocd-manager", "namespace": "kube-system"}]
    # the guest is reached through the in-MCE Service, not the kubeconfig's public URL
    assert all(c[c.index("--server") + 1] == server_of() for c in lab.guest_calls())
    m = {(x["name"], x["labels"].get("status")): x["set"] for x in lab.metric_lines()}
    assert m[("hc_argo_registrar_cluster_status", "registered")] == 1
    assert m[("hc_argo_registrar_token_expiry_timestamp_seconds", None)] == NOW + 7 * DAY


def test_a_first_registration_leaves_another_argo_cds_long_lived_token_alone(lab):
    lab.add_cluster()
    g = lab.load()["guests"][server_of()]
    g["objects"]["kube-system/Secret/argocd-manager-token"] = {"kind": "Secret", "metadata": {
        "name": "argocd-manager-token", "namespace": "kube-system", "uid": "legacy"}}
    lab.save()
    lab.run()
    assert lab.argo_secret() is not None
    assert "kube-system/Secret/argocd-manager-token" in lab.guest()["objects"]


def test_an_unchanged_cluster_costs_no_call_to_the_hosted_cluster(lab):
    lab.add_cluster()
    lab.run()
    token = lab.token()
    lab.now += 3600
    lab.run()
    assert lab.guest_calls() == []
    assert not any("apply" in c for c in lab.calls())
    assert lab.token() == token


def test_a_full_check_reapplies_the_guest_side_but_keeps_a_good_token(lab):
    lab.add_cluster()
    lab.run()
    token = lab.token()
    # someone removed the binding in the hosted cluster
    g = lab.load()["guests"][server_of()]
    del g["objects"]["/ClusterRoleBinding/argocd-manager-cluster-admin"]
    lab.save()
    lab.now += 600
    lab.run(context=[{"binding": "resync", "type": "Schedule"}])
    assert "/ClusterRoleBinding/argocd-manager-cluster-admin" in lab.guest()["objects"]
    assert lab.token() == token
    assert not any(c[:2] == ["create", "token"] or "token" in c[:3] for c in lab.guest_calls() if "create" in c)


def test_the_first_run_of_a_container_and_the_schedule_are_full_checks(lab):
    lab.add_cluster()
    p = lab.run(context=[{"binding": "reconcile", "type": "Group"}])
    assert "(full check)" in p.stdout  # first run of this container
    p = lab.run(context=[{"binding": "reconcile", "type": "Group"}])
    assert "(full check)" not in p.stdout and lab.guest_calls() == []
    p = lab.run(context=[{"binding": "resync", "type": "Schedule"}])
    assert "(full check)" in p.stdout and lab.guest_calls()
    (lab.tmp / "work.started").write_text("another-container\n")
    p = lab.run(context=[{"binding": "reconcile", "type": "Group"}])
    assert "(full check)" in p.stdout


def test_a_token_is_replaced_past_half_its_life(lab):
    lab.add_cluster()
    lab.run()
    first = lab.token()
    lab.now += int(3.4 * DAY)
    lab.run()
    assert lab.token() == first
    lab.now += int(0.2 * DAY)  # 3.6 days of 7
    p = lab.run()
    assert "past half its life" in p.stdout
    second = lab.token()
    assert second != first
    ann = lab.argo_secret()["metadata"]["annotations"]
    assert int(ann["hc-argo-registrar.redbull.io/token-issued"]) == lab.now


def test_a_capped_token_lifetime_is_read_from_the_token(lab):
    lab.add_cluster()
    lab.load()["guests"][server_of()]["max_seconds"] = 3600
    lab.save()
    lab.run()
    assert int(lab.argo_secret()["metadata"]["annotations"]["hc-argo-registrar.redbull.io/token-expires"]) == NOW + 3600


def test_a_token_that_stopped_working_is_replaced_on_the_full_check(lab):
    lab.add_cluster()
    lab.run()
    first = lab.token()
    lab.load()["guests"][server_of()]["tokens"].clear()  # e.g. the anchor was recreated
    lab.save()
    p = lab.run(verify=True)
    assert "no longer authenticates" in p.stdout
    assert lab.token() != first


def test_a_deleted_secret_comes_back(lab):
    lab.add_cluster()
    lab.run()
    lab.load()["hub"]["objects"].pop(f"{ARGO}/Secret/cluster-ocp4-hc1")
    lab.save()
    lab.run(context=[{"binding": "argo-cluster-secrets", "type": "Event", "watchEvent": "Deleted"}])
    assert lab.argo_secret() is not None


def test_opting_out_unregisters_and_revokes(lab):
    lab.add_cluster()
    lab.run()
    token = lab.token()
    hc = lab.hc()
    hc["metadata"]["labels"] = {}
    lab.put_hc(hc)
    p = lab.run()
    assert lab.argo_secret() is None
    assert "unregistered ocp4-hc1" in p.stdout
    g = lab.guest()
    assert "kube-system/Secret/argocd-manager-token-anchor" not in g["objects"]
    assert "/ClusterRoleBinding/argocd-manager-cluster-admin" not in g["objects"]
    assert token in g["tokens"]  # the fake keeps it, but without its anchor it is dead


def test_a_deleting_hosted_cluster_is_unregistered(lab):
    lab.add_cluster()
    lab.run()
    hc = lab.hc()
    hc["metadata"]["deletionTimestamp"] = "2026-12-26T00:00:00Z"
    lab.put_hc(hc)
    lab.run()
    assert lab.argo_secret() is None


def test_a_hosted_cluster_that_is_gone_is_unregistered(lab):
    lab.add_cluster()
    lab.run()
    lab.load()["hub"]["objects"].pop("hcp-hc1/HostedCluster/openshift-hc1")
    lab.save()
    lab.run()
    assert lab.argo_secret() is None


def test_not_available_waits_without_touching_anything(lab):
    lab.add_cluster(available=False)
    p = lab.run()
    assert "waiting for the hosted control plane" in p.stdout
    assert lab.argo_secret() is None and lab.guest_calls() == []


UNAVAILABLE = {"False": [{"type": "Available", "status": "False"}],
               "Unknown": [{"type": "Available", "status": "Unknown"}], "no status": []}


@pytest.mark.parametrize("conditions", UNAVAILABLE.values(), ids=UNAVAILABLE)
def test_a_registered_cluster_that_turns_unavailable_keeps_its_secret(lab, conditions):
    lab.add_cluster()
    lab.run()
    before = lab.argo_secret()
    hc = lab.hc()
    hc["status"]["conditions"] = conditions
    lab.put_hc(hc)
    lab.now += 30 * DAY  # its token has expired meanwhile
    lab.run(verify=True)
    assert lab.argo_secret() == before and lab.guest_calls() == []
    hc["status"]["conditions"] = [{"type": "Available", "status": "True"}]
    lab.put_hc(hc)
    lab.run()
    assert lab.argo_secret() != before  # back: a fresh token at once


def rename(lab, name: str, **status) -> subprocess.CompletedProcess:
    hc = lab.hc()
    hc["metadata"]["annotations"]["redbull.io/argo-cluster-name"] = name
    hc["status"].update(status)
    lab.put_hc(hc)
    return lab.run()


def test_a_rename_moves_the_registration_and_revokes_nothing(lab):
    lab.add_cluster()
    lab.run()
    p = rename(lab, "ocp4-new")
    assert lab.argo_secret("ocp4-hc1") is None and lab.argo_secret("ocp4-new") is not None
    assert "1 registered, 0 pending, 0 waiting, 0 failed, 1 unregistered" in p.stdout
    token = lab.token("ocp4-new")
    p = lab.run(verify=True)  # the full check finds the new token working
    assert lab.token("ocp4-new") == token and "registered as" not in p.stdout


@pytest.mark.parametrize("name, status, why", [
    ("ocp4-new", {"conditions": UNAVAILABLE["Unknown"]}, "waiting for the hosted control plane"),
    ("Bad_Name", {}, "is not a lowercase DNS name"),
])
def test_a_rename_that_cannot_happen_yet_keeps_the_old_registration(lab, name, status, why):
    lab.add_cluster()
    lab.run()
    token = lab.token()
    p = rename(lab, name, **status)
    assert why in p.stdout and "keeps its registration as ocp4-hc1" in p.stdout
    assert lab.token() == token and "0 unregistered" in p.stdout
    assert "kube-system/Secret/argocd-manager-token-anchor" in lab.guest()["objects"]


def acm_secret(name: str, argo_name: str) -> dict:
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": name, "namespace": ARGO, "labels": {
            "argocd.argoproj.io/secret-type": "cluster",
            "apps.open-cluster-management.io/acm-cluster": "true"}},
        "data": {"name": b64(argo_name), "server": b64("https://api.example:6443"), "config": b64("{}")}}


def test_acm_secret_for_the_name_makes_the_cluster_wait_then_hand_over(lab):
    lab.add_cluster()
    lab.add(acm_secret("ocp4-hc1-cluster-secret", "ocp4-hc1"))
    before = lab.hub[f"{ARGO}/Secret/ocp4-hc1-cluster-secret"]
    p = lab.run()
    assert "waiting: another cluster Secret registers ocp4-hc1: ocp4-hc1-cluster-secret" in p.stdout
    assert lab.argo_secret() is None
    assert lab.hub[f"{ARGO}/Secret/ocp4-hc1-cluster-secret"] == before
    assert not any(c[:1] in (["delete"], ["patch"]) for c in lab.calls())
    # the GitOpsCluster is removed, ACM deletes its Secret
    lab.load()["hub"]["objects"].pop(f"{ARGO}/Secret/ocp4-hc1-cluster-secret")
    lab.save()
    lab.run()
    assert lab.argo_secret() is not None


def test_an_acm_secret_under_a_custom_name_also_blocks(lab):
    lab.add_cluster()
    lab.add(acm_secret("hc1-argocd-msa-cluster-secret", "ocp4-hc1"))
    lab.run()
    assert lab.argo_secret() is None


def test_acm_or_foreign_secret_with_our_name_is_never_touched(lab):
    lab.add_cluster()
    foreign = {"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": "cluster-ocp4-hc1", "namespace": ARGO, "labels": {"argocd.argoproj.io/secret-type": "cluster"}},
        "data": {"name": b64("ocp4-hc1"), "server": b64("https://elsewhere:6443"), "config": b64("{}")}}
    lab.add(foreign)
    p = lab.run()
    assert "was not written by hc-argo-registrar" in p.stdout
    assert lab.argo_secret() == foreign
    lab.add(dict(acm_secret("cluster-ocp4-hc1", "ocp4-hc1")))
    acm = lab.argo_secret()
    p = lab.run()
    assert "is ACM's" in p.stdout and lab.argo_secret() == acm


def test_the_day1_jobs_secret_is_taken_over_and_its_long_lived_token_revoked(lab):
    lab.add_cluster()
    lab.add({"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": "cluster-ocp4-hc1", "namespace": ARGO,
        "labels": {"argocd.argoproj.io/secret-type": "cluster", "app.kubernetes.io/managed-by": "hostedclusters-setup"},
        "ownerReferences": [{"apiVersion": "v1", "kind": "ServiceAccount", "name": "argo-register-hc1", "uid": "u"}]},
        "data": {"name": b64("ocp4-hc1"), "server": b64(server_of()), "config": b64('{"bearerToken":"old"}')}})
    g = lab.load()["guests"][server_of()]
    g["objects"]["kube-system/Secret/argocd-manager-token"] = {"kind": "Secret", "metadata": {
        "name": "argocd-manager-token", "namespace": "kube-system", "uid": "legacy"}}
    lab.save()
    p = lab.run()
    assert "took over Secret cluster-ocp4-hc1" in p.stdout
    s = lab.argo_secret()
    assert "ownerReferences" not in s["metadata"]
    assert s["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "hc-argo-registrar"
    assert lab.token() in lab.guest()["tokens"]
    assert "kube-system/Secret/argocd-manager-token" not in lab.guest()["objects"]


def test_a_custom_role_with_rules_replaces_the_previous_binding(lab):
    lab.add_cluster()
    lab.run()
    hc = lab.hc()
    rules = [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["get", "list", "watch"]}]
    hc["metadata"]["annotations"].update({"redbull.io/argo-cluster-role": "argocd-guardrail",
                                          "redbull.io/argo-cluster-role-rules": json.dumps(rules)})
    lab.put_hc(hc)
    token = lab.token()
    p = lab.run()
    g = lab.guest()["objects"]
    assert g["/ClusterRole/argocd-guardrail"]["rules"] == rules
    assert "/ClusterRoleBinding/argocd-manager-argocd-guardrail" in g
    assert "/ClusterRoleBinding/argocd-manager-cluster-admin" not in g
    assert "removed the old binding argocd-manager-cluster-admin" in p.stdout
    assert lab.token() == token  # a role change needs no new token


@pytest.mark.parametrize("deleted, new_token", [
    ("kube-system/ServiceAccount/argocd-manager", True),
    ("kube-system/Secret/argocd-manager-token-anchor", True),
    ("/ClusterRoleBinding/argocd-manager-argocd-guardrail", False),
    ("/ClusterRole/argocd-guardrail", False),
])
def test_what_is_deleted_in_the_hosted_cluster_comes_back_on_the_full_check(lab, deleted, new_token):
    rules = [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["get", "list", "watch"]}]
    lab.add_cluster(annotations={"redbull.io/argo-cluster-role": "argocd-guardrail",
                                 "redbull.io/argo-cluster-role-rules": json.dumps(rules)})
    lab.run()
    token = lab.token()
    del lab.load()["guests"][server_of()]["objects"][deleted]
    lab.save()
    lab.run()  # nothing on the MCE changed: not noticed yet
    assert deleted not in lab.guest()["objects"]
    lab.run(context=[{"binding": "resync", "type": "Schedule"}])
    assert deleted in lab.guest()["objects"]
    assert (lab.token() != token) == new_token
    p = lab.run(verify=True)  # and the result is stable
    assert "registered as" not in p.stdout


def test_an_existing_role_is_bound_but_never_created(lab):
    lab.add_cluster(annotations={"redbull.io/argo-cluster-role": "my-role"})
    lab.run()
    assert "/ClusterRoleBinding/argocd-manager-my-role" in lab.guest()["objects"]
    assert "/ClusterRole/my-role" not in lab.guest()["objects"]


def test_registrar_wide_rules_and_labels(lab):
    (lab.tmp / "config" / "guest-rules.json").write_text(json.dumps([{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]))
    (lab.tmp / "config" / "secret-labels.json").write_text(json.dumps({"mce": "a"}))
    lab.add_cluster()
    lab.run(extra_env={"GUEST_CLUSTER_ROLE": "argocd-fleet"})
    assert "/ClusterRole/argocd-fleet" in lab.guest()["objects"]
    assert lab.argo_secret()["metadata"]["labels"]["mce"] == "a"


def test_rules_on_a_builtin_role_are_refused(lab):
    lab.add_cluster(annotations={"redbull.io/argo-cluster-role-rules": json.dumps([{"verbs": ["*"]}])})
    p = lab.run()
    assert "would rewrite the built-in ClusterRole cluster-admin" in p.stdout
    assert lab.argo_secret() is None


def test_token_rotation_revokes_every_earlier_token(lab):
    lab.add_cluster()
    lab.run()
    first = lab.token()
    hc = lab.hc()
    hc["metadata"]["annotations"]["redbull.io/argo-token-rotation"] = "2026-12-26"
    lab.put_hc(hc)
    p = lab.run()
    assert "every earlier token revoked" in p.stdout
    g = lab.guest()
    second = lab.token()
    assert second != first
    assert g["tokens"][first]["anchor"] != g["objects"]["kube-system/Secret/argocd-manager-token-anchor"]["metadata"]["uid"]
    assert lab.argo_secret()["metadata"]["annotations"]["hc-argo-registrar.redbull.io/token-rotation"] == "2026-12-26"
    lab.run()
    assert lab.token() == second  # same value, no new rotation


def test_bad_annotations_keep_the_existing_registration(lab):
    lab.add_cluster()
    lab.run()
    token = lab.token()
    hc = lab.hc()
    hc["metadata"]["annotations"]["redbull.io/argo-secret-labels"] = "{not json"
    lab.put_hc(hc)
    p = lab.run()
    assert "not registered: annotation redbull.io/argo-secret-labels is not a JSON object of strings" in p.stdout
    assert lab.token() == token


def test_reserved_labels_are_refused(lab):
    lab.add_cluster(annotations={"redbull.io/argo-secret-labels": json.dumps(
        {"apps.open-cluster-management.io/acm-cluster": "true"})})
    p = lab.run()
    assert "the Secret label apps.open-cluster-management.io/acm-cluster is reserved" in p.stdout
    assert lab.argo_secret() is None


def test_two_hosted_clusters_with_one_argo_name_are_both_refused(lab):
    lab.add_cluster("hc1")
    lab.add_cluster("hc2", annotations={"redbull.io/argo-cluster-name": "ocp4-hc1"})
    p = lab.run()
    assert p.stdout.count("is used by more than one HostedCluster") == 2
    assert lab.argo_secret() is None


def test_one_unreachable_cluster_does_not_stop_the_others(lab):
    lab.add_cluster("hc1")
    lab.add_cluster("hc2")
    lab.load()["guests"][server_of("hc1")]["down"] = True
    lab.save()
    p = lab.run()
    assert "hcp-hc1/openshift-hc1: cannot apply" in p.stdout
    assert lab.argo_secret("ocp4-hc1") is None
    assert lab.argo_secret("ocp4-hc2") is not None
    assert "1 registered, 0 pending, 0 waiting, 1 failed" in p.stdout


def test_no_access_to_the_admin_kubeconfig_is_explained(lab):
    lab.add_cluster()
    lab.load()["hub_fail"] = ["openshift-hc1-admin-kubeconfig"]
    lab.save()
    p = lab.run()
    assert "the chart's ClusterRole grants this ServiceAccount get on it" in p.stdout


def test_a_failed_list_deletes_nothing_and_fails_the_run(lab):
    lab.add_cluster()
    lab.run()
    lab.load()["hub_fail"] = ["hostedclusters"]
    lab.save()
    p = lab.run(check=False)
    assert p.returncode != 0
    assert lab.argo_secret() is not None
    assert not any(c[:1] == ["delete"] for c in lab.calls())


def test_the_server_annotation_overrides_the_in_mce_service(lab):
    lab.add_cluster(annotations={"redbull.io/argo-server": server_of()})  # same URL, explicit
    lab.run()
    assert base64.b64decode(lab.argo_secret()["data"]["server"]).decode() == server_of()


@pytest.mark.parametrize("hc_name, prefix, expected", [
    ("openshift-hc1", "ocp4-", "ocp4-hc1"),
    ("openshift-ocp4-hc1", "ocp4-", "ocp4-hc1"),  # already prefixed
    ("hc1", "ocp4-", "ocp4-hc1"),
    ("openshift-hc1", "", "hc1"),
])
def test_the_argo_name_comes_from_the_hosted_cluster(lab, hc_name, prefix, expected):
    lab.add_cluster()
    lab.load()["hub"]["objects"].pop("hcp-hc1/HostedCluster/openshift-hc1")
    lab.save()
    hc = hosted_cluster(annotations={"redbull.io/argo-server": server_of()})
    hc["metadata"]["name"] = hc_name
    lab.put_hc(hc)
    lab.run(extra_env={"ARGO_CLUSTER_NAME_PREFIX": prefix})
    secret = lab.argo_secret(expected)
    assert secret is not None and base64.b64decode(secret["data"]["name"]).decode() == expected


def test_the_annotation_overrides_the_argo_name(lab):
    lab.add_cluster(annotations={"redbull.io/argo-cluster-name": "herzi"})
    lab.run()
    assert lab.argo_secret("herzi") is not None and lab.argo_secret() is None


def test_an_annotation_that_says_the_same_changes_nothing(lab):
    """The day1 chart used to write it always: dropping it is no rename."""
    lab.add_cluster(annotations={"redbull.io/argo-cluster-name": "ocp4-hc1"})
    lab.run()
    before = lab.argo_secret()
    hc = lab.hc()
    del hc["metadata"]["annotations"]["redbull.io/argo-cluster-name"]
    lab.put_hc(hc)
    p = lab.run()
    assert lab.argo_secret() == before and lab.guest_calls() == [] and "0 unregistered" in p.stdout
