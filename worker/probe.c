// One rank, in its final device view. No caller-selected paths or provider output.
#define _GNU_SOURCE
#include <cuda.h>
#include <infiniband/verbs.h>
#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum {
    INPUT = 10, CUDA_QUERY = 11, CUDA_COUNT = 12, GPU_ID = 13, CUDA_ACCESS = 14,
    VERBS_LIST = 15, HCA_MISSING = 16, DENIED = 17, VERBS_QUERY = 18,
    PORT_INACTIVE = 19, GID_MISMATCH = 20, NIC_PCI = 21, CLEANUP = 22,
    GID_UNKNOWN = 23, NIC_MISMATCH = 24,
    PD_FAILED = 25, MR_FAILED = 26, SYNC_MEMOPS_FAILED = 27,
    DMABUF_UNAVAILABLE = 28, EXPORT_FAILED = 29, CLEANUP_POLICY = 30,
};

enum method { BASIC, CUDA_POINTER, DMA_BUF };

struct grant {
    int count, ordinal;
    enum method method;
    const char *gpu_pci, *nic_pci, *adapter;
    unsigned char uuid[16];
    union ibv_gid gid;
};

static const char hex[] = "0123456789abcdef";
static const unsigned char zero[16] = {0};

static bool pci(const char *s)
{
    return strlen(s) == 12 && strspn(s, hex) == 4 && s[4] == ':' &&
           strspn(s + 5, hex) == 2 && s[7] == ':' && s[8] <= '1' &&
           strspn(s + 8, hex) == 2 && s[10] == '.' && s[11] >= '0' && s[11] <= '7';
}

// Decode in display order: 16 bytes for a GPU UUID, 8 for a port GUID.
static bool identity(const char *s, unsigned char *out, int bytes)
{
    bool nonzero = false;
    for (int i = 0; i < bytes; i++, s += 2) {
        if (bytes == 16 && (i == 4 || i == 6 || i == 8 || i == 10) && *s++ != '-')
            return false;
        // Under _GNU_SOURCE glibc can bind sscanf to a newer C23 ABI.
        // These are exactly two ASCII hex digits, not a general number.
        if (!s[0] || !s[1])
            return false;
        const char *hi = strchr(hex, tolower((unsigned char)s[0]));
        const char *lo = strchr(hex, tolower((unsigned char)s[1]));
        if (!hi || !lo)
            return false;
        out[i] = (unsigned char)((hi - hex) * 16 + (lo - hex));
        nonzero |= out[i] != 0;
    }
    return nonzero && !*s;
}

static bool parse(char *line, struct grant *g)
{
    char *field[8];
    for (int i = 0; i < 8; i++) {
        field[i] = strsep(&line, " ");
        if (!field[i] || !*field[i])
            return false;
    }
    if (line || field[0][1] || field[1][1])
        return false;
    g->count = field[0][0] - '0';
    g->ordinal = field[1][0] - '0';
    g->gpu_pci = field[2];
    g->nic_pci = field[4];
    g->adapter = field[5];
    if (!isalpha((unsigned char)*g->adapter) || strlen(g->adapter) > 15)
        return false;
    for (const unsigned char *p = (const unsigned char *)g->adapter; *p; p++)
        if (!isalnum(*p) && !strchr("_.-", *p))
            return false;
    return g->count >= 1 && g->count <= 8 && g->ordinal >= 0 && g->ordinal < g->count &&
           pci(g->gpu_pci) && pci(g->nic_pci) && !strncmp(field[3], "GPU-", 4) &&
           identity(field[3] + 4, g->uuid, 16) && !strcmp(field[6], "1") &&
           strspn(field[7], hex) == 16 && identity(field[7], g->gid.raw + 8, 8);
}

static int verbs_error(int error, int fallback)
{
    return error == EPERM || error == EACCES ? DENIED : fallback;
}

// One small private region inside a fresh allocation. Use the base access
// flags of NCCL 2.32.7 NET/IB (src/transport/net_ib/reg.cc:28-46). Never
// create a QP, exchange keys, post work, or touch application buffers.
enum { REGION = 65536, MR_ACCESS = IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE |
                                 IBV_ACCESS_REMOTE_READ | IBV_ACCESS_REMOTE_ATOMIC };

struct region {
    struct ibv_mr *mr;
    int fd;
};

static int register_dmabuf(struct ibv_pd *pd, CUdevice dev, uintptr_t address, struct region *region)
{
#ifdef AGCO_NO_DMABUF
    (void)pd;
    (void)dev;
    (void)address;
    (void)region;
    return DMABUF_UNAVAILABLE;
#else
    // Do not make the newer symbols load-time dependencies for ordinary
    // access or pointer registration. Use the providers already in this process.
    __typeof__(&cuMemGetHandleForAddressRange) export_fd = dlsym(RTLD_DEFAULT, "cuMemGetHandleForAddressRange");
    __typeof__(&ibv_reg_dmabuf_mr) reg = dlvsym(RTLD_DEFAULT, "ibv_reg_dmabuf_mr", "IBVERBS_1.12");
    int version = 0, supported = 0;
    if (!export_fd || !reg || cuDriverGetVersion(&version) != CUDA_SUCCESS || version < 11070 ||
        cuDeviceGetAttribute(&supported, CU_DEVICE_ATTRIBUTE_DMA_BUF_SUPPORTED, dev) != CUDA_SUCCESS || supported != 1)
        return DMABUF_UNAVAILABLE;

    int fd = -1;
    if (export_fd(&fd, address, REGION, CU_MEM_RANGE_HANDLE_TYPE_DMA_BUF_FD, 0) != CUDA_SUCCESS || fd < 0)
        return EXPORT_FAILED;
    region->fd = fd;
    errno = 0;
    region->mr = reg(pd, 0, REGION, address, fd, MR_ACCESS);
    return region->mr ? 0 : verbs_error(errno, MR_FAILED);
#endif
}

static int register_buffer(struct ibv_context *ctx, CUdevice dev, CUdeviceptr base, enum method method)
{
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0 || REGION % page || !base || base > UINTPTR_MAX - 2 * REGION)
        return CUDA_ACCESS;
    uintptr_t address = (base + REGION - 1) & ~(uintptr_t)(REGION - 1);
    errno = 0;
    struct ibv_pd *pd = ibv_alloc_pd(ctx);
    if (!pd)
        return verbs_error(errno, PD_FAILED);
    struct region region = {.fd = -1};
    int result;
    if (method == DMA_BUF) {
        result = register_dmabuf(pd, dev, address, &region);
    } else {
        unsigned int sync = 1;
        result = SYNC_MEMOPS_FAILED;
        if (cuPointerSetAttribute(&sync, CU_POINTER_ATTRIBUTE_SYNC_MEMOPS, base) == CUDA_SUCCESS) {
            errno = 0;
            region.mr = ibv_reg_mr(pd, (void *)address, REGION, MR_ACCESS);
            result = region.mr ? 0 : verbs_error(errno, MR_FAILED);
        }
    }
    // The one-shot child must not free a still-registered buffer or close
    // its live dependencies. Fail without a success reply on teardown error.
    if (region.mr && ibv_dereg_mr(region.mr))
        _Exit(CLEANUP);
    if (region.fd >= 0 && close(region.fd))
        result = CLEANUP;
    if (ibv_dealloc_pd(pd))
        _Exit(CLEANUP);
    return result;
}

static int check_memory(CUdevice dev, struct ibv_context *ctx, enum method method)
{
    CUcontext primary, popped;
    CUdevice current;
    CUdeviceptr ptr;
    unsigned char byte = 0;
    size_t bytes = ctx ? 2 * REGION : sizeof(byte);
    int result = CUDA_ACCESS;

    if (cuDevicePrimaryCtxRetain(&primary, dev) != CUDA_SUCCESS)
        return CUDA_ACCESS;
    if (cuCtxPushCurrent(primary) == CUDA_SUCCESS) {
        if (cuCtxGetDevice(&current) == CUDA_SUCCESS && current == dev &&
            cuMemAlloc(&ptr, bytes) == CUDA_SUCCESS) {
            if (cuMemsetD8(ptr, 0xa5, bytes) == CUDA_SUCCESS &&
                cuCtxSynchronize() == CUDA_SUCCESS &&
                cuMemcpyDtoH(&byte, ptr, sizeof(byte)) == CUDA_SUCCESS && byte == 0xa5)
                result = ctx ? register_buffer(ctx, dev, ptr, method) : 0;
            if (cuMemFree(ptr) != CUDA_SUCCESS)
                result = CLEANUP;
        }
        if (cuCtxPopCurrent(&popped) != CUDA_SUCCESS || popped != primary)
            result = CLEANUP;
    }
    if (cuDevicePrimaryCtxRelease(dev) != CUDA_SUCCESS)
        result = CLEANUP;
    return result;
}

static int check_visible_gpu_count(int expected)
{
    int count;
    if (cuInit(0) != CUDA_SUCCESS || cuDeviceGetCount(&count) != CUDA_SUCCESS)
        return CUDA_QUERY;
    return count == expected ? 0 : CUDA_COUNT;
}

struct visible_gpu {
    CUdevice dev;
    CUuuid uuid;
    char pci[13];
};

static int read_gpu(int ordinal, struct visible_gpu *gpu)
{
    char bus[32] = {0};
    if (cuDeviceGet(&gpu->dev, ordinal) != CUDA_SUCCESS ||
        cuDeviceGetUuid_v2(&gpu->uuid, gpu->dev) != CUDA_SUCCESS ||
        cuDeviceGetPCIBusId(bus, sizeof(bus) - 1, gpu->dev) != CUDA_SUCCESS)
        return CUDA_QUERY;
    // Compare the entire BDF, including function. Accept zero-padded domains.
    char *bdf = strlen(bus) == 16 && !strncmp(bus, "0000", 4) ? bus + 4 : bus;
    for (char *c = bdf; *c; c++)
        *c = (char)tolower((unsigned char)*c);
    if (!pci(bdf) || !memcmp(gpu->uuid.bytes, zero, sizeof(zero)))
        return CUDA_QUERY;
    memcpy(gpu->pci, bdf, sizeof(gpu->pci));
    return 0;
}

static bool matches_gpu(const struct visible_gpu *gpu, const struct grant *g)
{
    return !strcmp(gpu->pci, g->gpu_pci) && !memcmp(gpu->uuid.bytes, g->uuid, sizeof(g->uuid));
}

// One discovery pass over the caller's effective CUDA view. No context,
// memory allocation, verbs access or changes to the visible device set.
static int cuda_order(char *input, char order[9])
{
    struct grant rows[8] = {0};
    int n = 0;
    while (input) {
        char *line = strsep(&input, "\n");
        if (n >= 8 || !parse(line, &rows[n]) || rows[n].ordinal != n || rows[n].count != rows[0].count)
            return INPUT;
        n++;
    }
    if (n != rows[0].count)
        return INPUT;
    int result = check_visible_gpu_count(n);
    if (result)
        return result;
    for (int ordinal = 0; ordinal < n; ordinal++) {
        struct visible_gpu gpu;
        result = read_gpu(ordinal, &gpu);
        if (result)
            return result;
        int rank = 0;
        while (rank < n && !matches_gpu(&gpu, &rows[rank]))
            rank++;
        if (rank == n || order[rank])
            return GPU_ID;
        order[rank] = (char)('0' + ordinal);
    }
    return 0;
}

static int check_gpu(const struct grant *g, CUdevice *verified)
{
    struct visible_gpu gpu;
    int result = check_visible_gpu_count(g->count);
    if (!result)
        result = read_gpu(g->ordinal, &gpu);
    if (result)
        return result;
    if (!matches_gpu(&gpu, g))
        return GPU_ID;
    *verified = gpu.dev;
    // Preserve the old GPU-only check. For registration, wait until the
    // assigned adapter, endpoint and active port have all been checked.
    return g->method == BASIC ? check_memory(gpu.dev, NULL, BASIC) : 0;
}

static int check_port(struct ibv_context *ctx, const struct grant *g)
{
    struct ibv_device_attr device = {0};
    struct ibv_port_attr port = {0};
    union ibv_gid gid = {0};
    int error = ibv_query_device(ctx, &device);
    if (error || !device.phys_port_cnt)
        return verbs_error(error, VERBS_QUERY);
    error = ibv_query_port(ctx, 1, &port);
    if (error)
        return verbs_error(error, VERBS_QUERY);
    if (port.state < IBV_PORT_DOWN || port.state > IBV_PORT_ACTIVE_DEFER ||
        (port.link_layer != IBV_LINK_LAYER_INFINIBAND && port.link_layer != IBV_LINK_LAYER_ETHERNET))
        return VERBS_QUERY;
    if (port.state != IBV_PORT_ACTIVE || port.link_layer != IBV_LINK_LAYER_INFINIBAND)
        return PORT_INACTIVE;
    if (port.gid_tbl_len < 1)
        return GID_UNKNOWN;
    // Unlike the attribute queries, a GID query can return an ambiguous -1.
    if (ibv_query_gid(ctx, 1, 0, &gid))
        return VERBS_QUERY;
    // As in the operator inventory, only a link-local GID with a nonzero
    // interface ID identifies an IB port. Empty evidence is not a mismatch.
    if (memcmp(gid.raw, g->gid.raw, 8) || !memcmp(gid.raw + 8, zero, 8))
        return GID_UNKNOWN;
    return memcmp(gid.raw + 8, g->gid.raw + 8, 8) ? GID_MISMATCH : 0;
}

static int check_hca(struct ibv_device *dev, const struct grant *g, CUdevice gpu)
{
    // The endpoint, not a bridge earlier in the path, must match the grant.
    char path[sizeof("/sys/class/infiniband//device") + 15];
    snprintf(path, sizeof(path), "/sys/class/infiniband/%s/device", g->adapter);
    char *resolved = realpath(path, NULL);
    if (!resolved)
        return NIC_PCI;
    const char *endpoint = strrchr(resolved, '/');
    bool known = endpoint && pci(endpoint + 1);
    bool same = known && !strcmp(endpoint + 1, g->nic_pci);
    free(resolved);
    if (!same)
        return known ? NIC_MISMATCH : NIC_PCI;

    errno = 0;
    struct ibv_context *ctx = ibv_open_device(dev);
    if (!ctx)
        return verbs_error(errno, VERBS_QUERY);
    int result = check_port(ctx, g);
    if (!result && g->method != BASIC)
        result = check_memory(gpu, ctx, g->method);
    return ibv_close_device(ctx) ? CLEANUP : result;
}

static int check_nic(const struct grant *g, CUdevice gpu)
{
    errno = 0;
    struct ibv_device **list = ibv_get_device_list(NULL);
    if (!list)
        return verbs_error(errno, VERBS_LIST);
    struct ibv_device *match = NULL;
    int matches = 0;
    for (int i = 0; list[i]; i++) {
        if (!strcmp(ibv_get_device_name(list[i]), g->adapter)) {
            match = list[i];
            matches++;
        }
    }
    int result = matches == 1 ? check_hca(match, g, gpu) : HCA_MISSING;
    ibv_free_device_list(list);
    return result;
}

int main(int argc, char **argv)
{
    struct grant g = {.gid.raw = {0xfe, 0x80}};
    const char *ok = "agco-access-v1 ok\n";
    bool order_only = argc == 2 && !strcmp(argv[1], "--cuda-order");
    if (argc == 3 && !strcmp(argv[1], "--registration") && !strcmp(argv[2], "cuda-pointer")) {
        g.method = CUDA_POINTER;
        ok = "agco-mr-v1 cuda-pointer ok\n";
    } else if (argc == 3 && !strcmp(argv[1], "--registration") && !strcmp(argv[2], "dmabuf")) {
        g.method = DMA_BUF;
        ok = "agco-mr-v1 dmabuf ok\n";
    } else if (argc != 1 && !order_only) {
        return INPUT;
    }
    char line[8 * 128];
    size_t n = fread(line, 1, order_only ? sizeof(line) : 128, stdin);
    if (!feof(stdin) || ferror(stdin) || !n || line[n - 1] != '\n' || memchr(line, 0, n))
        return INPUT;
    line[n - 1] = 0;
    if (!order_only && !parse(line, &g))
        return INPUT;
    // rdma-core can suppress EIO during destruction. Do not change these
    // settings or claim registration and release under an ambiguous policy.
    if (g.method != BASIC && (getenv("RDMAV_ALLOW_DISASSOC_DESTROY") || getenv("MLX4_DEVICE_FATAL_CLEANUP")))
        return CLEANUP_POLICY;

    // Providers may print device details even on success. Reserve a private
    // reply descriptor and leave both standard streams quiet through exit.
    int reply = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3);
    if (reply < 0 || !freopen("/dev/null", "w", stdout) || !freopen("/dev/null", "w", stderr))
        return CLEANUP;
    char ordered[sizeof("agco-order-v1 01234567\n")];
    int result;
    if (order_only) {
        char order[9] = {0};
        result = cuda_order(line, order);
        if (!result) {
            snprintf(ordered, sizeof(ordered), "agco-order-v1 %s\n", order);
            ok = ordered;
        }
    } else {
        CUdevice gpu;
        result = check_gpu(&g, &gpu);
        if (!result)
            result = check_nic(&g, gpu);
    }
    if (!result && write(reply, ok, strlen(ok)) != (ssize_t)strlen(ok))
        result = CLEANUP;
    close(reply);
    return result;
}
