# GPU communication locality

Placement concerns a group of machines. Device locality concerns the endpoints of one transfer.

## Language

**Fabric**:
The network scope within which an operator establishes connectivity and permission to communicate. It can include many **leaves**.
_Avoid_: Node pool, availability zone

**Leaf**:
The first network switch attached to an adapter port, identified within a **fabric** and an inventory generation.
_Avoid_: PCIe switch, physical rack

**Rail**:
A set of corresponding network links across machines. Two ports on one **rail** can connect to different **leaves**.
_Avoid_: Adapter ordinal, subnet

**Leaf group**:
Machines with the same first-switch attachment on each required **rail**, or the same single **leaf** in a shared-leaf layout.
_Avoid_: Rail profile, reachability guarantee

**Locality group**:
GPU and adapter endpoints that share a bridge in a reference topology for one machine. A group need not identify a unique pair or a physical PCIe root.
_Avoid_: NUMA node, rail

**NVLink domain**:
GPUs connected through an NVLink fabric. Depending on the platform this can extend beyond a single machine and is independent of the InfiniBand **leaf group**.
_Avoid_: IB switch group, GPU-to-NIC path
