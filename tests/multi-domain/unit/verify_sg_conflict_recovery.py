"""
Verifies that a new pod's connections are all configured even when Neutron
rejects one rule create, which used to leave a pair of nodes permanently
unconnected:

- a rule that is already in Neutron but not in the local SG cache (SG.remotes)
  makes Neutron answer 409 "Security group rule already exists". That used to
  abort SG_config_new_pod halfway, so the connections after it were never
  added. add_rule_to_remotes now adopts the existing rule (id from the error
  message, or looked up in Neutron);
- any other failure of a new pod's configuration used to leave the pod in
  ClusterState, so kopf's retry stopped at "already exists in the cluster" and
  added nothing. handle_new_pod / handle_new_pods_batch now roll the pod back,
  so the retry configures it again;
- removing a rule that is missing from the cache but still in Neutron now
  deletes it in Neutron, instead of leaving it there to conflict later.

Found live (Experiment 4): TeaStore persistence and db on two nodes of the same
segment, the db node's ingress rule from the persistence node never created,
persistence unable to reach the db for a whole run.

Run with: python verify_sg_conflict_recovery.py
"""
import os
import unittest.mock as mock

import _bootstrap
from _bootstrap import check, report_and_exit

import network_mode
from classes import Node, SecurityGroup, CIDR, Traffic, Rule
from cluster_state import ClusterState
from watchdog import WatchDog
from security_group_module import SecurityGroupModule
from openstackfiles.openstack_client import OpenStackClient
from operator_code.watcher_operator import Watcher

os.environ["OS_AUTH_URL"] = "https://example.com:5000"
os.environ["OS_APPLICATION_CREDENTIAL_ID"] = "id"
os.environ["OS_APPLICATION_CREDENTIAL_SECRET"] = "secret"

NODES = {"n1": "10.0.0.1", "n2": "10.0.0.2", "n3": "10.0.0.3"}
SG_ID = {name: f"sg-{name}" for name in NODES}


class FakeNeutron:
    """Neutron's rule store: unique id per rule, 409 on a duplicate create (with the
    existing id in the message, like real Neutron, unless conflict_without_id),
    list filtering, delete. fail_once: rule keys whose first create fails with a
    non-conflict error."""

    def __init__(self):
        self.rules = {}  # key -> id
        self.next_id = 0
        self.fail_once = set()
        self.conflict_without_id = False

    @staticmethod
    def key(r):
        return (r["security_group_id"], r["direction"], r["protocol"].lower(), r["port_range_min"],
                r.get("remote_ip_prefix"), r.get("remote_group_id"))

    def seed(self, sg_id, remote_ip, port=4789, protocol="udp"):
        r = {"security_group_id": sg_id, "direction": "ingress", "protocol": protocol,
             "port_range_min": port, "remote_ip_prefix": remote_ip}
        return self._store(self.key(r))

    def _store(self, k):
        self.next_id += 1
        rid = f"00000000-0000-0000-0000-{self.next_id:012d}"
        self.rules[k] = rid
        return rid

    def create_security_group_rule(self, body):
        r = body["security_group_rule"]
        k = self.key(r)
        if k in self.fail_once:
            self.fail_once.discard(k)
            raise Exception("Connection reset by peer (simulated)")
        if k in self.rules:
            e = Exception("Security group rule already exists." +
                          ("" if self.conflict_without_id else f" Rule id is {self.rules[k]}."))
            e.status_code = 409
            raise e
        return {"security_group_rule": {"id": self._store(k)}}

    def list_security_group_rules(self, **f):
        out = []
        for (sg, direction, proto, port, ip, grp), rid in self.rules.items():
            r = {"id": rid, "security_group_id": sg, "direction": direction, "protocol": proto,
                 "port_range_min": port, "port_range_max": port, "ethertype": "IPv4",
                 "remote_ip_prefix": ip, "remote_group_id": grp}
            if all(r.get(k) == v for k, v in f.items()):
                out.append(r)
        return {"security_group_rules": out}

    def delete_security_group_rule(self, security_group_rule):
        for k, rid in list(self.rules.items()):
            if rid == security_group_rule:
                del self.rules[k]
                return
        raise Exception("404 rule not found (simulated)")

    def has(self, n, m):
        """SG_n admits VXLAN from node m."""
        return (SG_ID[n], "ingress", "udp", 4789, f"{NODES[m]}/32", None) in self.rules


def reset_all():
    ClusterState.map.clear()
    ClusterState.nodes.clear()
    ClusterState._nodes_by_name.clear()
    ClusterState.pods.clear()
    ClusterState.policies.clear()
    ClusterState.security_groups.clear()
    ClusterState.namespaces.clear()
    ClusterState.offenders.clear()
    OpenStackClient._instances.clear()
    OpenStackClient._credentials_by_key = None
    network_mode.configure(network_mode.ENCAPSULATION_VXLAN, 4789)
    for name, ip in NODES.items():
        ClusterState.add_node(Node(name, project="default", internal_ip=ip))
        ClusterState.add_security_group(SecurityGroup(id=SG_ID[name], name=f"SG_{name}", project="default"))


def pod(name, node):
    return Watcher.create_pod_from_pod_dict(
        {"metadata": {"name": name, "namespace": "ns", "labels": {"ag": "app"}}, "spec": {"nodeName": node}})


ISOLATION = {
    "metadata": {"name": "app-isolation", "namespace": "ns"},
    "spec": {"podSelector": {"matchLabels": {"ag": "app"}},
             "ingress": [{"from": [{"podSelector": {"matchLabels": {"ag": "app"}}}]}]},
}


def all_pairs_connected(neutron):
    missing = [(n, m) for n in NODES for m in NODES if n != m and not neutron.has(n, m)]
    if missing:
        print(f"    missing (SG_n admits m): {missing}")
    return not missing


def run(neutron, body):
    with mock.patch.object(OpenStackClient, "for_project",
                           return_value=mock.MagicMock(get_neutron=lambda: neutron)):
        return body()


# ============================================================
# A: a rule already in Neutron but not in the cache (id in the 409 message)
# ============================================================
for without_id in (False, True):
    print(f"=== A: stale Neutron rule, 409 {'without' if without_id else 'with'} the rule id ===")
    reset_all()
    neutron = FakeNeutron()
    neutron.conflict_without_id = without_id
    stale = neutron.seed(SG_ID["n2"], "10.0.0.3/32")  # SG_n2 <- n3, unknown to Grasshopper
    wd = WatchDog(PNS_scenario=True)

    def body():
        wd.handle_new_policy(Watcher.create_policy_from_policy_dict(ISOLATION))
        wd.handle_new_pod(pod("p1", "n1"))
        wd.handle_new_pod(pod("p2", "n2"))
        wd.handle_new_pod(pod("p3", "n3"))  # needs SG_n2 <- n3: conflicts
    try:
        run(neutron, body)
        raised = False
    except Exception as e:
        raised = True
        print(f"    raised: {e}")
    check("adding a pod over a stale Neutron rule does not raise", not raised)
    check("every node pair is connected", all_pairs_connected(neutron))
    cached = [r for r in ClusterState.get_security_group("SG_n2").remotes if r.target == CIDR("10.0.0.3/32")]
    check("the stale rule is adopted into the cache with its Neutron id", [r.id for r in cached] == [stale])


# ============================================================
# B: a non-conflict failure; kopf retries the same pod
# ============================================================
print("\n=== B: transient failure while configuring a new pod, then kopf's retry ===")
reset_all()
neutron = FakeNeutron()
wd = WatchDog(PNS_scenario=True)
p3 = pod("p3", "n3")


def setup():
    wd.handle_new_policy(Watcher.create_policy_from_policy_dict(ISOLATION))
    wd.handle_new_pod(pod("p1", "n1"))
    wd.handle_new_pod(pod("p2", "n2"))


run(neutron, setup)
neutron.fail_once = {(SG_ID[n], "ingress", "udp", 4789, f"{NODES[m]}/32", None)
                     for n, m in (("n3", "n1"), ("n1", "n3"))}  # one per direction: whichever loop runs first fails
try:
    run(neutron, lambda: wd.handle_new_pod(p3))
    first_raised = False
except Exception:
    first_raised = True
check("the first attempt fails (simulated Neutron error)", first_raised)
check("...and leaves p3 out of ClusterState, so a retry is not skipped", p3 not in ClusterState.get_pods())
n3 = ClusterState._nodes_by_name["n3"]
entry = ClusterState.get_map_entry(next(iter(ClusterState.get_label_sets())))
check("...and n3 is not left as a configured match node", n3 not in entry.match_nodes)
for _ in range(2):  # second fail_once key may hit the retry; kopf retries until success
    try:
        run(neutron, lambda: wd.handle_new_pod(p3))
        break
    except Exception as e:
        print(f"    retry raised: {e}")
check("after the retry p3 is tracked", p3 in ClusterState.get_pods())
check("after the retry every node pair is connected", all_pairs_connected(neutron))


# ============================================================
# C: batch path (reconciliation) rolls back the same way
# ============================================================
print("\n=== C: transient failure in handle_new_pods_batch, then the next reconcile pass ===")
reset_all()
neutron = FakeNeutron()
wd = WatchDog(PNS_scenario=True)
run(neutron, lambda: wd.handle_new_policy(Watcher.create_policy_from_policy_dict(ISOLATION)))
batch = {pod("p1", "n1"), pod("p2", "n2"), pod("p3", "n3")}
neutron.fail_once = {(SG_ID["n2"], "ingress", "udp", 4789, "10.0.0.3/32", None)}
try:
    run(neutron, lambda: wd.handle_new_pods_batch(set(batch)))
    batch_raised = False
except Exception:
    batch_raised = True
check("the batch fails (simulated Neutron error)", batch_raised)
check("...and none of its pods stay tracked", not any(p in ClusterState.get_pods() for p in batch))
run(neutron, lambda: wd.handle_new_pods_batch(set(batch)))
check("the next pass tracks all pods", all(p in ClusterState.get_pods() for p in batch))
check("the next pass connects every node pair", all_pairs_connected(neutron))


# ============================================================
# D: removing a rule missing from the cache deletes it in Neutron
# ============================================================
print("\n=== D: remove a rule that is in Neutron but not in the cache ===")
reset_all()
neutron = FakeNeutron()
neutron.seed(SG_ID["n1"], "10.0.0.2/32")
sg1 = ClusterState.get_security_group("SG_n1")
run(neutron, lambda: SecurityGroupModule.remove_rule_from_remotes(
    sg1, Rule(CIDR("10.0.0.2/32"), Traffic("ingress", 4789, "udp"))))
check("the Neutron rule is deleted", not neutron.has("n1", "n2"))
run(neutron, lambda: SecurityGroupModule.remove_rule_from_remotes(
    sg1, Rule(CIDR("10.0.0.3/32"), Traffic("ingress", 4789, "udp"))))
check("removing a rule that exists nowhere is a no-op", not neutron.rules)

report_and_exit()
