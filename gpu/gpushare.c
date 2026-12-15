// gpushare: zero-copy buffer handoff between two Admiral set services.
//
// consumer: listens on a unix SOCK_SEQPACKET socket (in the shared /dev/shm).
// producer: connects, runs every test, prints one JSON line per result.
//
// Tests: namespaces, dma-heap fd pass, CUDA VMM POSIX-fd export, legacy CUDA
// IPC handle, and per-frame benchmarks against a /dev/shm copy baseline.
// libcuda is dlopen'ed (injected by the Admiral BSP), so no CUDA toolkit is
// needed to build or run.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/types.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <dirent.h>
#include <signal.h>

// ---------- CUDA driver API (subset) ----------
typedef int CUresult;
typedef int CUdevice;
typedef void *CUcontext;
typedef unsigned long long CUdeviceptr;
typedef unsigned long long CUmemGenericAllocationHandle;
typedef struct { int type; int id; } CUmemLocation;
typedef struct {
	int type;
	int requestedHandleTypes;
	CUmemLocation location;
	void *win32HandleMetaData;
	struct { unsigned char compressionType, gpuDirectRDMACapable; unsigned short usage; unsigned char reserved[4]; } allocFlags;
} CUmemAllocationProp;
typedef struct { CUmemLocation location; int flags; } CUmemAccessDesc;
typedef struct { char reserved[64]; } CUipcMemHandle;

static struct {
	CUresult (*Init)(unsigned);
	CUresult (*DriverGetVersion)(int *);
	CUresult (*DeviceGet)(CUdevice *, int);
	CUresult (*DeviceGetName)(char *, int, CUdevice);
	CUresult (*DeviceGetAttribute)(int *, int, CUdevice);
	CUresult (*PrimaryCtxRetain)(CUcontext *, CUdevice);
	CUresult (*CtxSetCurrent)(CUcontext);
	CUresult (*CtxSynchronize)(void);
	CUresult (*MemAlloc)(CUdeviceptr *, size_t);
	CUresult (*MemFree)(CUdeviceptr);
	CUresult (*MemcpyDtoH)(void *, CUdeviceptr, size_t);
	CUresult (*MemcpyHtoD)(CUdeviceptr, const void *, size_t);
	CUresult (*MemsetD8)(CUdeviceptr, unsigned char, size_t);
	CUresult (*MemsetD32)(CUdeviceptr, unsigned, size_t);
	CUresult (*MemHostRegister)(void *, size_t, unsigned);
	CUresult (*MemHostUnregister)(void *);
	CUresult (*MemGetAllocationGranularity)(size_t *, const CUmemAllocationProp *, int);
	CUresult (*MemCreate)(CUmemGenericAllocationHandle *, size_t, const CUmemAllocationProp *, unsigned long long);
	CUresult (*MemRelease)(CUmemGenericAllocationHandle);
	CUresult (*MemAddressReserve)(CUdeviceptr *, size_t, size_t, CUdeviceptr, unsigned long long);
	CUresult (*MemAddressFree)(CUdeviceptr, size_t);
	CUresult (*MemMap)(CUdeviceptr, size_t, size_t, CUmemGenericAllocationHandle, unsigned long long);
	CUresult (*MemUnmap)(CUdeviceptr, size_t);
	CUresult (*MemSetAccess)(CUdeviceptr, size_t, const CUmemAccessDesc *, size_t);
	CUresult (*MemExportToShareableHandle)(void *, CUmemGenericAllocationHandle, int, unsigned long long);
	CUresult (*MemImportFromShareableHandle)(CUmemGenericAllocationHandle *, void *, int);
	CUresult (*IpcGetMemHandle)(CUipcMemHandle *, CUdeviceptr);
	CUresult (*IpcOpenMemHandle)(CUdeviceptr *, CUipcMemHandle, unsigned);
	CUresult (*IpcCloseMemHandle)(CUdeviceptr);
	CUresult (*GetErrorName)(CUresult, const char **);
} cu;
static int cu_ok;
static char cu_why[256];
static CUdevice cudev;

static void *sym(void *h, const char *a, const char *b) {
	void *p = dlsym(h, a);
	if (!p && b) p = dlsym(h, b);
	return p;
}

static const char *cuerr(CUresult r) {
	const char *s = 0;
	if (cu.GetErrorName && cu.GetErrorName(r, &s) == 0 && s) return s;
	static char buf[32];
	snprintf(buf, sizeof buf, "CUDA_ERROR_%d", r);
	return buf;
}

#define LOAD(f, a, b) cu.f = sym(h, a, b)
static void cuda_load(void) {
	void *h = dlopen("libcuda.so.1", RTLD_NOW | RTLD_GLOBAL);
	if (!h) { snprintf(cu_why, sizeof cu_why, "dlopen libcuda.so.1: %s", dlerror()); return; }
	LOAD(Init, "cuInit", 0); LOAD(DriverGetVersion, "cuDriverGetVersion", 0);
	LOAD(DeviceGet, "cuDeviceGet", 0); LOAD(DeviceGetName, "cuDeviceGetName", 0);
	LOAD(DeviceGetAttribute, "cuDeviceGetAttribute", 0);
	LOAD(PrimaryCtxRetain, "cuDevicePrimaryCtxRetain", 0); LOAD(CtxSetCurrent, "cuCtxSetCurrent", 0);
	LOAD(CtxSynchronize, "cuCtxSynchronize", 0);
	LOAD(MemAlloc, "cuMemAlloc_v2", "cuMemAlloc"); LOAD(MemFree, "cuMemFree_v2", "cuMemFree");
	LOAD(MemcpyDtoH, "cuMemcpyDtoH_v2", "cuMemcpyDtoH"); LOAD(MemcpyHtoD, "cuMemcpyHtoD_v2", "cuMemcpyHtoD");
	LOAD(MemsetD8, "cuMemsetD8_v2", "cuMemsetD8"); LOAD(MemsetD32, "cuMemsetD32_v2", "cuMemsetD32");
	LOAD(MemHostRegister, "cuMemHostRegister_v2", "cuMemHostRegister");
	LOAD(MemHostUnregister, "cuMemHostUnregister", 0);
	LOAD(MemGetAllocationGranularity, "cuMemGetAllocationGranularity", 0);
	LOAD(MemCreate, "cuMemCreate", 0); LOAD(MemRelease, "cuMemRelease", 0);
	LOAD(MemAddressReserve, "cuMemAddressReserve", 0); LOAD(MemAddressFree, "cuMemAddressFree", 0);
	LOAD(MemMap, "cuMemMap", 0); LOAD(MemUnmap, "cuMemUnmap", 0); LOAD(MemSetAccess, "cuMemSetAccess", 0);
	LOAD(MemExportToShareableHandle, "cuMemExportToShareableHandle", 0);
	LOAD(MemImportFromShareableHandle, "cuMemImportFromShareableHandle", 0);
	LOAD(IpcGetMemHandle, "cuIpcGetMemHandle", 0);
	LOAD(IpcOpenMemHandle, "cuIpcOpenMemHandle_v2", "cuIpcOpenMemHandle");
	LOAD(IpcCloseMemHandle, "cuIpcCloseMemHandle", 0);
	LOAD(GetErrorName, "cuGetErrorName", 0);
	if (!cu.Init || !cu.PrimaryCtxRetain) { snprintf(cu_why, sizeof cu_why, "libcuda missing core symbols"); return; }
	CUresult r = cu.Init(0);
	if (r) { snprintf(cu_why, sizeof cu_why, "cuInit: %s", cuerr(r)); return; }
	if ((r = cu.DeviceGet(&cudev, 0))) { snprintf(cu_why, sizeof cu_why, "cuDeviceGet: %s", cuerr(r)); return; }
	CUcontext ctx;
	if ((r = cu.PrimaryCtxRetain(&ctx, cudev)) || (r = cu.CtxSetCurrent(ctx))) {
		snprintf(cu_why, sizeof cu_why, "context: %s", cuerr(r)); return;
	}
	cu_ok = 1;
}

// ---------- dma-heap / dma-buf uapi ----------
struct dma_heap_allocation_data { __u64 len; __u32 fd; __u32 fd_flags; __u64 heap_flags; };
#define DMA_HEAP_IOCTL_ALLOC _IOWR('H', 0x0, struct dma_heap_allocation_data)
struct dma_buf_sync { __u64 flags; };
#define DMA_BUF_SYNC_READ 1
#define DMA_BUF_SYNC_WRITE 2
#define DMA_BUF_SYNC_RW 3
#define DMA_BUF_SYNC_START 0
#define DMA_BUF_SYNC_END 4
#define DMA_BUF_IOCTL_SYNC _IOW('b', 0, struct dma_buf_sync)

static void dbsync(int fd, __u64 f) { struct dma_buf_sync s = {f}; ioctl(fd, DMA_BUF_IOCTL_SYNC, &s); }

// ---------- utilities ----------
static uint64_t now_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec; }
static uint64_t cpu_ns(void) { struct timespec t; clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t); return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec; }
static const char *role = "?";
// The step in flight, printed if the process faults (driver or probe bug).
static const char *volatile step = "start";
static void on_fault(int sig) {
	char b[256];
	int n = snprintf(b, sizeof b, "{\"role\":\"%s\",\"event\":\"fault\",\"signal\":%d,\"step\":\"%s\"}\n", role, sig, step);
	if (n > 0) { ssize_t w = write(1, b, (size_t)n); (void)w; }
	_exit(128 + sig);
}
static FILE *outf; // GPUSHARE_OUT: the same JSON lines, for the console to serve

static void jout(const char *fmt, ...) {
	char buf[4096];
	va_list ap; va_start(ap, fmt); vsnprintf(buf, sizeof buf, fmt, ap); va_end(ap);
	printf("{\"role\":\"%s\",%s}\n", role, buf);
	fflush(stdout);
	if (outf) { fprintf(outf, "{\"role\":\"%s\",%s}\n", role, buf); fflush(outf); }
}

static void nsid(const char *n, char *out, size_t sz) {
	char p[64]; snprintf(p, sizeof p, "/proc/self/ns/%s", n);
	ssize_t k = readlink(p, out, sz - 1); out[k > 0 ? k : 0] = 0;
}

static int cmp64(const void *a, const void *b) { uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b; return x < y ? -1 : x > y; }
static void stats(uint64_t *v, int n, double *p50, double *p99, double *mean) {
	qsort(v, n, sizeof *v, cmp64);
	double s = 0; for (int i = 0; i < n; i++) s += v[i];
	*mean = s / n / 1000.0; *p50 = v[n / 2] / 1000.0; *p99 = v[(int)(n * 0.99)] / 1000.0;
}

// ---------- wire ----------
enum { OP_HELLO = 1, OP_DMAHEAP, OP_CUFD, OP_CUIPC, OP_POOL_CUFD, OP_POOL_DMA, OP_FRAME, OP_SHMCOPY, OP_IMPORT_EACH, OP_BYE, OP_SHM_SETUP, OP_MEMFD };
typedef struct {
	uint32_t op, idx; uint64_t size, seq, arg;
	CUipcMemHandle ipc;
	char text[192];
} msg_t;
typedef struct {
	int32_t status; uint32_t pad; uint64_t v1, v2, v3;
	char text[256];
} reply_t;

static int sendm(int s, const void *m, size_t n, int fd) {
	struct iovec io = {(void *)m, n};
	char cb[CMSG_SPACE(sizeof(int))];
	struct msghdr h = {0}; h.msg_iov = &io; h.msg_iovlen = 1;
	if (fd >= 0) {
		memset(cb, 0, sizeof cb);
		h.msg_control = cb; h.msg_controllen = sizeof cb;
		struct cmsghdr *c = CMSG_FIRSTHDR(&h);
		c->cmsg_level = SOL_SOCKET; c->cmsg_type = SCM_RIGHTS; c->cmsg_len = CMSG_LEN(sizeof(int));
		memcpy(CMSG_DATA(c), &fd, sizeof fd);
	}
	return sendmsg(s, &h, 0) == (ssize_t)n ? 0 : -1;
}
static int recvm(int s, void *m, size_t n, int *fd) {
	struct iovec io = {m, n};
	char cb[CMSG_SPACE(sizeof(int))];
	struct msghdr h = {0}; h.msg_iov = &io; h.msg_iovlen = 1; h.msg_control = cb; h.msg_controllen = sizeof cb;
	ssize_t k = recvmsg(s, &h, MSG_CMSG_CLOEXEC);
	if (k <= 0) return -1;
	if (fd) {
		*fd = -1;
		struct cmsghdr *c = CMSG_FIRSTHDR(&h);
		if (c && c->cmsg_type == SCM_RIGHTS) memcpy(fd, CMSG_DATA(c), sizeof(int));
	}
	return 0;
}

// fill/check: word i = seq*2654435761 ^ i, sampled every 4 KiB plus the ends.
static uint32_t pat(uint64_t seq, size_t i) { return (uint32_t)(seq * 2654435761u) ^ (uint32_t)i; }
static void cpu_fill(uint32_t *p, size_t bytes, uint64_t seq) { for (size_t i = 0; i < bytes / 4; i++) p[i] = pat(seq, i); }
static int cpu_check(const uint32_t *p, size_t bytes, uint64_t seq) {
	size_t n = bytes / 4;
	for (size_t i = 0; i < n; i += 1024) if (p[i] != pat(seq, i)) return 0;
	return p[n - 1] == pat(seq, n - 1);
}

// ---------- CUDA VMM helpers ----------
typedef struct { CUmemGenericAllocationHandle h; CUdeviceptr p; size_t sz; int fd; } vmm_t;
static CUresult vmm_prop(CUmemAllocationProp *pr, size_t *gran) {
	memset(pr, 0, sizeof *pr);
	pr->type = 1;                 // PINNED
	pr->requestedHandleTypes = 1; // POSIX_FILE_DESCRIPTOR
	pr->location.type = 1;        // DEVICE
	pr->location.id = cudev;
	return cu.MemGetAllocationGranularity(gran, pr, 0);
}
static CUresult vmm_map(vmm_t *v) {
	CUresult r;
	if ((r = cu.MemAddressReserve(&v->p, v->sz, 0, 0, 0))) return r;
	if ((r = cu.MemMap(v->p, v->sz, 0, v->h, 0))) return r;
	CUmemAccessDesc d = {{1, cudev}, 3};
	return cu.MemSetAccess(v->p, v->sz, &d, 1);
}
static CUresult vmm_create(vmm_t *v, size_t want) {
	CUmemAllocationProp pr; size_t g; CUresult r;
	if ((r = vmm_prop(&pr, &g))) return r;
	v->sz = (want + g - 1) / g * g;
	if ((r = cu.MemCreate(&v->h, v->sz, &pr, 0))) return r;
	if ((r = vmm_map(v))) return r;
	v->fd = -1;
	return cu.MemExportToShareableHandle(&v->fd, v->h, 1, 0);
}
static CUresult vmm_import(vmm_t *v, int fd, size_t sz) {
	CUresult r;
	v->sz = sz; v->fd = fd;
	if ((r = cu.MemImportFromShareableHandle(&v->h, (void *)(uintptr_t)fd, 1))) return r;
	return vmm_map(v);
}
static void vmm_free(vmm_t *v) {
	if (v->p) { cu.MemUnmap(v->p, v->sz); cu.MemAddressFree(v->p, v->sz); }
	if (v->h) cu.MemRelease(v->h);
	if (v->fd >= 0) close(v->fd);
	memset(v, 0, sizeof *v); v->fd = -1;
}
// device check: copy sampled words back and compare.
static int dev_check(CUdeviceptr p, size_t bytes, uint64_t seq, uint32_t *host) {
	if (cu.MemcpyDtoH(host, p, bytes)) return 0;
	return cpu_check(host, bytes, seq);
}

// ---------- consumer ----------
#define POOL 4
static int consumer(const char *path) {
	role = "consumer";
	char ipc[64], pid[64], net[64], mnt[64];
	nsid("ipc", ipc, 64); nsid("pid", pid, 64); nsid("net", net, 64); nsid("mnt", mnt, 64);
	cuda_load();
	unlink(path);
	int ls = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
	struct sockaddr_un a = {.sun_family = AF_UNIX};
	snprintf(a.sun_path, sizeof a.sun_path, "%s", path);
	if (bind(ls, (void *)&a, sizeof a) || listen(ls, 1)) { jout("\"error\":\"bind %s: %s\"", path, strerror(errno)); return 1; }
	chmod(path, 0666);
	jout("\"event\":\"listening\",\"path\":\"%s\",\"pid\":%d,\"ns_ipc\":\"%s\",\"ns_pid\":\"%s\",\"cuda\":%d,\"cuda_why\":\"%s\"", path, getpid(), ipc, pid, cu_ok, cu_why);
	for (;;) {
		int s = accept4(ls, 0, 0, SOCK_CLOEXEC);
		if (s < 0) continue;
		uint32_t *host = 0; size_t hostsz = 0;
		vmm_t pool[POOL]; memset(pool, 0, sizeof pool);
		void *dpool[POOL] = {0}; int dfd[POOL]; size_t dsz[POOL] = {0};
		for (int i = 0; i < POOL; i++) { pool[i].fd = -1; dfd[i] = -1; }
		void *shm = 0; size_t shmsz = 0; CUdeviceptr dst = 0; int shmreg = 0;
		for (;;) {
			msg_t m; int fd = -1; reply_t r = {0};
			if (recvm(s, &m, sizeof m, &fd)) break;
			if (m.idx >= POOL || m.size > (256u << 20)) { r.status = EINVAL; snprintf(r.text, sizeof r.text, "bad idx or size"); if (fd >= 0) close(fd); sendm(s, &r, sizeof r, -1); continue; }
			if (m.size > hostsz) { free(host); hostsz = m.size; host = aligned_alloc(4096, (hostsz + 4095) / 4096 * 4096); }
			switch (m.op) {
			case OP_HELLO:
				snprintf(r.text, sizeof r.text, "ipc=%s pid=%s net=%s mnt=%s uid=%d", ipc, pid, net, mnt, getuid());
				r.v1 = cu_ok; r.v2 = getpid();
				break;
			case OP_MEMFD: // same contract: map the received fd, verify, leave a marker
			case OP_DMAHEAP: {
				void *p = mmap(0, m.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
				if (p == MAP_FAILED) { r.status = errno; snprintf(r.text, sizeof r.text, "mmap: %s", strerror(errno)); break; }
				dbsync(fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_RW);
				r.v1 = cpu_check(p, m.size, m.seq);
				((uint32_t *)p)[0] = 0xC0FFEE00u; // marker the producer must see
				dbsync(fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_RW);
				munmap(p, m.size);
				break;
			}
			case OP_CUFD: {
				if (!cu_ok) { r.status = -1; snprintf(r.text, sizeof r.text, "%s", cu_why); break; }
				vmm_t v = {0}; v.fd = -1;
				uint64_t t0 = now_ns();
				CUresult e = vmm_import(&v, fd, m.size); fd = -1;
				r.v2 = now_ns() - t0;
				if (e) { r.status = e; snprintf(r.text, sizeof r.text, "import: %s", cuerr(e)); vmm_free(&v); break; }
				r.v1 = dev_check(v.p, m.size, m.seq, host);
				cu.MemsetD32(v.p, 0xC0FFEE00u, 1); cu.CtxSynchronize();
				vmm_free(&v);
				break;
			}
			case OP_CUIPC: {
				if (!cu_ok || !cu.IpcOpenMemHandle) { r.status = -1; snprintf(r.text, sizeof r.text, "%s", cu_ok ? "no cuIpcOpenMemHandle" : cu_why); break; }
				CUdeviceptr p = 0;
				CUresult e = cu.IpcOpenMemHandle(&p, m.ipc, 1);
				if (e) { r.status = e; snprintf(r.text, sizeof r.text, "cuIpcOpenMemHandle: %s", cuerr(e)); break; }
				r.v1 = dev_check(p, m.size, m.seq, host);
				cu.MemsetD32(p, 0xC0FFEE00u, 1); cu.CtxSynchronize();
				cu.IpcCloseMemHandle(p);
				break;
			}
			case OP_POOL_CUFD: {
				if (pool[m.idx].h) vmm_free(&pool[m.idx]);
				CUresult e = vmm_import(&pool[m.idx], fd, m.size); fd = -1;
				if (e) { r.status = e; snprintf(r.text, sizeof r.text, "import: %s", cuerr(e)); }
				break;
			}
			case OP_POOL_DMA: {
				if (dpool[m.idx]) munmap(dpool[m.idx], dsz[m.idx]), dpool[m.idx] = 0;
				if (dfd[m.idx] >= 0) close(dfd[m.idx]);
				dsz[m.idx] = m.size; dfd[m.idx] = fd; fd = -1;
				dpool[m.idx] = mmap(0, m.size, PROT_READ | PROT_WRITE, MAP_SHARED, dfd[m.idx], 0);
				if (dpool[m.idx] == MAP_FAILED) { r.status = errno; dpool[m.idx] = 0; }
				break;
			}
			case OP_FRAME: {
				// arg: 1 = CUDA pool, 2 = dma pool. Consumer reads one sampled word
				// (the frame is "consumed" by whatever kernel the app runs; the
				// handoff itself is what is measured), then releases.
				if (m.arg == 1) { uint32_t w; r.status = cu.MemcpyDtoH(&w, pool[m.idx].p + 4, 4); r.v1 = w; }
				else { dbsync(dfd[m.idx], DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ); r.v1 = ((volatile uint32_t *)dpool[m.idx])[1]; dbsync(dfd[m.idx], DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ); }
				break;
			}
			case OP_IMPORT_EACH: {
				vmm_t v = {0}; v.fd = -1;
				CUresult e = vmm_import(&v, fd, m.size); fd = -1;
				if (!e) { uint32_t w; e = cu.MemcpyDtoH(&w, v.p + 4, 4); r.v1 = w; }
				r.status = e; vmm_free(&v);
				break;
			}
			case OP_SHM_SETUP: {
				// Unpin before unmapping: a stale registration on a reused
				// address range makes later copies fail CUDA_ERROR_INVALID_VALUE.
				if (shmreg) cu.MemHostUnregister(shm), shmreg = 0;
				if (shm) munmap(shm, shmsz), shm = 0;
				int f = shm_open("/gpushare-copy", O_RDWR, 0);
				if (f < 0) { r.status = errno; snprintf(r.text, sizeof r.text, "shm_open: %s", strerror(errno)); break; }
				shmsz = m.size;
				shm = mmap(0, shmsz, PROT_READ | PROT_WRITE, MAP_SHARED, f, 0); close(f);
				if (shm == MAP_FAILED) { shm = 0; r.status = errno; break; }
				if (dst) cu.MemFree(dst), dst = 0;
				if (m.arg == 1 && cu_ok) {
					cu.MemAlloc(&dst, shmsz);
					if (cu.MemHostRegister && cu.MemHostUnregister) shmreg = cu.MemHostRegister(shm, shmsz, 0) == 0; // pinned: fastest honest copy
				}
				break;
			}
			case OP_SHMCOPY: {
				// arg 1: copy shm -> own GPU buffer (the classic "camera writes shm,
				// perception uploads"); arg 2: CPU memcpy out of shm.
				uint64_t c0 = cpu_ns();
				if (m.arg == 1) { r.status = cu.MemcpyHtoD(dst, shm, m.size); r.v1 = r.status == 0; }
				else { memcpy(host, shm, m.size); r.v1 = host[1]; }
				r.v3 = cpu_ns() - c0;
				break;
			}
			case OP_BYE: break;
			}
			if (fd >= 0) close(fd);
			r.v3 = r.v3 ? r.v3 : 0;
			sendm(s, &r, sizeof r, -1);
			if (m.op == OP_BYE) break;
		}
		for (int i = 0; i < POOL; i++) { if (pool[i].h) vmm_free(&pool[i]); if (dpool[i]) munmap(dpool[i], dsz[i]); if (dfd[i] >= 0) close(dfd[i]); }
		if (shmreg) cu.MemHostUnregister(shm);
		if (shm) munmap(shm, shmsz);
		if (dst) cu.MemFree(dst);
		free(host);
		close(s);
		jout("\"event\":\"session_done\"");
	}
}

// ---------- producer ----------
static int S;
static reply_t call(msg_t *m, int fd) {
	reply_t r = {0};
	if (sendm(S, m, sizeof *m, fd) || recvm(S, &r, sizeof r, 0)) { r.status = -9999; snprintf(r.text, sizeof r.text, "socket: %s", strerror(errno)); }
	return r;
}

static const char *heap_path(void) {
	static char best[300];
	const char *pref[] = {"system", "linux,cma", "reserved", 0};
	for (int i = 0; pref[i]; i++) { snprintf(best, sizeof best, "/dev/dma_heap/%s", pref[i]); if (access(best, R_OK) == 0) return best; }
	DIR *d = opendir("/dev/dma_heap"); struct dirent *e;
	while (d && (e = readdir(d))) if (e->d_name[0] != '.') { snprintf(best, sizeof best, "/dev/dma_heap/%s", e->d_name); closedir(d); return best; }
	if (d) closedir(d);
	return 0;
}
static int heap_alloc(const char *heap, size_t sz) {
	int h = open(heap, O_RDONLY | O_CLOEXEC);
	if (h < 0) return -errno;
	struct dma_heap_allocation_data a = {.len = sz, .fd_flags = O_RDWR | O_CLOEXEC};
	int rc = ioctl(h, DMA_HEAP_IOCTL_ALLOC, &a);
	int e = errno; close(h);
	return rc ? -e : (int)a.fd;
}

// kind 0: memfd, 1: dma-heap. Returns an fd or -errno.
static int alloc_fd(int kind, const char *heap, size_t sz) {
	if (kind) return heap_alloc(heap, sz);
	int fd = memfd_create("gpushare", MFD_CLOEXEC);
	if (fd < 0) return -errno;
	if (ftruncate(fd, sz)) { int e = errno; close(fd); return -e; }
	return fd;
}

static void heaps_json(char *out, size_t sz) {
	out[0] = 0; DIR *d = opendir("/dev/dma_heap"); struct dirent *e; size_t n = 0;
	while (d && (e = readdir(d))) if (e->d_name[0] != '.') n += snprintf(out + n, sz - n, "%s%s", n ? "," : "", e->d_name);
	if (d) closedir(d);
}

struct frame { const char *name; size_t bytes; };
static const struct frame FRAMES[] = {
	{"1080p_nv12", 1920 * 1080 * 3 / 2},
	{"1080p_rgba", 1920 * 1080 * 4},
	{"4k_rgba", 3840 * 2160 * 4},
};

static int producer(const char *path, int iters) {
	role = "producer";
	struct sockaddr_un a = {.sun_family = AF_UNIX};
	snprintf(a.sun_path, sizeof a.sun_path, "%s", path);
	for (int i = 0; i < 300; i++) {
		S = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
		if (connect(S, (void *)&a, sizeof a) == 0) break;
		close(S); S = -1; usleep(200000);
	}
	if (S < 0) { jout("\"error\":\"connect %s: %s\"", path, strerror(errno)); return 1; }
	cuda_load();

	// 1. environment and namespaces
	char ipc[64], pid[64], net[64], mnt[64], heaps[256];
	nsid("ipc", ipc, 64); nsid("pid", pid, 64); nsid("net", net, 64); nsid("mnt", mnt, 64);
	heaps_json(heaps, sizeof heaps);
	msg_t m = {.op = OP_HELLO};
	reply_t r = call(&m, -1);
	int drv = 0; char name[128] = "";
	if (cu_ok) { cu.DriverGetVersion(&drv); cu.DeviceGetName(name, sizeof name, cudev); }
	int integ = 0, vmm = 0, fdh = 0;
	if (cu_ok) { cu.DeviceGetAttribute(&integ, 18, cudev); cu.DeviceGetAttribute(&vmm, 102, cudev); cu.DeviceGetAttribute(&fdh, 103, cudev); }
	jout("\"test\":\"env\",\"producer_ns\":\"ipc=%s pid=%s net=%s mnt=%s uid=%d\",\"consumer_ns\":\"%s\",\"cuda\":%d,\"cuda_why\":\"%s\",\"consumer_cuda\":%" PRIu64 ",\"driver\":%d,\"gpu\":\"%s\",\"integrated\":%d,\"vmm_supported\":%d,\"posix_fd_handle_supported\":%d,\"dma_heaps\":\"%s\"",
	     ipc, pid, net, mnt, getuid(), r.text, cu_ok, cu_why, r.v1, drv, name, integ, vmm, fdh, heaps);

	size_t big = FRAMES[2].bytes;
	// Every CUDA buffer is rounded up to the allocation granularity (2 MiB on
	// Orin), and the probe fills and copies whole buffers: size the host
	// staging buffer for the largest rounded allocation, not the frame.
	size_t hostsz = (big + 4095) / 4096 * 4096;
	if (cu_ok) { CUmemAllocationProp pr; size_t g = 0; if (!vmm_prop(&pr, &g) && g) hostsz = (big + g - 1) / g * g; }
	uint32_t *host = aligned_alloc(4096, hostsz);

	// 2. fd pass of CPU-visible buffers: memfd (any Linux, the mechanism
	// itself) and dma-heap (what cameras, encoders and GPUs import).
	// Correctness and zero-copy proof: the consumer writes a marker the
	// producer must then see in its own mapping.
	const char *heap = heap_path();
	for (int kind = 0; kind < 2; kind++) {
		const char *test = kind ? "dmaheap" : "memfd";
		if (kind && !heap) { jout("\"test\":\"dmaheap\",\"ok\":false,\"why\":\"no /dev/dma_heap nodes visible\""); continue; }
		int fd = alloc_fd(kind, heap, big);
		if (fd < 0) { jout("\"test\":\"%s\",\"ok\":false,\"heap\":\"%s\",\"why\":\"alloc: %s\"", test, kind ? heap : "memfd", strerror(-fd)); continue; }
		uint32_t *p = mmap(0, big, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
		if (p == MAP_FAILED) { jout("\"test\":\"%s\",\"ok\":false,\"why\":\"mmap: %s\"", test, strerror(errno)); close(fd); continue; }
		dbsync(fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE); cpu_fill(p, big, 7); dbsync(fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE);
		m = (msg_t){.op = kind ? OP_DMAHEAP : OP_MEMFD, .size = big, .seq = 7};
		uint64_t t0 = now_ns(); r = call(&m, fd); uint64_t dt = now_ns() - t0;
		dbsync(fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ);
		int shared = p[0] == 0xC0FFEE00u;
		dbsync(fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
		jout("\"test\":\"%s\",\"ok\":%s,\"heap\":\"%s\",\"bytes\":%zu,\"consumer_verified\":%" PRIu64 ",\"same_physical_memory\":%d,\"roundtrip_us\":%.1f,\"status\":%d,\"why\":\"%s\"",
		     test, (r.status == 0 && r.v1 && shared) ? "true" : "false", kind ? heap : "memfd", big, r.v1, shared, dt / 1000.0, r.status, r.text);
		munmap(p, big); close(fd);
	}

	// 3. CUDA VMM POSIX fd
	if (!cu_ok) jout("\"test\":\"cuda_fd\",\"ok\":false,\"why\":\"%s\"", cu_why);
	else {
		vmm_t v = {0}; v.fd = -1;
		step = "cuda_fd: create and export";
		CUresult e = vmm_create(&v, big);
		if (!e && v.sz > hostsz) e = 2; // CUDA_ERROR_OUT_OF_MEMORY: never overrun the staging buffer
		if (e) jout("\"test\":\"cuda_fd\",\"ok\":false,\"why\":\"create/export: %s\"", cuerr(e));
		else {
			step = "cuda_fd: fill";
			cpu_fill(host, v.sz, 11); cu.MemcpyHtoD(v.p, host, v.sz); cu.CtxSynchronize();
			step = "cuda_fd: consumer import";
			m = (msg_t){.op = OP_CUFD, .size = v.sz, .seq = 11};
			int dup_fd = dup(v.fd);
			uint64_t t0 = now_ns(); r = call(&m, dup_fd); uint64_t dt = now_ns() - t0; close(dup_fd);
			uint32_t w = 0; cu.MemcpyDtoH(&w, v.p, 4);
			int shared = w == 0xC0FFEE00u;
			jout("\"test\":\"cuda_fd\",\"ok\":%s,\"bytes\":%zu,\"consumer_verified\":%" PRIu64 ",\"same_device_memory\":%d,\"consumer_import_map_us\":%.1f,\"roundtrip_us\":%.1f,\"status\":%d,\"why\":\"%s\"",
			     (r.status == 0 && r.v1 && shared) ? "true" : "false", v.sz, r.v1, shared, r.v2 / 1000.0, dt / 1000.0, r.status, r.text);
		}
		vmm_free(&v);
	}

	// 4. legacy CUDA IPC handle (separate pid namespaces)
	if (cu_ok && cu.IpcGetMemHandle) {
		CUdeviceptr p = 0; CUresult e = cu.MemAlloc(&p, big);
		CUipcMemHandle hnd;
		if (!e) e = cu.IpcGetMemHandle(&hnd, p);
		if (e) jout("\"test\":\"cuda_ipc_legacy\",\"ok\":false,\"why\":\"producer: %s\"", cuerr(e));
		else {
			step = "cuda_ipc_legacy";
			cpu_fill(host, big, 13); cu.MemcpyHtoD(p, host, big); cu.CtxSynchronize();
			m = (msg_t){.op = OP_CUIPC, .size = big, .seq = 13, .ipc = hnd};
			r = call(&m, -1);
			uint32_t w = 0; cu.MemcpyDtoH(&w, p, 4);
			jout("\"test\":\"cuda_ipc_legacy\",\"ok\":%s,\"consumer_verified\":%" PRIu64 ",\"same_device_memory\":%d,\"status\":%d,\"why\":\"%s\"",
			     (r.status == 0 && r.v1 && w == 0xC0FFEE00u) ? "true" : "false", r.v1, w == 0xC0FFEE00u, r.status, r.text);
		}
		if (p) cu.MemFree(p);
	}

	// 5. per-frame benchmarks
	for (size_t fi = 0; fi < sizeof FRAMES / sizeof *FRAMES; fi++) {
		const struct frame *F = &FRAMES[fi];
		uint64_t *lat = calloc(iters, sizeof *lat);
		double p50, p99, mean;

		// 5a. zero-copy CUDA pool: fds exported once, descriptor per frame.
		step = F->name;
		if (cu_ok) {
			vmm_t pool[POOL]; int ok = 1;
			for (int i = 0; i < POOL && ok; i++) {
				pool[i] = (vmm_t){0}; pool[i].fd = -1;
				if (vmm_create(&pool[i], F->bytes)) { ok = 0; break; }
				int d = dup(pool[i].fd);
				m = (msg_t){.op = OP_POOL_CUFD, .idx = i, .size = pool[i].sz};
				r = call(&m, d); close(d);
				if (r.status) ok = 0;
			}
			if (ok) {
				uint64_t c0 = cpu_ns();
				for (int k = 0; k < iters; k++) {
					int i = k % POOL;
					cu.MemsetD32(pool[i].p, (unsigned)k, 2); cu.CtxSynchronize(); // "producer wrote frame k"
					m = (msg_t){.op = OP_FRAME, .idx = i, .size = pool[i].sz, .seq = k, .arg = 1};
					uint64_t t0 = now_ns(); r = call(&m, -1); lat[k] = now_ns() - t0;
					if (r.status || r.v1 != (uint32_t)k) { ok = 0; break; }
				}
				uint64_t cpu = cpu_ns() - c0;
				if (ok) { stats(lat, iters, &p50, &p99, &mean);
					jout("\"bench\":\"cuda_zero_copy_pool\",\"frame\":\"%s\",\"bytes\":%zu,\"iters\":%d,\"handoff_p50_us\":%.1f,\"handoff_p99_us\":%.1f,\"handoff_mean_us\":%.1f,\"producer_cpu_us_per_frame\":%.1f,\"bytes_copied_per_frame\":0",
					     F->name, F->bytes, iters, p50, p99, mean, cpu / 1000.0 / iters); }
				else jout("\"bench\":\"cuda_zero_copy_pool\",\"frame\":\"%s\",\"ok\":false,\"status\":%d,\"why\":\"%s\"", F->name, r.status, r.text);
			} else jout("\"bench\":\"cuda_zero_copy_pool\",\"frame\":\"%s\",\"ok\":false,\"status\":%d,\"why\":\"%s\"", F->name, r.status, r.text);
			for (int i = 0; i < POOL; i++) vmm_free(&pool[i]);

			// 5b. naive: export+import an fd every frame (what not to do).
			vmm_t v = {0}; v.fd = -1;
			if (!vmm_create(&v, F->bytes)) {
				int n = iters < 200 ? iters : 200; int okk = 1;
				for (int k = 0; k < n; k++) {
					cu.MemsetD32(v.p, (unsigned)k, 2); cu.CtxSynchronize();
					int d = dup(v.fd);
					m = (msg_t){.op = OP_IMPORT_EACH, .size = v.sz, .seq = k};
					uint64_t t0 = now_ns(); r = call(&m, d); lat[k] = now_ns() - t0; close(d);
					if (r.status || r.v1 != (uint32_t)k) { okk = 0; break; }
				}
				if (okk) { stats(lat, n, &p50, &p99, &mean);
					jout("\"bench\":\"cuda_import_every_frame\",\"frame\":\"%s\",\"bytes\":%zu,\"iters\":%d,\"handoff_p50_us\":%.1f,\"handoff_p99_us\":%.1f,\"handoff_mean_us\":%.1f",
					     F->name, F->bytes, n, p50, p99, mean); }
				else jout("\"bench\":\"cuda_import_every_frame\",\"frame\":\"%s\",\"ok\":false,\"status\":%d,\"why\":\"%s\"", F->name, r.status, r.text);
			}
			vmm_free(&v);
		}

		// 5c. fd pools (CPU-visible zero copy): memfd everywhere, dma-heap
		// where the device exposes it (V4L2, encoder and GPU import buffers).
		for (int kind = 0; kind < 2; kind++) {
			if (kind && !heap) continue;
			const char *bench = kind ? "dmabuf_zero_copy_pool" : "memfd_zero_copy_pool";
			int fds[POOL]; uint32_t *ps[POOL]; int ok = 1;
			for (int i = 0; i < POOL; i++) {
				fds[i] = alloc_fd(kind, heap, F->bytes);
				if (fds[i] < 0) { ok = 0; ps[i] = 0; continue; }
				ps[i] = mmap(0, F->bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fds[i], 0);
				m = (msg_t){.op = OP_POOL_DMA, .idx = i, .size = F->bytes};
				r = call(&m, fds[i]);
				if (r.status) ok = 0;
			}
			if (ok) {
				uint64_t c0 = cpu_ns();
				for (int k = 0; k < iters; k++) {
					int i = k % POOL;
					dbsync(fds[i], DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE); ps[i][1] = (uint32_t)k; dbsync(fds[i], DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE);
					m = (msg_t){.op = OP_FRAME, .idx = i, .size = F->bytes, .seq = k, .arg = 2};
					uint64_t t0 = now_ns(); r = call(&m, -1); lat[k] = now_ns() - t0;
					if (r.status || r.v1 != (uint32_t)k) { ok = 0; break; }
				}
				uint64_t cpu = cpu_ns() - c0;
				if (ok) { stats(lat, iters, &p50, &p99, &mean);
					jout("\"bench\":\"%s\",\"frame\":\"%s\",\"bytes\":%zu,\"iters\":%d,\"handoff_p50_us\":%.1f,\"handoff_p99_us\":%.1f,\"handoff_mean_us\":%.1f,\"producer_cpu_us_per_frame\":%.1f,\"bytes_copied_per_frame\":0",
					     bench, F->name, F->bytes, iters, p50, p99, mean, cpu / 1000.0 / iters); }
				else jout("\"bench\":\"%s\",\"frame\":\"%s\",\"ok\":false,\"status\":%d", bench, F->name, r.status);
			} else jout("\"bench\":\"%s\",\"frame\":\"%s\",\"ok\":false,\"why\":\"alloc or map failed\"", bench, F->name);
			for (int i = 0; i < POOL; i++) { if (ps[i] && ps[i] != MAP_FAILED) munmap(ps[i], F->bytes); if (fds[i] >= 0) close(fds[i]); }
		}

		// 5d/5e. copy baselines through the shared /dev/shm (what you get
		// without fd passing): GPU->shm->GPU, and CPU memcpy in and out.
		int sf = shm_open("/gpushare-copy", O_CREAT | O_RDWR, 0666);
		if (sf < 0 || ftruncate(sf, F->bytes)) jout("\"bench\":\"shm_copy\",\"frame\":\"%s\",\"ok\":false,\"why\":\"shm: %s\"", F->name, strerror(errno));
		else {
			void *shm = mmap(0, F->bytes, PROT_READ | PROT_WRITE, MAP_SHARED, sf, 0);
			for (int mode = 1; mode <= 2; mode++) {
				if (mode == 1 && !cu_ok) continue;
				CUdeviceptr src = 0;
				if (mode == 1) { cu.MemAlloc(&src, F->bytes); cu.MemsetD8(src, 0x5a, F->bytes); if (cu.MemHostRegister) cu.MemHostRegister(shm, F->bytes, 0); }
				else cpu_fill(host, F->bytes, 3);
				m = (msg_t){.op = OP_SHM_SETUP, .size = F->bytes, .arg = mode};
				r = call(&m, -1);
				if (r.status) { jout("\"bench\":\"%s\",\"frame\":\"%s\",\"ok\":false,\"status\":%d,\"why\":\"%s\"", mode == 1 ? "gpu_copy_via_shm" : "cpu_copy_via_shm", F->name, r.status, r.text); }
				else {
					uint64_t cons_cpu = 0, c0 = cpu_ns(); int ok = 1;
					for (int k = 0; k < iters; k++) {
						uint64_t t0 = now_ns();
						if (mode == 1) { if (cu.MemcpyDtoH(shm, src, F->bytes)) { ok = 0; break; } }
						else memcpy(shm, host, F->bytes);
						m = (msg_t){.op = OP_SHMCOPY, .size = F->bytes, .seq = k, .arg = mode};
						r = call(&m, -1); lat[k] = now_ns() - t0; cons_cpu += r.v3;
						if (r.status) { ok = 0; break; }
					}
					uint64_t cpu = cpu_ns() - c0;
					if (ok) { stats(lat, iters, &p50, &p99, &mean);
						jout("\"bench\":\"%s\",\"frame\":\"%s\",\"bytes\":%zu,\"iters\":%d,\"handoff_p50_us\":%.1f,\"handoff_p99_us\":%.1f,\"handoff_mean_us\":%.1f,\"producer_cpu_us_per_frame\":%.1f,\"consumer_cpu_us_per_frame\":%.1f,\"bytes_copied_per_frame\":%zu,\"effective_GBps\":%.2f",
						     mode == 1 ? "gpu_copy_via_shm" : "cpu_copy_via_shm", F->name, F->bytes, iters, p50, p99, mean, cpu / 1000.0 / iters, cons_cpu / 1000.0 / iters, 2 * F->bytes, 2.0 * F->bytes / (mean * 1000.0)); }
					else jout("\"bench\":\"%s\",\"frame\":\"%s\",\"ok\":false,\"status\":%d,\"why\":\"%s\"", mode == 1 ? "gpu_copy_via_shm" : "cpu_copy_via_shm", F->name, r.status, r.text);
				}
				if (mode == 1) { if (cu.MemHostUnregister) cu.MemHostUnregister(shm); cu.MemFree(src); }
			}
			munmap(shm, F->bytes);
		}
		if (sf >= 0) close(sf);
		shm_unlink("/gpushare-copy");
		free(lat);
	}

	m = (msg_t){.op = OP_BYE}; call(&m, -1);
	jout("\"event\":\"done\"");
	return 0;
}

int main(int argc, char **argv) {
	setvbuf(stdout, 0, _IOLBF, 0);
	signal(SIGSEGV, on_fault); signal(SIGBUS, on_fault); signal(SIGFPE, on_fault); signal(SIGILL, on_fault);
	if (argc < 3) { fprintf(stderr, "usage: gpushare consumer|producer SOCKET [ITERS]\n"); return 2; }
	if (!strcmp(argv[1], "consumer")) return consumer(argv[2]);
	int iters = argc > 3 ? atoi(argv[3]) : 1000;
	if (iters < 10) iters = 10;
	if (iters > 100000) iters = 100000;
	const char *out = getenv("GPUSHARE_OUT");
	if (out && *out) outf = fopen(out, "w");
	int rc = producer(argv[2], iters);
	if (outf) fclose(outf), outf = 0;
	// Keep the container alive so logs can be read and the set stays RUNNING.
	if (getenv("GPUSHARE_STAY")) for (;;) pause();
	return rc;
}
