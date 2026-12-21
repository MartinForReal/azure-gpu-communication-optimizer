// One rank, in its final device view. No arguments, paths or diagnostic output.
#include <cuda.h>
#include <infiniband/verbs.h>
#include <ctype.h>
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
};

struct grant {
    int count, ordinal;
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
        if (!isxdigit((unsigned char)s[0]) || !isxdigit((unsigned char)s[1]) ||
            sscanf(s, "%2hhx", &out[i]) != 1)
            return false;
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

static int check_memory(CUdevice dev)
{
    CUcontext primary, popped;
    CUdevice current;
    CUdeviceptr ptr;
    unsigned char byte = 0;
    int result = CUDA_ACCESS;

    if (cuDevicePrimaryCtxRetain(&primary, dev) != CUDA_SUCCESS)
        return CUDA_ACCESS;
    if (cuCtxPushCurrent(primary) == CUDA_SUCCESS) {
        if (cuCtxGetDevice(&current) == CUDA_SUCCESS && current == dev &&
            cuMemAlloc(&ptr, sizeof(byte)) == CUDA_SUCCESS) {
            if (cuMemsetD8(ptr, 0xa5, sizeof(byte)) == CUDA_SUCCESS &&
                cuCtxSynchronize() == CUDA_SUCCESS &&
                cuMemcpyDtoH(&byte, ptr, sizeof(byte)) == CUDA_SUCCESS && byte == 0xa5)
                result = 0;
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

static int check_gpu(const struct grant *g)
{
    int count;
    if (cuInit(0) != CUDA_SUCCESS || cuDeviceGetCount(&count) != CUDA_SUCCESS)
        return CUDA_QUERY;
    if (count != g->count)
        return CUDA_COUNT;

    CUdevice dev;
    CUuuid uuid;
    char bus[32] = {0};
    if (cuDeviceGet(&dev, g->ordinal) != CUDA_SUCCESS ||
        cuDeviceGetUuid_v2(&uuid, dev) != CUDA_SUCCESS ||
        cuDeviceGetPCIBusId(bus, sizeof(bus) - 1, dev) != CUDA_SUCCESS)
        return CUDA_QUERY;
    // Compare the entire BDF, including function. Accept zero-padded domains.
    char *bdf = strlen(bus) == 16 && !strncmp(bus, "0000", 4) ? bus + 4 : bus;
    for (char *c = bdf; *c; c++)
        *c = (char)tolower((unsigned char)*c);
    if (!pci(bdf) || !memcmp(uuid.bytes, zero, sizeof(g->uuid)))
        return CUDA_QUERY;
    if (strcmp(bdf, g->gpu_pci) || memcmp(uuid.bytes, g->uuid, sizeof(g->uuid)))
        return GPU_ID;
    return check_memory(dev);
}

static int verbs_error(int error, int fallback)
{
    return error == EPERM || error == EACCES ? DENIED : fallback;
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

static int check_hca(struct ibv_device *dev, const struct grant *g)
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
    return ibv_close_device(ctx) ? CLEANUP : result;
}

static int check_nic(const struct grant *g)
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
    int result = matches == 1 ? check_hca(match, g) : HCA_MISSING;
    ibv_free_device_list(list);
    return result;
}

int main(int argc, char **argv)
{
    (void)argv;
    if (argc != 1)
        return INPUT;
    char line[128];
    size_t n = fread(line, 1, sizeof(line), stdin);
    if (!feof(stdin) || ferror(stdin) || !n || line[n - 1] != '\n' || memchr(line, 0, n))
        return INPUT;
    line[n - 1] = 0;
    struct grant g = {.gid.raw = {0xfe, 0x80}};
    if (!parse(line, &g))
        return INPUT;

    // Providers may print device details even on success. Reserve a private
    // reply descriptor and leave both standard streams quiet through exit.
    int reply = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3);
    if (reply < 0 || !freopen("/dev/null", "w", stdout) || !freopen("/dev/null", "w", stderr))
        return CLEANUP;
    int result = check_gpu(&g);
    if (!result)
        result = check_nic(&g);
    static const char ok[] = "agco-access-v1 ok\n";
    if (!result && write(reply, ok, sizeof(ok) - 1) != sizeof(ok) - 1)
        result = CLEANUP;
    close(reply);
    return result;
}
