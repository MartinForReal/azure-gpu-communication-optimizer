// Read-only aggregate NVLink counters for one full GPU in the worker's view.
#include <nvml.h>
#include <ctype.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/time.h>
#include <unistd.h>

enum { UUID_LEN = 40, BDF_LEN = 12, LINE_LEN = UUID_LEN + 1 + BDF_LEN + 1 };
enum { INPUT = 10, UNAVAILABLE = 11, IO = 12 };
static const char hex[] = "0123456789abcdef";

static bool canonical_uuid(const char *uuid)
{
    if (memcmp(uuid, "GPU-", 4))
        return false;
    bool nonzero = false;
    for (int i = 4; i < UUID_LEN; i++) {
        char ch = uuid[i];
        if (i == 12 || i == 17 || i == 22 || i == 27) {
            if (ch != '-')
                return false;
        } else {
            if (!ch || !strchr(hex, ch))
                return false;
            nonzero |= ch != '0';
        }
    }
    return nonzero;
}

static bool canonical_bdf(const char *bdf)
{
    return strspn(bdf, hex) == 4 && bdf[4] == ':' &&
           strspn(bdf + 5, hex) == 2 && bdf[7] == ':' &&
           strspn(bdf + 8, hex) == 2 && bdf[8] <= '1' &&
           bdf[10] == '.' && bdf[11] >= '0' && bdf[11] <= '7';
}

static bool same_gpu(nvmlDevice_t device, const char *uuid, const char *bdf)
{
    char found[NVML_DEVICE_UUID_BUFFER_SIZE] = {0};
    nvmlPciInfo_t pci = {0};
    if (nvmlDeviceGetUUID(device, found, sizeof(found)) != NVML_SUCCESS ||
        memcmp(found, uuid, UUID_LEN + 1) ||
        nvmlDeviceGetPciInfo_v3(device, &pci) != NVML_SUCCESS)
        return false;

    // NVML prints an eight-digit domain, but the request uses four. Never
    // discard nonzero high bits, and compare the endpoint including function.
    size_t len = strnlen(pci.busId, sizeof(pci.busId));
    if (len < BDF_LEN || len > BDF_LEN + 4)
        return false;
    size_t pad = len - BDF_LEN;
    for (size_t i = 0; i < pad; i++)
        if (pci.busId[i] != '0')
            return false;
    for (size_t i = 0; i < BDF_LEN; i++)
        if (tolower((unsigned char)pci.busId[pad + i]) != bdf[i])
            return false;
    return true;
}

static long long unix_micros(void)
{
    struct timeval now;
    if (gettimeofday(&now, NULL) || now.tv_sec < 0 ||
        now.tv_sec > (LLONG_MAX - now.tv_usec) / 1000000LL)
        return 0;
    return now.tv_sec * 1000000LL + now.tv_usec;
}

static bool read_counters(const char *uuid, const char *bdf, nvmlFieldValue_t fields[2])
{
    static const unsigned int ids[] = {
        NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX, NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX,
    };
    nvmlDevice_t device = NULL;
    if (nvmlDeviceGetHandleByUUID(uuid, &device) != NVML_SUCCESS || !device ||
        !same_gpu(device, uuid, bdf))
        return false;
    for (int i = 0; i < 2; i++)
        fields[i] = (nvmlFieldValue_t){
            .fieldId = ids[i], .scopeId = UINT_MAX, .nvmlReturn = NVML_ERROR_UNKNOWN,
        };

    // Field timestamps are CPU Unix microseconds, not a local replacement for
    // missing timestamps. Withhold cached or future-dated samples.
    long long before = unix_micros();
    if (before <= 0 || nvmlDeviceGetFieldValues(device, 2, fields) != NVML_SUCCESS)
        return false;
    long long after = unix_micros();
    for (int i = 0; i < 2; i++) {
        const nvmlFieldValue_t *f = &fields[i];
        if (f->fieldId != ids[i] || f->scopeId != UINT_MAX || f->nvmlReturn != NVML_SUCCESS ||
            f->valueType != NVML_VALUE_TYPE_UNSIGNED_LONG_LONG ||
            f->value.ullVal == (unsigned long long)NVML_VALUE_NOT_AVAILABLE ||
            f->latencyUsec < 0 || f->timestamp < before || f->timestamp > after)
            return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    (void)argv;
    if (argc != 1)
        return INPUT;
    char line[LINE_LEN + 1];
    size_t n = fread(line, 1, sizeof(line), stdin);
    if (n != LINE_LEN || !feof(stdin) || ferror(stdin) ||
        line[UUID_LEN] != ' ' || line[LINE_LEN - 1] != '\n' || memchr(line, 0, n))
        return INPUT;
    line[UUID_LEN] = line[LINE_LEN - 1] = '\0';
    const char *bdf = line + UUID_LEN + 1;
    if (!canonical_uuid(line) || !canonical_bdf(bdf))
        return INPUT;

    // Keep driver output on neither standard stream. Only this descriptor
    // can publish a snapshot, and only after successful shutdown.
    int reply = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3);
    if (reply < 0 || !freopen("/dev/null", "w", stdout) || !freopen("/dev/null", "w", stderr))
        return IO;
    if (nvmlInit_v2() != NVML_SUCCESS)
        return UNAVAILABLE;

    nvmlFieldValue_t fields[2];
    bool ok = read_counters(line, bdf, fields);
    if (nvmlShutdown() != NVML_SUCCESS || !ok)
        return UNAVAILABLE;

    char out[sizeof("agco-nvlink-v1 ") + 4 * (20 + 1)];
    int len = snprintf(out, sizeof(out), "agco-nvlink-v1 %llu %llu %llu %llu\n",
                       fields[0].value.ullVal, fields[1].value.ullVal,
                       (unsigned long long)fields[0].timestamp,
                       (unsigned long long)fields[1].timestamp);
    if (len < 0 || (size_t)len >= sizeof(out) || write(reply, out, (size_t)len) != len)
        return IO;
    close(reply);
    return 0;
}
