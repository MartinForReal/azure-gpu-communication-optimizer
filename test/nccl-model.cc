// CPU-only path model. Build against the pinned NCCL source tree, not libnccl.
#include "core.h"
#include "comm.h"
#include "graph.h"
#include "graph/topo.h"
#include "transport.h"
#include "nvmlwrap.h"
#include "graph/xml.h"
#include "env.h"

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

// Use compiled defaults except for the selected cross-NIC test case.
static const char* crossNic = nullptr;
extern "C" bool ncclParamIsCacheDisabled(const char*) { return false; }
ncclResult_t ncclInitEnv() { return ncclSuccess; }
const char* ncclEnvPluginGetEnv(const char* key) {
  return strcmp(key, "NCCL_CROSS_NIC") == 0 ? crossNic : nullptr;
}

// The device logger is not linked. Keep warnings visible without calling CUDA.
uint32_t ncclDebugLevelMask = 0;
uint64_t ncclDebugMask = 0;
thread_local int ncclDebugNoWarn = 0;
void ncclDebugLogInternal(ncclDebugLogLevel level, unsigned long, const char*, const char* function,
                          int line, const char*, ...) {
  if (level == NCCL_LOG_WARN && !ncclDebugNoWarn) fprintf(stderr, "Warning at %s:%d\n", function, line);
}

static ncclResult_t rings(ncclTopoSystem* system) {
  // Ask for NET endpoints on just one host. Stop at search: no peer host,
  // postset, transport setup or traffic. Search weights are not measurements.
  system->inter = 1;
  NCCLCHECK(ncclTopoSearchInit(system));
  ncclTopoGraph graph = {};
  graph.pattern = NCCL_TOPO_PATTERN_RING;
  graph.minChannels = 1;
  graph.maxChannels = MAXCHANNELS / 2;
  NCCLCHECK(ncclTopoCompute(system, &graph));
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

static ncclResult_t inspect(ncclTopoSystem* system, bool ring) {
  const auto& nvs = system->nodes[NVS];
  if (system->nHosts != 1 || system->nodes[GPU].count != 8 || system->nodes[NET].count != 8 ||
      nvs.count != (ring ? 1 : 0) || (ring && nvs.nodes[0].nlinks != 8)) {
    fprintf(stderr, "Expected one host, eight GPUs, eight NETs and %s\n",
            ring ? "one NVSwitch connected to all eight GPUs" : "no NVSwitch");
    return ncclInvalidArgument;
  }
  NCCLCHECK(ncclTopoComputePaths(system, nullptr));
  if (ring) return rings(system);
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

enum class Model { Paths, Ring, Pairing };

static ncclResult_t run(const char* path, Model model) {
  ncclXml* xml = nullptr;
  ncclTopoSystem* system = nullptr;
  NCCLCHECK(xmlAlloc(&xml, NCCL_TOPO_XML_MAX_NODES));
  ncclResult_t result = ncclTopoGetXmlFromFile(path, xml, 1);
  if (result == ncclSuccess) result = ncclTopoGetSystemFromXml(xml, &system, 0);
  free(xml);
  if (result == ncclSuccess) {
    result = model == Model::Pairing ? inspectPairing(system) : inspect(system, model == Model::Ring);
  }
  if (system) ncclTopoFree(system);
  return result;
}

int main(int argc, char** argv) {
  if (argc == 2) return run(argv[1], Model::Paths) != ncclSuccess;
  if (argc == 3 && !strcmp(argv[2], "pairing")) return run(argv[1], Model::Pairing) != ncclSuccess;
  if ((argc != 3 && argc != 4) || strcmp(argv[2], "ring")) return 2;
  // 'ring' alone exercises the compiled default in a fresh process.
  if (argc == 4) {
    if (strcmp(argv[3], "0") && strcmp(argv[3], "2")) return 2;
    crossNic = argv[3];
  }
  return run(argv[1], Model::Ring) != ncclSuccess;
}
