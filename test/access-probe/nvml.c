// CPU-only NVML answers, built with the same header as the native reader.
#include <nvml.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

struct nvmlDevice_st {
    const char *uuid, *bdf;
    unsigned int domain, bus;
};

static struct nvmlDevice_st gpu = {
    "GPU-00112233-4455-6677-8899-aabbccddeeff", "00000001:AB:00.0", 1, 0xab
};
static struct nvmlDevice_st trial_gpus[] = {
    {"GPU-00000001-0000-4000-8000-000000000008", "0000000C:00:00.0", 0xc, 0},
    {"GPU-00000001-0000-4000-8000-000000000007", "0000000B:00:00.0", 0xb, 0},
    {"GPU-00000002-0000-4000-8000-000000000008", "0000000C:00:00.0", 0xc, 0},
    {"GPU-00000002-0000-4000-8000-000000000007", "0000000B:00:00.0", 0xb, 0},
};
static nvmlDevice_t selected;
static bool initialized;

static bool scenario(const char *name)
{
    const char *value = getenv("NVLINK_FIXTURE");
    return value && !strcmp(value, name);
}

static bool completed(void)
{
    const char *dir = getenv("NVLINK_FIXTURE_DIR");
    int fd = dir ? open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC) : -1;
    if (fd < 0)
        _Exit(99);
    struct stat s;
    int result = fstatat(fd, "completed", &s, 0);
    int error = errno;
    close(fd);
    if (result < 0 && error != ENOENT)
        _Exit(99);
    return result == 0 && S_ISREG(s.st_mode);
}

static void check_shutdown(void)
{
    if (initialized)
        _Exit(99);
}

nvmlReturn_t nvmlInit_v2(void)
{
    if (initialized || scenario("bad-input"))
        _Exit(99);
    // Neither stream may carry even successful driver output.
    puts("synthetic driver message");
    fputs("synthetic driver warning\n", stderr);
    if (scenario("init"))
        return NVML_ERROR_DRIVER_NOT_LOADED;
    atexit(check_shutdown);
    initialized = true;
    return NVML_SUCCESS;
}

nvmlReturn_t nvmlShutdown(void)
{
    if (!initialized)
        _Exit(99);
    initialized = false;
    return scenario("shutdown") ? NVML_ERROR_UNKNOWN : NVML_SUCCESS;
}

nvmlReturn_t nvmlDeviceGetHandleByUUID(const char *uuid, nvmlDevice_t *device)
{
    if (!initialized)
        _Exit(99);
    if (scenario("null-handle")) {
        *device = NULL;
        return NVML_SUCCESS;
    }
    struct nvmlDevice_st *known = scenario("trial") ? trial_gpus : &gpu;
    size_t count = scenario("trial") ? sizeof(trial_gpus) / sizeof(trial_gpus[0]) : 1;
    for (size_t i = 0; i < count; i++) {
        if (!strcmp(uuid, known[i].uuid)) {
            *device = selected = known + i;
            return NVML_SUCCESS;
        }
    }
    return NVML_ERROR_NOT_FOUND;
}

nvmlReturn_t nvmlDeviceGetUUID(nvmlDevice_t device, char *uuid, unsigned int length)
{
    if (!initialized || !device || device != selected || length < strlen(device->uuid) + 1)
        _Exit(99);
    strcpy(uuid, device->uuid);
    if (scenario("uuid-mismatch"))
        uuid[4] = '1';
    if (scenario("uuid-case"))
        uuid[28] = 'A';
    if (scenario("uuid-trailing"))
        memset(uuid + strlen(device->uuid), 'a', length - strlen(device->uuid));
    return scenario("uuid-unreadable") ? NVML_ERROR_NO_PERMISSION : NVML_SUCCESS;
}

nvmlReturn_t nvmlDeviceGetPciInfo_v3(nvmlDevice_t device, nvmlPciInfo_t *pci)
{
    if (!initialized || !device || device != selected)
        _Exit(99);
    *pci = (nvmlPciInfo_t){.domain = device->domain, .bus = device->bus};
    strcpy(pci->busId, device->bdf);
    if (scenario("plain-domain"))
        strcpy(pci->busId, device->bdf + 4);
    if (scenario("domain-mismatch")) {
        pci->busId[3] = '1';
        pci->domain |= 0x10000;
    }
    if (scenario("function-mismatch"))
        pci->busId[15] = '1';
    if (scenario("pci-unterminated"))
        memset(pci->busId + strlen(device->bdf), 'a', sizeof(pci->busId) - strlen(device->bdf));
    return scenario("pci-unreadable") ? NVML_ERROR_NO_PERMISSION : NVML_SUCCESS;
}

nvmlReturn_t nvmlDeviceGetFieldValues(nvmlDevice_t device, int count, nvmlFieldValue_t *values)
{
    if (!initialized || !device || device != selected || count != 2 ||
        values[0].fieldId != NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX ||
        values[1].fieldId != NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX ||
        values[0].scopeId != UINT_MAX || values[1].scopeId != UINT_MAX)
        _Exit(99);
    if (scenario("query-unreadable"))
        return NVML_ERROR_GPU_IS_LOST;
    bool after = scenario("trial") && completed();
    const char *run = getenv("NVLINK_FIXTURE_RUN");
    bool second = scenario("trial") && run && !strcmp(run, "2");
    struct timeval now;
    if (gettimeofday(&now, NULL))
        _Exit(99);
    for (int i = 0; i < (scenario("missing-field") ? 1 : count); i++) {
        values[i].timestamp = now.tv_sec * 1000000LL + now.tv_usec;
        values[i].latencyUsec = 0;
        values[i].nvmlReturn = NVML_SUCCESS;
        values[i].valueType = NVML_VALUE_TYPE_UNSIGNED_LONG_LONG;
        values[i].value.ullVal = i ? (after ? 140 : 100) : (after ? 230 : 200);
        if (second)
            values[i].value.ullVal += 100;
        if (scenario("zeros") || scenario("missing-field"))
            values[i].value.ullVal = 0;
    }
    if (scenario("large-values"))
        values[0].value.ullVal = ULLONG_MAX - 1;
    if (scenario("missing-field"))
        return NVML_SUCCESS;
    if (scenario("field-denied"))
        values[1].nvmlReturn = NVML_ERROR_NO_PERMISSION;
    if (scenario("changed-field"))
        values[1].fieldId = NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_RX;
    if (scenario("per-link"))
        values[0].scopeId = 0;
    if (scenario("type-uint")) {
        values[1].valueType = NVML_VALUE_TYPE_UNSIGNED_INT;
        values[1].value.uiVal = 100;
    }
    if (scenario("type-double")) {
        values[1].valueType = NVML_VALUE_TYPE_DOUBLE;
        values[1].value.dVal = 100;
    }
    if (scenario("sentinel"))
        values[1].value.ullVal = (unsigned long long)NVML_VALUE_NOT_AVAILABLE;
    if (scenario("stale"))
        values[0].timestamp -= 60 * 1000000LL;
    if (scenario("future"))
        values[1].timestamp += 60 * 1000000LL;
    if (scenario("zero-time"))
        values[1].timestamp = 0;
    if (scenario("negative-latency"))
        values[0].latencyUsec = -1;
    return NVML_SUCCESS;
}
