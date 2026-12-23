"""
Verifies that a NetworkPolicy rule without a `ports` field (Kubernetes: all
ports) is enforced. Before this fix, create_allow_list_ingress/egress looped
only over the listed ports, so a port-less rule produced no allow entry,
WatchDog.split() no sub-policy, policy_check() passed vacuously, and the
policy was "added" but never opened a single SG rule - every cross-node pod
connection it allows stayed blocked (found live on the KUL cluster, where
TeaStore/Online Boutique's namespace-isolation policies list no ports).

With the fix, a port-less rule becomes one allow entry with port and protocol
None, and rule_from() shapes it like any other: the VXLAN port wherever the
traffic is encapsulated (cross-project, or --intra-project-encapsulation
vxlan), else an any-protocol, any-port rule.

Run with: python verify_portless_policy.py
"""
import os
import unittest.mock as mock

import _bootstrap
from _bootstrap import check, report_and_exit

from classes import Node, SecurityGroup, CIDR
from cluster_state import ClusterState
import network_mode
from openstackfiles.openstack_client import OpenStackClient
from security_group_module import SecurityGroupModulePNS, SecurityGroupModule
from watchdog import WatchDog
from operator_code.watcher_operator import Watcher

os.environ["OS_AUTH_URL"] = "https://example.com:5000"
os.environ["OS_APPLICATION_CREDENTIAL_ID"] = "id"
os.environ["OS_APPLICATION_CREDENTIAL_SECRET"] = "secret"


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
    network_mode.intra_project_encapsulation = network_mode.ENCAPSULATION_NATIVE
    network_mode.vxlan_port = 4789


def pol_dict(rule, direction="ingress"):
    return {
        "metadata": {"name": "isolation", "namespace": "shop"},
        "spec": {"podSelector": {"matchLabels": {"group": "shop"}}, direction: [rule]},
    }


PEER = {"podSelector": {"matchLabels": {"group": "shop"}}}

# ============================================================
# Scenario A: parsing - a port-less rule yields one all-ports allow entry
# ============================================================
print("=== Scenario A: parsing port-less ingress/egress rules ===")
reset_all()
pol_in = Watcher.create_policy_from_policy_dict(pol_dict({"from": [PEER]}))
check("port-less ingress rule yields exactly one allow entry", len(pol_in.allow) == 1)
check("its traffic is ingress, port None, protocol None",
      pol_in.allow and (pol_in.allow[0][1].direction, pol_in.allow[0][1].port, pol_in.allow[0][1].protocol) == ("ingress", None, None))
check("split() yields one sub-policy (not zero)", len(WatchDog.split(pol_in)) == 1)

pol_eg = Watcher.create_policy_from_policy_dict(pol_dict({"to": [PEER]}, direction="egress"))
check("port-less egress rule yields exactly one allow entry", len(pol_eg.allow) == 1)
check("its traffic is egress with port None", pol_eg.allow and pol_eg.allow[0][1].direction == "egress" and pol_eg.allow[0][1].port is None)

two_peers = Watcher.create_policy_from_policy_dict(pol_dict({"from": [PEER, {"podSelector": {"matchLabels": {"app": "x"}}}]}))
check("two port-less peers yield two allow entries", len(two_peers.allow) == 2)

# Regression: listed ports behave as before (one entry per port).
ported = Watcher.create_policy_from_policy_dict(
    pol_dict({"from": [PEER], "ports": [{"port": 80, "protocol": "TCP"}, {"port": 443, "protocol": "TCP"}]}))
check("listed ports still yield one entry per port", [t.port for _, t in ported.allow] == [80, 443])

# A port-less policy with a real selector passes the WatchDog checks.
check("policy_check() accepts a port-less policy with a non-empty selector", WatchDog.policy_check(pol_in))

# ============================================================
# Scenario B: rule shapes for a port-less allow entry
# ============================================================
print("\n=== Scenario B: rule_from on a port-less allow entry ===")
reset_all()
n = Node("n", project="proj-a", internal_ip="10.0.1.10")
m_same = Node("m-same", project="proj-a", internal_ip="10.0.1.11")
m_cross = Node("m-cross", project="proj-b", internal_ip="10.0.2.20")
for node in (n, m_same, m_cross):
    ClusterState.add_node(node)
sg_n = SecurityGroup(id="sg-n-id", name="SG_n", project="proj-a")
sg_m_same = SecurityGroup(id="sg-m-same-id", name="SG_m-same", project="proj-a")
sg_m_cross = SecurityGroup(id="sg-m-cross-id", name="SG_m-cross", project="proj-b")
for sg in (sg_n, sg_m_same, sg_m_cross):
    ClusterState.add_security_group(sg)

r_native = SecurityGroupModulePNS.rule_from(pol_in, n, m_same)
check("same-project, native: target is the peer's SG", r_native.target is sg_m_same)
check("same-project, native: port and protocol stay None (all traffic)",
      r_native.traffic.port is None and r_native.traffic.protocol is None)

network_mode.configure(network_mode.ENCAPSULATION_VXLAN, 4789)
r_vxlan = SecurityGroupModulePNS.rule_from(pol_in, n, m_same)
check("same-project, vxlan: VXLAN port 4789/udp", (r_vxlan.traffic.port, r_vxlan.traffic.protocol) == (4789, "udp"))
check("same-project, vxlan: same rule as for a ported policy",
      r_vxlan == SecurityGroupModulePNS.rule_from(ported, n, m_same))
network_mode.configure(network_mode.ENCAPSULATION_NATIVE, 4789)

r_cross = SecurityGroupModulePNS.rule_from(pol_in, n, m_cross)
check("cross-project: CIDR of the peer's node IP", isinstance(r_cross.target, CIDR) and r_cross.target.cidr == "10.0.2.20/32")
check("cross-project: VXLAN port 4789/udp", (r_cross.traffic.port, r_cross.traffic.protocol) == (4789, "udp"))

# ============================================================
# Scenario C: the Neutron call for a native port-less rule is all-traffic
# ============================================================
print("\n=== Scenario C: Neutron request body for an all-traffic rule ===")
neutron = mock.MagicMock()
neutron.create_security_group_rule.return_value = {"security_group_rule": {"id": "rule-1"}}
with mock.patch.object(OpenStackClient, "for_project") as for_project:
    for_project.return_value.get_neutron.return_value = neutron
    SecurityGroupModule.add_rule_to_remotes(sg_n, r_native)
body = neutron.create_security_group_rule.call_args[0][0]["security_group_rule"]
check("protocol None (any protocol)", body["protocol"] is None)
check("no port range (all ports)", body["port_range_min"] is None and body["port_range_max"] is None)
check("remote is the peer's SG", body.get("remote_group_id") == "sg-m-same-id")
check("rule recorded on the SG", r_native in sg_n.remotes)

report_and_exit()
