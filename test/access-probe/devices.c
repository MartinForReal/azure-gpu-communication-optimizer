// Synthetic devices for the process test. Never link to GPU or verbs libraries.
#include <cuda.h>
#include <infiniband/verbs.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static bool scenario(const char *name)
{
    const char *value = getenv("SCENARIO");
    return value && !strcmp(value, name);
}

// The split-Pod fixture normally has two visible devices in reverse host order.
// These are simulated driver answers, independent of the grant on stdin.
static const struct worker_pair {
    const char *gpu, *hca, *endpoint;
    unsigned char uuid_tail, guid_tail;
} worker_pairs[] = {
    {"000C:00:00.0", "mlx5_ib7", "/sys/devices/pci0108:00/0108:00:00.0", 8, 0x6c},
    {"000B:00:00.0", "mlx5_ib6", "/sys/devices/pci0107:00/0107:00:00.0", 7, 0x6b},
    {"000A:00:00.0", "mlx5_ib5", "/sys/devices/pci0106:00/0106:00:00.0", 6, 0x6a},
};
static const struct worker_pair *pair;
static unsigned char worker;

static const struct worker_pair *selected_hca(void)
{
    // Both PXN processes see the selected port, independent of CUDA ordinal.
    const char *nic = getenv("PXN_HCA");
    if (!pair || !nic)
        return pair;
    if (strcmp(nic, "7") && strcmp(nic, "6"))
        _Exit(99);
    return &worker_pairs[nic[0] == '7' ? 0 : 1];
}

// A handle distinct from the ordinal; a byte of simulated device memory.
static const CUdevice gpu = 43;
static unsigned char memory;
static CUcontext primary = (CUcontext)&memory;
static bool retained, pushed, allocated, listed, opened;
static bool verified_port, sync_memops, have_pd, have_mr, released_mr;
static int exported = -1;
static struct ibv_pd pd;
static struct ibv_mr mr;
static const uintptr_t expected_address = 0x100010000ULL;
static const size_t expected_region = 65536;

static bool registration(const char *method)
{
    const char *expected = getenv("EXPECT_METHOD");
    return expected && !strcmp(expected, method);
}

static bool testing_mr(void)
{
    return registration("cuda-pointer") || registration("dmabuf");
}

// A deliberately unaligned allocation above 4 GiB. No actual GPU address.
static CUdeviceptr allocation(void)
{
    if (scenario("overflow"))
        return UINTPTR_MAX - 127;
    return testing_mr() ? 0x100000123ULL : 123;
}

static size_t allocation_size(void)
{
    return testing_mr() ? 131072 : sizeof(memory);
}

static void check_resources(void)
{
    if (retained || pushed || allocated || listed || opened || have_pd || have_mr ||
        (testing_mr() && (scenario("matching") || scenario("pointer") || scenario("export")) && !released_mr))
        _Exit(99);
}

CUresult cuInit(unsigned int flags)
{
    atexit(check_resources);
    if (scenario("noisy") || scenario("init")) {
        puts("synthetic driver message");
        fputs("synthetic driver warning\n", stderr);
    }
    return flags || scenario("init") ? CUDA_ERROR_NOT_INITIALIZED : CUDA_SUCCESS;
}

static int fixture_size(void)
{
    return scenario("cycle") ? 3 : 2;
}

CUresult cuDeviceGetCount(int *count)
{
    *count = scenario("count-mismatch") || scenario("single") ? 1 : scenario("all") ? 8 : fixture_size();
    return scenario("count") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuDeviceGet(CUdevice *dev, int ordinal)
{
    *dev = gpu;
    if (getenv("WORKER_FIXTURE")) {
        const char *mask = getenv("CUDA_VISIBLE_DEVICES");
        const char *host = getenv("WORKER_FIXTURE");
        bool cycle = scenario("cycle");
        if (!mask || (cycle ? strcmp(mask, "6,5,7") : (strcmp(mask, "7,6") && strcmp(mask, "6,7"))) ||
            ordinal < 0 || ordinal >= fixture_size() ||
            (strcmp(host, "1") && strcmp(host, "2")))
            return CUDA_ERROR_INVALID_DEVICE;
        worker = host[0] - '0';
        pair = &worker_pairs[scenario("duplicate-gpu") ? 0 : '7' - mask[2 * ordinal]];
        return CUDA_SUCCESS;
    }
    int expected = scenario("single") ? 0 : scenario("all") ? 7 : 1;
    return ordinal != expected || scenario("get") ? CUDA_ERROR_INVALID_DEVICE : CUDA_SUCCESS;
}

CUresult cuDeviceGetUuid_v2(CUuuid *id, CUdevice dev)
{
    for (int i = 0; i < 16; i++)
        id->bytes[i] = i * 17;
    if (pair)
        *id = (CUuuid){.bytes = {[3] = worker, [6] = 0x40, [8] = (char)0x80, [15] = pair->uuid_tail}};
    if (scenario("uuid-mismatch") || (scenario("other-uuid") && pair == &worker_pairs[0]))
        id->bytes[15] ^= 1;
    if (scenario("zero-uuid-reply"))
        memset(id, 0, sizeof(*id));
    return dev != gpu || scenario("uuid") ? CUDA_ERROR_INVALID_DEVICE : CUDA_SUCCESS;
}

CUresult cuDeviceGetPCIBusId(char *id, int len, CUdevice dev)
{
    const char *bus = scenario("padded-domain") ? "00000001:AB:00.0" : "0001:AB:00.0";
    if (pair)
        bus = pair->gpu;
    if (scenario("invalid-bus"))
        bus = "not-an-address";
    snprintf(id, len, "%s", scenario("function") ? "0001:AB:00.1" : bus);
    return dev != gpu || scenario("pci") ? CUDA_ERROR_INVALID_DEVICE : CUDA_SUCCESS;
}

CUresult cuDevicePrimaryCtxRetain(CUcontext *ctx, CUdevice dev)
{
    if (dev != gpu || scenario("retain"))
        return CUDA_ERROR_INVALID_DEVICE;
    retained = true;
    *ctx = primary;
    return CUDA_SUCCESS;
}

CUresult cuCtxPushCurrent(CUcontext ctx)
{
    if (!retained || ctx != primary || scenario("push"))
        return CUDA_ERROR_INVALID_CONTEXT;
    pushed = true;
    return CUDA_SUCCESS;
}

CUresult cuCtxGetDevice(CUdevice *dev)
{
    *dev = scenario("other-device") ? gpu + 1 : gpu;
    return !pushed || scenario("current") ? CUDA_ERROR_INVALID_CONTEXT : CUDA_SUCCESS;
}

CUresult cuMemAlloc(CUdeviceptr *ptr, size_t size)
{
    if (testing_mr() && (!verified_port || !opened))
        _Exit(99);
    if (!pushed || size != allocation_size() || scenario("alloc"))
        return CUDA_ERROR_OUT_OF_MEMORY;
    allocated = true;
    *ptr = allocation();
    return CUDA_SUCCESS;
}

CUresult cuMemsetD8(CUdeviceptr ptr, unsigned char value, size_t size)
{
    if (!allocated || ptr != allocation() || size != allocation_size() || scenario("fill"))
        return CUDA_ERROR_INVALID_VALUE;
    memory = value;
    return CUDA_SUCCESS;
}

CUresult cuCtxSynchronize(void)
{
    return scenario("sync") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuMemcpyDtoH(void *dst, CUdeviceptr src, size_t size)
{
    if (!allocated || src != allocation() || size != sizeof(memory) || scenario("copy"))
        return CUDA_ERROR_INVALID_VALUE;
    *(unsigned char *)dst = memory ^ scenario("corrupt");
    return CUDA_SUCCESS;
}

CUresult cuMemFree(CUdeviceptr ptr)
{
    if (!allocated || !pushed || ptr != allocation() || have_mr ||
        (exported >= 0 && fcntl(exported, F_GETFD) >= 0))
        _Exit(99);
    allocated = false;
    return scenario("free") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuCtxPopCurrent(CUcontext *ctx)
{
    if (!pushed || allocated)
        _Exit(99);
    pushed = false;
    *ctx = scenario("other-context") ? NULL : primary;
    return scenario("pop") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuDevicePrimaryCtxRelease(CUdevice dev)
{
    if (!retained || pushed || dev != gpu)
        _Exit(99);
    retained = false;
    return scenario("release") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

static struct ibv_device decoy, hca;
static struct ibv_device *devices[] = {&decoy, &hca, NULL};
static struct ibv_context context;

CUresult cuPointerSetAttribute(const void *value, CUpointer_attribute attr, CUdeviceptr ptr)
{
    if (!registration("cuda-pointer") || !allocated || !pushed || ptr != allocation() ||
        attr != CU_POINTER_ATTRIBUTE_SYNC_MEMOPS || *(const unsigned int *)value != 1)
        _Exit(99);
    if (scenario("sync-memops"))
        return CUDA_ERROR_NOT_SUPPORTED;
    sync_memops = true;
    return CUDA_SUCCESS;
}

struct ibv_pd *ibv_alloc_pd(struct ibv_context *ctx)
{
    if (!opened || ctx != &context || !verified_port || !pushed || !allocated || have_pd)
        _Exit(99);
    if (scenario("pd") || scenario("pd-denied")) {
        errno = scenario("pd-denied") ? EACCES : ENOMEM;
        return NULL;
    }
    have_pd = true;
    errno = EACCES; // A successful call need not clear a prior error.
    return &pd;
}

static struct ibv_mr *register_region(struct ibv_pd *domain, uintptr_t address, size_t bytes, int access)
{
    if (!have_pd || domain != &pd || !pushed || !allocated || have_mr ||
        address != expected_address || bytes != expected_region ||
        access != (IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE | IBV_ACCESS_REMOTE_READ | IBV_ACCESS_REMOTE_ATOMIC))
        _Exit(99);
    if (scenario("mr") || scenario("mr-denied")) {
        errno = scenario("mr-denied") ? EPERM : EOPNOTSUPP;
        return NULL;
    }
    if (scenario("mr-unknown"))
        return NULL;
    have_mr = true;
    puts("private provider details must be suppressed");
    return &mr;
}

struct ibv_mr *(ibv_reg_mr)(struct ibv_pd *domain, void *ptr, size_t bytes, int access)
{
    if (!registration("cuda-pointer") || !sync_memops || exported != -1)
        _Exit(99);
    return register_region(domain, (uintptr_t)ptr, bytes, access);
}

CUresult cuDriverGetVersion(int *version)
{
    if (!registration("dmabuf"))
        _Exit(99);
    *version = scenario("old-driver") ? 11060 : 12080;
    return scenario("driver-query") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuDeviceGetAttribute(int *value, CUdevice_attribute attr, CUdevice dev)
{
    if (!registration("dmabuf") || dev != gpu || attr != CU_DEVICE_ATTRIBUTE_DMA_BUF_SUPPORTED)
        _Exit(99);
    *value = scenario("no-dmabuf") ? 0 : 1;
    return scenario("attr-query") ? CUDA_ERROR_UNKNOWN : CUDA_SUCCESS;
}

CUresult cuMemGetHandleForAddressRange(void *out, CUdeviceptr ptr, size_t bytes,
                                       CUmemRangeHandleType type, unsigned long long flags)
{
    if (!registration("dmabuf") || !allocated || !pushed || !have_pd || exported >= 0 ||
        ptr != expected_address || bytes != expected_region || type != CU_MEM_RANGE_HANDLE_TYPE_DMA_BUF_FD || flags)
        _Exit(99);
    if (scenario("export-failed"))
        return CUDA_ERROR_NOT_SUPPORTED;
    if (scenario("export-empty"))
        return CUDA_SUCCESS;
    exported = open("/dev/null", O_RDONLY | O_CLOEXEC);
    if (exported < 0)
        _Exit(99);
    *(int *)out = exported;
    return CUDA_SUCCESS;
}

struct ibv_mr *ibv_reg_dmabuf_mr(struct ibv_pd *domain, uint64_t offset, size_t bytes,
                                 uint64_t address, int fd, int access)
{
    if (!registration("dmabuf") || offset || fd != exported || fd < 0 || fcntl(fd, F_GETFD) < 0)
        _Exit(99);
    if (scenario("fd-close"))
        close(fd); // Force the owner's close to fail. A live MR still needs release.
    return register_region(domain, address, bytes, access);
}

int ibv_dereg_mr(struct ibv_mr *region)
{
    if (!have_mr || region != &mr || !have_pd || !pushed || !allocated)
        _Exit(99);
    if (registration("dmabuf") && !scenario("fd-close") && fcntl(exported, F_GETFD) < 0)
        _Exit(99); // Retain the backing handle until the region is released.
    if (scenario("deregister"))
        return EBUSY; // Keep MR live: no more explicit teardown is safe.
    have_mr = false;
    released_mr = true;
    return 0;
}

int ibv_dealloc_pd(struct ibv_pd *domain)
{
    if (!have_pd || domain != &pd || have_mr || !opened || (exported >= 0 && fcntl(exported, F_GETFD) >= 0))
        _Exit(99);
    if (scenario("dealloc-pd"))
        return EBUSY;
    have_pd = false;
    errno = EACCES;
    return 0;
}

struct ibv_device **ibv_get_device_list(int *count)
{
    if (scenario("list") || scenario("list-denied")) {
        errno = scenario("list") ? ENOSYS : EPERM;
        return NULL;
    }
    int n = scenario("empty-list") ? 0 : scenario("missing") ? 1 : 2;
    devices[n] = NULL;
    if (count)
        *count = n;
    listed = true;
    return devices;
}

const char *ibv_get_device_name(struct ibv_device *dev)
{
    if (pair && dev == &hca)
        return selected_hca()->hca;
    return dev == &hca || scenario("duplicate") ? "mlx5_7" : "mlx5_70";
}

void ibv_free_device_list(struct ibv_device **list)
{
    if (list != devices || !listed)
        _Exit(99);
    listed = false;
    errno = EPERM; // A later library call can overwrite the errno from open.
}

char *__wrap_realpath(const char *path, char *resolved)
{
    if (scenario("unreadable")) {
        errno = ENOENT;
        return NULL;
    }
    if (scenario("not-pci"))
        return strdup("/sys/devices/auxiliary/rdma.0");
    if (scenario("wrong-nic"))
        return strdup("/sys/devices/pci0002:00/0002:00:01.0/0002:bc:00.0");
    if (pair) {
        char expected[64];
        snprintf(expected, sizeof(expected), "/sys/class/infiniband/%s/device", selected_hca()->hca);
        return !resolved && !strcmp(path, expected) ? strdup(selected_hca()->endpoint) : NULL;
    }
    if (resolved || strcmp(path, "/sys/class/infiniband/mlx5_7/device")) {
        errno = ENOENT;
        return NULL;
    }
    const char *target = "/sys/devices/pci0002:00/0002:00:01.0/0002:bc:00.1";
    if (scenario("bridge"))
        target = "/sys/devices/pci0002:00/0002:bc:00.1/0002:cd:00.0";
    errno = EACCES; // Success does not promise to clear errno.
    return strdup(target);
}

struct ibv_context *ibv_open_device(struct ibv_device *dev)
{
    if (!listed || dev != &hca)
        _Exit(99);
    if (scenario("open") || scenario("open-denied")) {
        errno = scenario("open") ? EIO : EACCES;
        return NULL;
    }
    if (scenario("unknown-open"))
        return NULL;
    opened = true;
    return &context;
}

int ibv_close_device(struct ibv_context *ctx)
{
    if (ctx != &context || !opened || have_pd)
        _Exit(99);
    opened = false;
    return scenario("close") ? EIO : 0;
}

int ibv_query_device(struct ibv_context *ctx, struct ibv_device_attr *attr)
{
    if (!opened || ctx != &context || scenario("device"))
        return EIO;
    attr->phys_port_cnt = scenario("no-port") ? 0 : 1;
    return scenario("device-denied") ? EACCES : 0;
}

// With an ordinary ibv_context the real header's inline query calls this
// compatibility symbol with its caller's struct ibv_port_attr buffer.
int (ibv_query_port)(struct ibv_context *ctx, uint8_t port, struct _compat_ibv_port_attr *buf)
{
    if (!opened || ctx != &context || port != 1 || scenario("port"))
        return EIO;
    struct ibv_port_attr *attr = (struct ibv_port_attr *)buf;
    attr->state = scenario("down") ? IBV_PORT_DOWN : IBV_PORT_ACTIVE;
    attr->link_layer = scenario("ethernet") ? IBV_LINK_LAYER_ETHERNET : IBV_LINK_LAYER_INFINIBAND;
    if (scenario("missing-state"))
        attr->state = IBV_PORT_NOP;
    if (scenario("missing-layer"))
        attr->link_layer = IBV_LINK_LAYER_UNSPECIFIED;
    attr->gid_tbl_len = scenario("no-gids") ? 0 : 2;
    return scenario("port-denied") ? EPERM : 0;
}

int ibv_query_gid(struct ibv_context *ctx, uint8_t port, int index, union ibv_gid *gid)
{
    if (!opened || ctx != &context || port != 1 || index != 0 || scenario("gid-query"))
        return -1;
    *gid = (union ibv_gid){.raw = {0xfe, 0x80, 0, 0, 0, 0, 0, 0,
                                   0x01, 0x23, 0x45, 0x67, 0x89, 0xab, 0xcd, 0xef}};
    if (pair)
        *gid = (union ibv_gid){.raw = {0xfe, 0x80, [15] = selected_hca()->guid_tail + 100 * (worker - 1)}};
    if (scenario("prefix"))
        gid->raw[7] = 1;
    if (scenario("guid"))
        gid->raw[15] ^= 1;
    if (scenario("zero-gid"))
        memset(gid, 0, sizeof(*gid));
    if (scenario("zero-half"))
        memset(gid->raw + 8, 0, 8);
    verified_port = !scenario("guid") && !scenario("prefix") && !scenario("zero-gid") && !scenario("zero-half");
    return 0;
}
