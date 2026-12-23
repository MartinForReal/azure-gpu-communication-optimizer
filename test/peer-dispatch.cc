// CPU-only: compile NVIDIA's pinned matrix reader and host dispatch in this
// test translation unit. NVCC registration requires libcudart. Actual data
// goes over host MPI. No NCCL library or driver is linked.
#include "alltoallv.cu"
#include <vector>

static constexpr int bytes = 16 << 20;
static int world, rank, sendPeer = -1, recvPeer = -1;
static const void* source;
static void* destination;
static bool grouped;
int is_main_proc = 0;
thread_local int is_main_thread = 0;

static void require(bool ok) {
  if (!ok) {
    MPI_Abort(MPI_COMM_WORLD, 1);
    std::abort();
  }
}

// Record calls made by AlltoAllvRunColl, not a second matrix parser.
ncclResult_t ncclCommCount(ncclComm_t, int* count) { *count = world; return ncclSuccess; }
ncclResult_t ncclCommUserRank(ncclComm_t, int* id) { *id = rank; return ncclSuccess; }
ncclResult_t ncclGroupStart() {
  require(!grouped && sendPeer == -1 && recvPeer == -1);
  grouped = true;
  return ncclSuccess;
}
ncclResult_t ncclSend(const void* ptr, size_t n, ncclDataType_t type, int peer, ncclComm_t, cudaStream_t) {
  require(grouped && sendPeer == -1 && n == bytes && type == ncclUint8);
  source = ptr;
  sendPeer = peer;
  return ncclSuccess;
}
ncclResult_t ncclRecv(void* ptr, size_t n, ncclDataType_t type, int peer, ncclComm_t, cudaStream_t) {
  require(grouped && recvPeer == -1 && n == bytes && type == ncclUint8);
  destination = ptr;
  recvPeer = peer;
  return ncclSuccess;
}
ncclResult_t ncclGroupEnd() {
  require(grouped && sendPeer >= 0 && recvPeer == sendPeer);
  grouped = false;
  return ncclSuccess;
}

int main(int argc, char** argv) {
  MPI_Init(&argc, &argv);
  MPI_Comm_size(MPI_COMM_WORLD, &world);
  MPI_Comm_rank(MPI_COMM_WORLD, &rank);
  require(argc == 2 && world <= 16 && static_cast<int>(strlen(argv[1])) == world);
  size_t tx, rx, count, sendOffset, recvOffset;
  AlltoAllvGetBuffSize(&tx, &rx, bytes, world);
  require(tx == bytes && rx == bytes);
  AlltoAllvGetCollByteCount(&tx, &rx, &count, &sendOffset, &recvOffset, bytes, 1, world);
  require(tx == bytes && rx == bytes && !count && !sendOffset && !recvOffset);
  std::vector<unsigned char> send(bytes, rank + 1), recv(bytes, 0);
  require(AlltoAllvRunColl(send.data(), 0, recv.data(), 0, count, ncclUint8, ncclSum, -1,
                           nullptr, nullptr, 0) == testSuccess);
  require(!grouped && sendPeer >= 0 && sendPeer < world && sendPeer != rank &&
          "0123456789abcdef"[sendPeer] == argv[1][rank] && source == send.data() && destination == recv.data());
  // Actually move and check each byte on localhost via MPI, not NCCL.
  MPI_Sendrecv(source, bytes, MPI_BYTE, sendPeer, 0, destination, bytes, MPI_BYTE,
               recvPeer, 0, MPI_COMM_WORLD, MPI_STATUS_IGNORE);
  require(std::all_of(recv.begin(), recv.end(), [](unsigned char b) { return b == recvPeer + 1; }));
  return MPI_Finalize();
}
