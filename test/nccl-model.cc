// CPU-only path model. Build against the pinned NCCL source tree, not libnccl.
#include "core.h"
#include "comm.h"
#include "graph.h"
#include "graph/topo.h"
#include "transport.h"
#include "nvmlwrap.h"
#include "graph/xml.h"
#include "env.h"
#include <cstdlib>

static_assert(NCCL_VERSION_CODE == 23207, "Expected NCCL 2.32.7 headers");
static_assert(NCCL_TOPO_UNDEF_BIT == (1 << 16), "Unexpected implicit rail/plane encoding");

// This fixture has one local host and assumes working GPU peer access.
// A null communicator skips live P2P/SHM transport probes in ComputePaths.
ncclTransport* ncclTransports[] = {nullptr};
ncclNvmlDevicePairInfo ncclNvmlDevicePairs[ncclNvmlMaxDevices][ncclNvmlMaxDevices] = {};
ncclResult_t ncclNvmlEnsureInitialized() {
  for (auto& row : ncclNvmlDevicePairs) {
    for (auto& pair : row) pair.p2pStatusRead = pair.p2pStatusWrite = NVML_P2P_STATUS_OK;
  }
  return ncclSuccess;
}

// Use compiled defaults except for the explicit cross-NIC and PXN controls.
// Pass only the PXN variable through; do not load NCCL configuration files.
static const char* crossNic = nullptr;
extern "C" bool ncclParamIsCacheDisabled(const char*) { return false; }
ncclResult_t ncclInitEnv() { return ncclSuccess; }
const char* ncclEnvPluginGetEnv(const char* key) {
  if (strcmp(key, "NCCL_CROSS_NIC") == 0) return crossNic;
  if (strcmp(key, "NCCL_PXN_DISABLE") == 0) return std::getenv(key);
  return nullptr;
}

// The device logger is not linked. Keep warnings visible without calling CUDA.
uint32_t ncclDebugLevelMask = 0;
uint64_t ncclDebugMask = 0;
thread_local int ncclDebugNoWarn = 0;
void ncclDebugLogInternal(ncclDebugLogLevel level, unsigned long, const char*, const char* function,
                          int line, const char*, ...) {
  if (level == NCCL_LOG_WARN && !ncclDebugNoWarn) fprintf(stderr, "Warning at %s:%d\n", function, line);
}

static ncclResult_t computeHostRing(ncclTopoSystem* system, ncclTopoGraph& graph) {
  // Ask for NET endpoints on just one host. Stop at search: no peer host,
  // postset, transport setup or traffic. Search weights are not measurements.
  system->inter = 1;
  NCCLCHECK(ncclTopoSearchInit(system));
  graph.pattern = NCCL_TOPO_PATTERN_RING;
  graph.minChannels = 1;
  graph.maxChannels = MAXCHANNELS / 2;
  return ncclTopoCompute(system, &graph);
}

static ncclResult_t rings(ncclTopoSystem* system) {
  ncclTopoGraph graph = {};
  NCCLCHECK(computeHostRing(system, graph));
  for (int c = 0; c < graph.nChannels; ++c) {
    int index, last;
    NCCLCHECK(ncclTopoIdToIndex(system, NET, graph.inter[2 * c], &index));
    NCCLCHECK(ncclTopoIdToNetDev(system, graph.inter[2 * c + 1], &last));
    const auto& first = system->nodes[NET].nodes[index].net;
    printf("%d %d %d %d", graph.crossNic, first.railId, first.planeId, first.dev);
    for (int i = 0; i < system->nodes[GPU].count; ++i)
      printf(" %d", graph.intra[c * system->nodes[GPU].count + i]);
    printf(" %d\n", last);
  }
  return ncclSuccess;
}

// Model channel 0 for matching-position P2P sends to eight remote peers,
// not the ring graph. Only the peer NVML indices are supplied. As in
// transport/net.cc the receive choice uses the local rank as its peer.
static ncclResult_t peerPaths(ncclTopoSystem* system) {
  system->inter = 1;
  NCCLCHECK(ncclTopoComputePaths(system, nullptr));
  ncclPeerInfo peers[16] = {};
  ncclComm comm = {};
  comm.topo = system;
  comm.peerInfo = peers;
  comm.nRanks = 16;
  for (int g = 0; g < 8; ++g) {
    const auto& gpu = system->nodes[GPU].nodes[g].gpu;
    int r = gpu.rank;
    if (r < 0 || r >= 8) return ncclInvalidArgument;
    comm.rank = r;
    peers[r].nvmlDev = gpu.dev;
    peers[8 + r].nvmlDev = r;
    int send, receive, proxy, local;
    int64_t sendId;
    ncclTopoGdrMode sendGdr;
    NCCLCHECK(ncclTopoGetNetDev(&comm, r, nullptr, 0, 8 + r, &sendId, &send, &proxy));
    NCCLCHECK(ncclTopoCheckGdr(system, r, sendId, 1, &sendGdr));
    NCCLCHECK(ncclTopoGetNetDev(&comm, r, nullptr, 0, r, nullptr, &receive, &local));
    if (local != r) return ncclInternalError;
    printf("%d %d %d %d %d %d\n", r, gpu.dev, send, proxy, receive, sendGdr);
  }
  return ncclSuccess;
}

enum class Model { Paths, Ring, Pairing, Pxn, PxnRing, Peer };

static ncclResult_t inspect(ncclTopoSystem* system, Model model) {
  bool switched = model == Model::Ring || model == Model::Peer;
  const auto& nvs = system->nodes[NVS];
  if (system->nHosts != 1 || system->nodes[GPU].count != 8 || system->nodes[NET].count != 8 ||
      nvs.count != (switched ? 1 : 0) || (switched && nvs.nodes[0].nlinks != 8)) {
    fprintf(stderr, "Expected one host, eight GPUs, eight NETs and %s\n",
            switched ? "one NVSwitch connected to all eight GPUs" : "no NVSwitch");
    return ncclInvalidArgument;
  }
  if (model == Model::Peer) return peerPaths(system);
  NCCLCHECK(ncclTopoComputePaths(system, nullptr));
  if (model == Model::Ring) return rings(system);
  for (int g = 0; g < system->nodes[GPU].count; ++g) {
    int locals[NCCL_TOPO_MAX_NODES], count, distance;
    int dev, rank = system->nodes[GPU].nodes[g].gpu.rank;
    NCCLCHECK(ncclTopoGetLocal(system, GPU, g, NET, locals, &count, &distance));
    NCCLCHECK(ncclTopoGetLocalNet(system, rank, 0, nullptr, &dev));
    printf("%d %d %s", rank, dev, topoPathTypeStr[distance]);
    for (int i = 0; i < count; ++i) {
      const auto& net = system->nodes[NET].nodes[locals[i]];
      ncclTopoGdrMode send, receive;
      NCCLCHECK(ncclTopoCheckGdr(system, rank, net.id, 1, &send));
      NCCLCHECK(ncclTopoCheckGdr(system, rank, net.id, 0, &receive));
      printf(" %d:%d:%d", net.net.dev, send, receive);
    }
    putchar('\n');
  }
  return ncclSuccess;
}

static ncclResult_t inspectPairing(ncclTopoSystem* system) {
  if (system->nHosts != 1 || system->nodes[GPU].count != 1 || system->nodes[NET].count != 1 ||
      system->nodes[NVS].count != 0) {
    fprintf(stderr, "Expected one host, one GPU, one NET and no NVSwitch\n");
    return ncclInvalidArgument;
  }
  // Model only the local rank of a two-node job. There is no second local
  // GPU for PXN and no remote topology or transport to initialize.
  system->inter = 1;
  NCCLCHECK(ncclTopoComputePaths(system, nullptr));
  const auto& gpu = system->nodes[GPU].nodes[0];
  int64_t netId;
  int dev, n;
  NCCLCHECK(ncclTopoGetLocalNet(system, gpu.gpu.rank, 0, &netId, &dev));
  NCCLCHECK(ncclTopoIdToIndex(system, NET, netId, &n));
  ncclTopoGdrMode send, receive;
  NCCLCHECK(ncclTopoCheckGdr(system, gpu.gpu.rank, netId, 1, &send));
  NCCLCHECK(ncclTopoCheckGdr(system, gpu.gpu.rank, netId, 0, &receive));
  printf("%d %d %d %s %d:%d\n", gpu.gpu.rank, gpu.gpu.dev, dev,
         topoPathTypeStr[gpu.paths[NET][n].type], send, receive);
  return ncclSuccess;
}

static ncclResult_t inspectPxnRing(ncclTopoSystem* system) {
  ncclTopoGraph graph = {};
  NCCLCHECK(computeHostRing(system, graph));
  // The two GPUs share one XML CPU, so PATH_SYS here would mean NCCL's
  // simple-order fallback, not a path found by the host search.
  if (graph.typeIntra == PATH_SYS) {
    fprintf(stderr, "PXN fixture hit the simple-order ring fallback\n");
    return ncclInternalError;
  }
  // Only the graph branch of GetNetDev is relevant: it needs topo, not a
  // real peer, a connected communicator, or the P2P (null graph) policy.
  ncclComm comm = {};
  comm.topo = system;
  int ngpus = system->nodes[GPU].count;
  for (int c = 0; c < graph.nChannels; ++c) {
    const int* local = graph.intra + c * ngpus;
    // Match connect.cc ringRecv/ringSend before inter-host postset.
    int entry = local[0], exitRank = local[ngpus - 1];
    int entryDev, exitDev, proxy;
    int64_t netId;
    ncclTopoGdrMode send;
    NCCLCHECK(ncclTopoIdToNetDev(system, graph.inter[2 * c], &entryDev));
    NCCLCHECK(ncclTopoGetNetDev(&comm, exitRank, &graph, c, /*peerRank=*/-1, &netId, &exitDev, &proxy));
    NCCLCHECK(ncclTopoCheckGdr(system, exitRank, netId, 1, &send));
    printf("%d %d %d %d %d %d %d\n", c, entry, exitRank, entryDev, exitDev, proxy, send);
  }
  return ncclSuccess;
}

static ncclResult_t inspectPxn(ncclTopoSystem* system, bool ring) {
  const auto& gpus = system->nodes[GPU];
  const auto& nets = system->nodes[NET];
  const auto& nvs = system->nodes[NVS];
  if (system->nHosts != 1 || system->nodes[CPU].count != 1 || gpus.count != 2 || nets.count != 1 ||
      nvs.count > 1 || (nvs.count == 1 && nvs.nodes[0].nlinks != 2)) {
    fprintf(stderr, "Expected one host, one CPU, two GPUs, one NET and either no NVSwitch or one with both GPUs\n");
    return ncclInvalidArgument;
  }
  system->inter = 1;
  NCCLCHECK(ncclTopoComputePaths(system, nullptr));
  if (ring) return inspectPxnRing(system);
  const auto& net = nets.nodes[0];
  for (int g = 0; g < gpus.count; ++g) {
    const auto& gpu = gpus.nodes[g];
    int rank = gpu.gpu.rank, sender;
    ncclTopoGdrMode send;
    // The intermediate rank and GDR query are send-side decisions. Read the
    // reverse path directly; the forward GDR helper is not a receive path probe.
    NCCLCHECK(ncclTopoGetIntermediateRank(system, rank, net.id, &sender));
    NCCLCHECK(ncclTopoCheckGdr(system, rank, net.id, 1, &send));
    printf("%d %d %d %s %s %d %d\n", rank, gpu.gpu.dev, net.net.dev,
           topoPathTypeStr[gpu.paths[NET][0].type], topoPathTypeStr[net.paths[GPU][g].type], sender, send);
  }
  return ncclSuccess;
}

static ncclResult_t run(const char* path, Model model) {
  ncclXml* xml = nullptr;
  ncclTopoSystem* system = nullptr;
  NCCLCHECK(xmlAlloc(&xml, NCCL_TOPO_XML_MAX_NODES));
  ncclResult_t result = ncclTopoGetXmlFromFile(path, xml, 1);
  if (result == ncclSuccess) result = ncclTopoGetSystemFromXml(xml, &system, 0);
  free(xml);
  if (result == ncclSuccess) {
    if (model == Model::Pxn || model == Model::PxnRing) result = inspectPxn(system, model == Model::PxnRing);
    else if (model == Model::Pairing) result = inspectPairing(system);
    else result = inspect(system, model);
  }
  if (system) ncclTopoFree(system);
  return result;
}

int main(int argc, char** argv) {
  if (argc == 2) return run(argv[1], Model::Paths) != ncclSuccess;
  if (argc == 3 && !strcmp(argv[2], "pairing")) return run(argv[1], Model::Pairing) != ncclSuccess;
  if (argc == 3 && !strcmp(argv[2], "pxn")) return run(argv[1], Model::Pxn) != ncclSuccess;
  if (argc == 3 && !strcmp(argv[2], "pxn-ring")) return run(argv[1], Model::PxnRing) != ncclSuccess;
  if (argc != 3 && argc != 4) return 2;
  bool peer = !strcmp(argv[2], "peer");
  if (!peer && strcmp(argv[2], "ring")) return 2;
  // 'ring' alone exercises the compiled default in a fresh process.
  if (argc == 4) {
    if (strcmp(argv[3], "0") && strcmp(argv[3], "2")) return 2;
    crossNic = argv[3];
  }
  return run(argv[1], peer ? Model::Peer : Model::Ring) != ncclSuccess;
}
