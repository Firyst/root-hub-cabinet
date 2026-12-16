#include <hip/hip_runtime.h>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>

using Clock = std::chrono::steady_clock;
using namespace std::chrono;
#define CHECK(call) do { auto rc = (call); if (rc != hipSuccess) { \
    fprintf(stderr, "%s: %s\n", #call, hipGetErrorString(rc)); return 1; } } while (0)

__global__ void compute(float *data) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    float x = data[i];
    for (int k = 0; k < 256; ++k) x = fmaf(x, 0.99999f, 0.00001f);
    data[i] = x;
}

int read_number(int gpu, const std::string &file) {
    std::string path = file == "busy" ? "/busy" + std::to_string(gpu) : "/sensor" + std::to_string(gpu) + "/" + file;
    int n;
    if (!(std::ifstream(path) >> n)) {
        fprintf(stderr, "Cannot read %s\n", path.c_str());
        std::_Exit(2);
    }
    return n;
}

bool sample(long ms, int expected) {
    bool ok = true;
    for (int i = 0; i < 2; ++i) {
        int cap = read_number(i, "power1_cap");
        int power = read_number(i, "power1_input");
        int edge = read_number(i, "temp1_input");
        int hot = read_number(i, "temp2_input");
        int mem = read_number(i, "temp3_input");
        int busy = read_number(i, "busy");
        printf("%ld,%d,%d,%d,%d,%d,%d,%d\n", ms,i,busy,power,edge,hot,mem,cap);
        if (cap != expected || power < 0 || busy < 0 || busy > 100) ok = false;
        if (edge <= 0 || hot <= 0 || mem <= 0 || edge >= 65000 || hot >= 75000 || mem >= 65000) ok = false;
    }
    if (!ok) fprintf(stderr, "STOP: thermal limit (edge 65, hotspot 75, HBM 65 C), invalid reading or PPT changed\n");
    return ok;
}

int main(int argc, char **argv) {
    setbuf(stdout, nullptr);
    if (argc != 3) return 1;
    int expected = std::atoi(argv[2]);
    if (expected <= 0 || expected > 150000000) return 1;
    int duration = std::atoi(argv[1]);
    if (duration < 0 || duration > 86400) return 1;
    fprintf(stderr, "PPT %.2f W, limits: edge 65, hotspot 75, HBM 65 C\n", expected / 1e6);
    puts("ms,gpu,busy_pct,power_uW,edge_mC,hotspot_mC,hbm_mC,cap_uW");
    if (!sample(0, expected)) return 2;
    if (duration == 0) return 0;
    int count = 0;
    CHECK(hipGetDeviceCount(&count));
    if (count != 2) return 1;
    float *buffers[2];
    for (int i = 0; i < 2; ++i) {
        CHECK(hipSetDevice(i));
        CHECK(hipMalloc(&buffers[i], 1UL << 30));
        CHECK(hipMemset(buffers[i], 0, 1UL << 30));
    }
    auto start = Clock::now(), next = start + milliseconds(250);
    unsigned pass = 0;
    while (Clock::now() - start < seconds(duration)) {
        if (Clock::now() >= next) {
            if (!sample(duration_cast<milliseconds>(Clock::now()-start).count(), expected)) return 2;
            next = Clock::now() + milliseconds(250);
        }
        for (int i = 0; i < 2; ++i) {
            CHECK(hipSetDevice(i));
            compute<<<65536,256>>>(buffers[i] + (pass % 16) * 16777216);
            CHECK(hipGetLastError());
        }
        for (int i = 0; i < 2; ++i) {
            CHECK(hipSetDevice(i));
            CHECK(hipDeviceSynchronize());
        }
        ++pass;
    }
    if (!sample(duration_cast<milliseconds>(Clock::now()-start).count(), expected)) return 2;
    for (int i = 0; i < 2; ++i) {
        float x;
        CHECK(hipSetDevice(i));
        CHECK(hipMemcpy(&x, buffers[i], sizeof(x), hipMemcpyDeviceToHost));
        CHECK(hipFree(buffers[i]));
        if (!(x > 0 && x < 1.01f)) return 1;
    }
    fprintf(stderr, "OK: %u iterations on both GPUs\n", pass);
}
