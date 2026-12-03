/*
 * oclburn.c — burn GPU OpenCL universel avec vérification des résultats (BenchSuite).
 *
 * Charge en continu tout GPU doté d'un pilote OpenCL (Intel Arc/Xe, AMD ROCm/RDNA/CDNA/Rusticl, NVIDIA, OpenCL 1.2+),
 * simultanément sur plusieurs cartes, en vérifiant chaque résultat contre une référence (erreurs calcul & VRAM comptées).
 *
 * Modes (-M) :
 *   power   : chauffe TDP maximale stable et plate (FP32 FMA haute entropie + INT32 dual-issue + trafic continu VRAM/L2
 *             intégré sans dents de scie, file 3 lots en vol, workgroup explicite) + vérification bit-à-bit.
 *   all     : calcul complet (entiers exacts, FP32 FMA, FP16 si disponible) + test de motifs sur ~90 % de la VRAM.
 *   compute : calcul complet seul (entiers, FP32, FP16).
 *   memory  : test de motifs sur la VRAM seule.
 *
 * Aucune dépendance de compilation hors gcc : l'API OpenCL est chargée avec dlopen("libOpenCL.so.1") et déclarée ici
 * (pas besoin des en-têtes CL/cl.h). Compilation :  gcc -O2 -pthread -o oclburn oclburn.c -ldl
 *
 * Usage :  oclburn -l [--no-dedup] [--cpu]   liste les périphériques
 *          oclburn [-d 0,1] [-t 300] [-m 90] [-M power|all|compute|memory] [-i 5] [-w 4096] [-F 1|2|4] [--no-dedup] [--cpu]
 * Sortie (lignes « clé=valeur ») : DEVICE, DEDUP, START, CALIB, MEMORY, STAT, ERROR, FAIL, RESULT, SUMMARY.
 * Codes de retour : 0 = aucune erreur, 3 = erreurs de calcul/mémoire détectées, 2 = échec, 1 = usage.
 * Licence : code BenchSuite (libre), sans reprise de code tiers.
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <stdint.h>
#include <stddef.h>
#include <dlfcn.h>
#include <pthread.h>
#include <signal.h>
#include <time.h>
#include <unistd.h>

/* ───────────── OpenCL minimal (chargé dynamiquement) ───────────── */
typedef int32_t cl_int; typedef uint32_t cl_uint; typedef uint64_t cl_ulong; typedef cl_ulong cl_bitfield;
typedef float cl_float; typedef intptr_t cl_prop;
typedef void *cl_platform_id, *cl_device_id, *cl_context, *cl_command_queue, *cl_mem, *cl_program, *cl_kernel, *cl_event;
#define CL_SUCCESS 0
#define CL_INVALID_WORK_GROUP_SIZE -54
#define CL_DEVICE_TYPE_CPU 2ULL
#define CL_DEVICE_TYPE_GPU 4ULL
#define CL_DEVICE_TYPE_ACCELERATOR 8ULL
#define CL_DEVICE_TYPE_ALL 0xFFFFFFFFULL
#define CL_DEVICE_TYPE 0x1000
#define CL_DEVICE_MAX_COMPUTE_UNITS 0x1002
#define CL_DEVICE_MAX_WORK_GROUP_SIZE 0x1004
#define CL_DEVICE_MAX_CLOCK_FREQUENCY 0x100C
#define CL_DEVICE_MAX_MEM_ALLOC_SIZE 0x1010
#define CL_DEVICE_GLOBAL_MEM_SIZE 0x101F
#define CL_DEVICE_LOCAL_MEM_SIZE 0x1023
#define CL_DEVICE_NAME 0x102B
#define CL_DEVICE_VENDOR 0x102C
#define CL_DEVICE_EXTENSIONS 0x1030
#define CL_DEVICE_HOST_UNIFIED_MEMORY 0x1035
#define CL_PLATFORM_NAME 0x0902
#define CL_CONTEXT_PLATFORM 0x1084
#define CL_MEM_READ_WRITE 1ULL
#define CL_PROGRAM_BUILD_LOG 0x1183
#define CL_KERNEL_WORK_GROUP_SIZE 0x11B0
#define CL_KERNEL_PREFERRED_WORK_GROUP_SIZE_MULTIPLE 0x11B3
#define CL_EVENT_COMMAND_EXECUTION_STATUS 0x11D3
#define CL_DEVICE_PCI_BUS_INFO_KHR 0x410F
#define CL_DEVICE_PCI_BUS_ID_NV 0x4008
#define CL_DEVICE_PCI_SLOT_ID_NV 0x4009
#define CL_DEVICE_TOPOLOGY_AMD 0x4037

#define CL_FUNCS(X) \
 X(cl_int, clGetPlatformIDs, (cl_uint, cl_platform_id*, cl_uint*)) \
 X(cl_int, clGetPlatformInfo, (cl_platform_id, cl_uint, size_t, void*, size_t*)) \
 X(cl_int, clGetDeviceIDs, (cl_platform_id, cl_bitfield, cl_uint, cl_device_id*, cl_uint*)) \
 X(cl_int, clGetDeviceInfo, (cl_device_id, cl_uint, size_t, void*, size_t*)) \
 X(cl_context, clCreateContext, (const cl_prop*, cl_uint, const cl_device_id*, void*, void*, cl_int*)) \
 X(cl_command_queue, clCreateCommandQueue, (cl_context, cl_device_id, cl_bitfield, cl_int*)) \
 X(cl_mem, clCreateBuffer, (cl_context, cl_bitfield, size_t, void*, cl_int*)) \
 X(cl_program, clCreateProgramWithSource, (cl_context, cl_uint, const char**, const size_t*, cl_int*)) \
 X(cl_int, clBuildProgram, (cl_program, cl_uint, const cl_device_id*, const char*, void*, void*)) \
 X(cl_int, clGetProgramBuildInfo, (cl_program, cl_device_id, cl_uint, size_t, void*, size_t*)) \
 X(cl_kernel, clCreateKernel, (cl_program, const char*, cl_int*)) \
 X(cl_int, clSetKernelArg, (cl_kernel, cl_uint, size_t, const void*)) \
 X(cl_int, clEnqueueNDRangeKernel, (cl_command_queue, cl_kernel, cl_uint, const size_t*, const size_t*, const size_t*, cl_uint, const cl_event*, cl_event*)) \
 X(cl_int, clEnqueueReadBuffer, (cl_command_queue, cl_mem, cl_uint, size_t, size_t, void*, cl_uint, const cl_event*, cl_event*)) \
 X(cl_int, clEnqueueWriteBuffer, (cl_command_queue, cl_mem, cl_uint, size_t, size_t, const void*, cl_uint, const cl_event*, cl_event*)) \
 X(cl_int, clFlush, (cl_command_queue)) \
 X(cl_int, clFinish, (cl_command_queue)) \
 X(cl_int, clWaitForEvents, (cl_uint, const cl_event*)) \
 X(cl_int, clGetEventInfo, (cl_event, cl_uint, size_t, void*, size_t*)) \
 X(cl_int, clReleaseEvent, (cl_event)) \
 X(cl_int, clReleaseMemObject, (cl_mem)) \
 X(cl_int, clReleaseKernel, (cl_kernel)) \
 X(cl_int, clReleaseProgram, (cl_program)) \
 X(cl_int, clReleaseCommandQueue, (cl_command_queue)) \
 X(cl_int, clReleaseContext, (cl_context))
#define CL_DECL(ret, name, args) static ret (*p_##name) args;
CL_FUNCS(CL_DECL)
static cl_int (*p_clGetKernelWorkGroupInfo)(cl_kernel, cl_device_id, cl_uint, size_t, void*, size_t*) = NULL;

static int cl_load(void) {
    void *h = dlopen("libOpenCL.so.1", RTLD_NOW);
    if (!h) h = dlopen("libOpenCL.so", RTLD_NOW);
    if (!h) { fprintf(stderr, "NOOPENCL libOpenCL.so.1 introuvable (sudo apt install ocl-icd-libopencl1 + pilote OpenCL du GPU)\n"); return -1; }
#define CL_LOAD(ret, name, args) p_##name = (ret (*) args)dlsym(h, #name); if (!p_##name) { fprintf(stderr, "NOOPENCL symbole manquant : %s\n", #name); return -1; }
    CL_FUNCS(CL_LOAD)
    p_clGetKernelWorkGroupInfo = (cl_int (*)(cl_kernel, cl_device_id, cl_uint, size_t, void*, size_t*))dlsym(h, "clGetKernelWorkGroupInfo");
    return 0;
}

/* ───────────── état global ───────────── */
#define INFLIGHT 3
static volatile sig_atomic_t g_stop = 0;
static double g_start;
static void on_sig(int s) { (void)s; g_stop = 1; }
static double now_s(void) { struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return ts.tv_sec + ts.tv_nsec * 1e-9; }
#define ADD(p, v) __atomic_fetch_add((p), (uint64_t)(v), __ATOMIC_RELAXED)
#define GET(p) __atomic_load_n((p), __ATOMIC_RELAXED)

typedef struct {
    int idx;                      /* index dans la liste affichée par -l */
    cl_platform_id plat; cl_device_id dev; cl_context ctx;
    char name[160], plat_name[160], vendor[128], type[8], pci[20];
    char *exts;                   /* alloué dynamiquement : aucune troncature même au-delà de 4 Ko */
    cl_uint cu, mhz; cl_ulong gmem, maxalloc, lmem; size_t max_wg;
    int igpu, fp16, plat_rank;
    size_t global, lsize;         /* work-items par lancement et taille de workgroup explicite */
    int do_compute, do_memory, power_only; int vram_pct;
    uint64_t fp32_flops, fp16_flops, int_ops, mem_bytes, c_err, m_err, launches, passes, mem_tested;
    int failed; int c_ready; char fail_msg[400];
    pthread_t th_c, th_m; int run_c, run_m;
} Dev;
static pthread_mutex_t g_print = PTHREAD_MUTEX_INITIALIZER;
static int g_errors_printed = 0;

static void dev_fail(Dev *d, const char *what, cl_int e) {
    pthread_mutex_lock(&g_print);
    __atomic_store_n(&d->failed, 1, __ATOMIC_RELEASE);
    snprintf(d->fail_msg, sizeof d->fail_msg, "%s (code OpenCL %d)", what, e);
    printf("FAIL dev=%d what=\"%s\" code=%d\n", d->idx, what, e); fflush(stdout);
    pthread_mutex_unlock(&g_print);
}
static void report_error(Dev *d, const char *kind, const char *detail, uint64_t count) {
    pthread_mutex_lock(&g_print);
    if (g_errors_printed < 200) {
        g_errors_printed++;
        printf("ERROR dev=%d kind=%s t=%.1f count=%llu detail=\"%s\"\n", d->idx, kind, now_s() - g_start, (unsigned long long)count, detail);
        fflush(stdout);
    }
    pthread_mutex_unlock(&g_print);
}

/* ───────────── noyaux OpenCL C (compatibles OpenCL 1.2 / 2.x / 3.0) ───────────── */
static const char *SRC_COMMON =
"#ifdef cl_khr_global_int32_base_atomics\n"
"#pragma OPENCL EXTENSION cl_khr_global_int32_base_atomics : enable\n"
"#endif\n"
"__kernel void k_int(__global uint *out, uint seed, uint iters){\n"
" uint i=get_global_id(0);\n"
" uint a=i*2654435761u^seed, b=(i+1u)*40503u+seed, c=a^0x9E3779B9u, d=b+0x7F4A7C15u;\n"
" for(uint k=0;k<iters;k++){\n"
"  a=a*1664525u+1013904223u; b^=(a<<13)|(a>>19); c+=b*2246822519u; d=(d^c)*3266489917u+(a>>7);\n"
"  a=rotate(a,5u)^d; b+=c^(d>>3); c=rotate(c,11u)+a; d^=b*668265263u;\n"
" }\n"
" out[i]=a^b^c^d;\n"
"}\n"
"__kernel void k_cmp(__global const uint *a, __global const uint *b, __global uint *err, uint base){\n"
" uint i=get_global_id(0); uint x=a[i], y=b[i];\n"
" if(x!=y){ uint c=atomic_inc(&err[base]); if(c<4u){ err[base+1u+3u*c]=i; err[base+2u+3u*c]=y; err[base+3u+3u*c]=x; } }\n"
"}\n"
"__kernel void k_vinit(__global uint4 *vbuf, uint nvec){\n"
" uint i=get_global_id(0);\n"
" if(i>=nvec) return;\n"
" uint x=i*2654435761u^0xA5A55A5Au;\n"
" uint y=rotate(x,7u)*2246822519u+0x3C6EF372u;\n"
" uint z=rotate(y,13u)^0x9E3779B9u;\n"
" uint w=(z^x)*3266489917u+0x165667B1u;\n"
" vbuf[i]=(uint4)(x,y,z,w);\n"
"}\n";

/* FP32 / FP16 (mode all / compute) : 8 accumulateurs vectoriels indépendants, 4 FMA par accumulateur et par itération.
   Multiplicateur irrationnel strictement contractant (|m| < 0.7) : les 23 bits de mantisse basculent à chaque cycle (consommation
   maximale sans débordement). Tous les bits des accumulateurs sont repliés dans h pour conserver toute erreur transitoire. */
static int g_fold = 1;      /* repli de la somme de contrôle toutes les g_fold séries de FMA (1, 2 ou 4) : 1 = détection maximale */
static char *gen_fma_src(int half) {
    size_t cap = 24576; char *s = malloc(cap); size_t n = 0;
    const char *T = half ? "half4" : "float4", *S = half ? "half" : "float";
    n += snprintf(s + n, cap - n, "%s__kernel void %s(__global uint *out, float s0, uint iters){\n uint i=get_global_id(0); float f=(float)(i&1023u)*1e-4f+s0;\n",
                  half ? "#pragma OPENCL EXTENSION cl_khr_fp16 : enable\n" : "", half ? "k_half" : "k_fma");
    n += snprintf(s + n, cap - n, " %s a0=(%s)((%s)f,(%s)(f+.13f),(%s)(-f-.27f),(%s)(f+.41f));\n", T, T, S, S, S, S);
    for (int k = 1; k < 8; k++) n += snprintf(s + n, cap - n, " %s a%d=a0+(%s)((%s)(%.4ff),(%s)(%.4ff),(%s)(%.4ff),(%s)(%.4ff));\n",
                                              T, k, T, S, k * 0.017f, S, -k * 0.023f, S, k * 0.031f, S, -k * 0.019f);
    n += snprintf(s + n, cap - n, " const %s m=(%s)((%s)0.618034f,(%s)(-0.577350f),(%s)0.666667f,(%s)(-0.531254f));\n"
                  " uint sd=i*2654435761u+0x1234567u, h=2166136261u;\n"
                  " for(uint k=0;k<iters;k++){\n", T, T, S, S, S, S);
    for (int r = 0; r < 4; r++) {
        n += snprintf(s + n, cap - n, "  sd=sd*1664525u+1013904223u; %s c%d=(%s)((%s)as_float((sd>>9)|0x3F800000u),(%s)(-as_float((rotate(sd,7u)>>9)|0x3F800000u)),"
                      "(%s)as_float((rotate(sd,13u)>>9)|0x3F800000u),(%s)(-as_float((rotate(sd,21u)>>9)|0x3F800000u)));\n", T, r, T, S, S, S, S);
        for (int k = 0; k < 8; k++) n += snprintf(s + n, cap - n, "  a%d=fma(a%d,m,c%d);", k, k, r);
        n += snprintf(s + n, cap - n, "\n");
        if (((r + 1) % g_fold) == 0) {
            if (half) {
                n += snprintf(s + n, cap - n, "  { uint4 t=as_uint4(convert_float4(a0))^as_uint4(convert_float4(a1))^as_uint4(convert_float4(a2))^as_uint4(convert_float4(a3))"
                              "^as_uint4(convert_float4(a4))^as_uint4(convert_float4(a5))^as_uint4(convert_float4(a6))^as_uint4(convert_float4(a7));\n");
            } else {
                n += snprintf(s + n, cap - n, "  { uint4 t=as_uint4(a0)^as_uint4(a1)^as_uint4(a2)^as_uint4(a3)^as_uint4(a4)^as_uint4(a5)^as_uint4(a6)^as_uint4(a7);\n");
            }
            n += snprintf(s + n, cap - n, "  h=(h^t.x^rotate(t.y,7u)^rotate(t.z,13u)^rotate(t.w,19u))*16777619u+k; }\n");
        }
    }
    n += snprintf(s + n, cap - n, " }\n");
    n += snprintf(s + n, cap - n, " %s r=a0+a1+a2+a3+a4+a5+a6+a7; out[i]=h^as_uint((float)r.x+(float)r.y+(float)r.z+(float)r.w);\n}\n", T);
    return s;
}

/* Noyau TDP maximal et stable (mode -M power) :
   - 6 accumulateurs float4 (pression registres contenue -> occupancy maximale sur Intel Xe, AMD RDNA/CDNA et NVIDIA) ;
   - Multiplicateurs irrationnels contractants (|m| < 0.7) : basculement complet des 23 bits de mantisse à chaque FMA ;
   - 24 vagues de 6 FMA float4 = 144 FMA float4 = 1 152 FLOPs/itération ;
   - ALU INT32 entrelacée en dual-issue (ia, ib) sur les vagues ;
   - Trafic VRAM / cache L2 continu intégré (1 lecture uint4 coalescée par itération externe avec grand pas premier) :
     sollicite les contrôleurs GDDR/HBM à débit régulier pour atteindre 100 % du TDP et chauffer la VRAM SANS dents de scie ;
   - Somme de contrôle exacte h : toute erreur FP32, INT32, L2 ou VRAM est immédiatement détectée. */
static char *gen_power_src(void) {
    size_t cap = 32768; char *s = malloc(cap); size_t n = 0;
    n += snprintf(s + n, cap - n,
        "__kernel void k_power(__global uint *out, __global const uint4 *vbuf, uint vmask, float s0, uint iters){\n"
        " uint i=get_global_id(0); float f=(float)(i&1023u)*1e-4f+s0;\n"
        " float4 a0=(float4)(f, -f-0.13f, f+0.27f, -f-0.41f);\n");
    for (int k = 1; k < 6; k++) {
        n += snprintf(s + n, cap - n, " float4 a%d=a0+(float4)(%.4ff, %.4ff, %.4ff, %.4ff);\n",
                      k, k * 0.0173f, -k * 0.0231f, k * 0.0317f, -k * 0.0193f);
    }
    n += snprintf(s + n, cap - n,
        " const float4 m0=(float4)(0.61803399f, -0.57735027f, 0.66666669f, -0.53125393f);\n"
        " const float4 m1=(float4)(-0.59175171f, 0.63245553f, -0.54772256f, 0.65465367f);\n"
        " uint sd=i*2654435761u+0x1234567u, ia=sd^0x9E3779B9u, ib=rotate(sd,11u)+0x7F4A7C15u, h=2166136261u;\n"
        " uint vidx=(i+((i>>8)*131u))&vmask;\n"
        " for(uint k=0;k<iters;k++){\n"
        "  uint4 vv=(vmask!=0u)?vbuf[vidx]:(uint4)(ia,ib,sd,h);\n"
        "  vidx=(vidx+65521u)&vmask;\n"
        "  ia=(ia^vv.x)*1664525u+1013904223u; ib=rotate(ib^vv.y,7u)*2246822519u+vv.z;\n");
    for (int r = 0; r < 24; r++) {
        if ((r % 4) == 0) {
            n += snprintf(s + n, cap - n,
                "  sd=sd*1664525u+1013904223u; ia=rotate(ia,5u)^sd; ib+=ia*668265263u;\n"
                "  float4 c=(float4)(as_float((sd>>9)|0x3F800000u),-as_float((rotate(sd,7u)>>9)|0x3F800000u),"
                "as_float((rotate(ia,13u)>>9)|0x3F800000u),-as_float((rotate(ib,19u)>>9)|0x3F800000u));\n");
        }
        const char *mm = (r & 1) ? "m1" : "m0";
        for (int k = 0; k < 6; k++) {
            n += snprintf(s + n, cap - n, "  a%d=fma(a%d,%s,c);", k, k, mm);
        }
        n += snprintf(s + n, cap - n, "\n");
    }
    n += snprintf(s + n, cap - n,
        "  { uint4 t=as_uint4(a0)^as_uint4(a1)^as_uint4(a2)^as_uint4(a3)^as_uint4(a4)^as_uint4(a5)^vv;\n"
        "    h=(h^t.x^rotate(t.y,7u)^rotate(t.z,13u)^rotate(t.w,19u)^ia^ib)*16777619u+k; }\n"
        " }\n"
        " float4 r=a0+a1+a2+a3+a4+a5; out[i]=h^ia^ib^as_uint(r.x+r.y+r.z+r.w);\n"
        "}\n");
    return s;
}

static const char *SRC_MEM =
"#ifdef cl_khr_global_int32_base_atomics\n"
"#pragma OPENCL EXTENSION cl_khr_global_int32_base_atomics : enable\n"
"#endif\n"
"__kernel void k_mw(__global uint *b, ulong n, uint pat, uint mode){\n"
" for(ulong i=get_global_id(0); i<n; i+=get_global_size(0)){ uint x=((uint)i)*2654435761u^pat; b[i]=(mode==0u)?x:((mode==1u)?~x:pat); }\n"
"}\n"
"__kernel void k_mc(__global const uint *b, ulong n, uint pat, uint mode, __global uint *err){\n"
" for(ulong i=get_global_id(0); i<n; i+=get_global_size(0)){ uint x=((uint)i)*2654435761u^pat; uint e=(mode==0u)?x:((mode==1u)?~x:pat); uint v=b[i];\n"
"  if(v!=e){ uint c=atomic_inc(&err[0]); if(c<4u){ err[1u+3u*c]=(uint)i; err[2u+3u*c]=e; err[3u+3u*c]=v; } } }\n"
"}\n";

/* Référence CPU du noyau entier (calcul exact) */
static uint32_t rotl32(uint32_t x, uint32_t n) { return (x << n) | (x >> (32 - n)); }
static uint32_t ref_int(uint32_t i, uint32_t seed, uint32_t iters) {
    uint32_t a = i * 2654435761u ^ seed, b = (i + 1u) * 40503u + seed, c = a ^ 0x9E3779B9u, d = b + 0x7F4A7C15u;
    for (uint32_t k = 0; k < iters; k++) {
        a = a * 1664525u + 1013904223u; b ^= (a << 13) | (a >> 19); c += b * 2246822519u; d = (d ^ c) * 3266489917u + (a >> 7);
        a = rotl32(a, 5) ^ d; b += c ^ (d >> 3); c = rotl32(c, 11) + a; d ^= b * 668265263u;
    }
    return a ^ b ^ c ^ d;
}

/* ───────────── aides OpenCL ───────────── */
static char *get_dev_str_dyn(cl_device_id dev, cl_uint param) {
    size_t sz = 0;
    if (p_clGetDeviceInfo(dev, param, 0, NULL, &sz) != CL_SUCCESS || sz == 0) {
        char *empty = calloc(1, 1);
        return empty;
    }
    char *buf = calloc(sz + 1, 1);
    if (!buf) return NULL;
    if (p_clGetDeviceInfo(dev, param, sz, buf, NULL) != CL_SUCCESS) buf[0] = 0;
    buf[sz] = 0;
    return buf;
}

static int platform_rank(const char *plat) {
    if (!plat || !plat[0]) return 10;
    if (strcasestr(plat, "nvidia")) return 35;
    if (strcasestr(plat, "amd accelerated") || strcasestr(plat, "rocm")) return 35;
    if (strcasestr(plat, "intel") && (strcasestr(plat, "graphics") || strcasestr(plat, "opencl"))) return 35;
    if (strcasestr(plat, "rusticl")) return 22;
    if (strcasestr(plat, "clover") || strcasestr(plat, "mesa")) return 16;
    if (strcasestr(plat, "portable computing") || strcasestr(plat, "pocl")) return 12;
    return 18;
}

static cl_program build_prog(Dev *d, const char *src, int quiet) {
    cl_int e; const char *p[1] = { src };
    cl_program pr = p_clCreateProgramWithSource(d->ctx, 1, p, NULL, &e);
    if (e != CL_SUCCESS) { dev_fail(d, "clCreateProgramWithSource", e); return NULL; }
    e = p_clBuildProgram(pr, 1, &d->dev, "", NULL, NULL);
    if (e != CL_SUCCESS) {
        char log[2048] = ""; p_clGetProgramBuildInfo(pr, d->dev, CL_PROGRAM_BUILD_LOG, sizeof log - 1, log, NULL);
        if (!quiet) { char m[2400]; snprintf(m, sizeof m, "compilation OpenCL : %.1900s", log); for (char *q = m; *q; q++) if (*q == '"' || *q == '\n') *q = ' '; dev_fail(d, m, e); }
        p_clReleaseProgram(pr); return NULL;
    }
    return pr;
}
static cl_mem mkbuf(Dev *d, size_t bytes, cl_int *e) { return p_clCreateBuffer(d->ctx, CL_MEM_READ_WRITE, bytes, NULL, e); }
static const cl_uint ZEROS[64] = {0};

static size_t choose_lsize(Dev *d, cl_kernel k) {
    size_t kwg = d->max_wg ? d->max_wg : 256;
    size_t pref = 32;
    if (p_clGetKernelWorkGroupInfo && k) {
        size_t v = 0;
        if (p_clGetKernelWorkGroupInfo(k, d->dev, CL_KERNEL_WORK_GROUP_SIZE, sizeof v, &v, NULL) == CL_SUCCESS && v > 0 && v < kwg)
            kwg = v;
        if (p_clGetKernelWorkGroupInfo(k, d->dev, CL_KERNEL_PREFERRED_WORK_GROUP_SIZE_MULTIPLE, sizeof v, &v, NULL) == CL_SUCCESS && v > 0)
            pref = v;
    }
    if (d->max_wg > 0 && kwg > d->max_wg) kwg = d->max_wg;
    size_t target = kwg < 256 ? kwg : 256;
    if (pref > 0 && pref <= target) {
        target = (target / pref) * pref;
    } else {
        size_t p2 = 1;
        while ((p2 << 1) <= target) p2 <<= 1;
        target = p2;
    }
    if (target < 1) target = 1;
    return target;
}

static cl_int enqueue_1d(cl_command_queue q, cl_kernel k, size_t g, size_t lsize) {
    if (lsize > 1 && (g % lsize) == 0) {
        cl_int e = p_clEnqueueNDRangeKernel(q, k, 1, NULL, &g, &lsize, 0, NULL, NULL);
        if (e != CL_INVALID_WORK_GROUP_SIZE) return e;
    }
    return p_clEnqueueNDRangeKernel(q, k, 1, NULL, &g, NULL, 0, NULL, NULL);
}

/* Attend la fin d'un lot et vérifie qu'il s'est bien exécuté (reset du GPU, CL_OUT_OF_RESOURCES…) : 1 si OK, 0 sinon */
static int wait_ok(cl_event ev, cl_int *code) {
    cl_int w = p_clWaitForEvents(1, &ev), st = 0;
    if (w == CL_SUCCESS) p_clGetEventInfo(ev, CL_EVENT_COMMAND_EXECUTION_STATUS, sizeof st, &st, NULL);
    p_clReleaseEvent(ev);
    *code = (w != CL_SUCCESS) ? w : st;
    return w == CL_SUCCESS && st >= 0;
}

/* ───────────── worker calcul ───────────── */
typedef struct {
    cl_kernel k; int id; cl_uint iters; cl_mem gold;
    double flops_it; double int_it; double mem_it;
    size_t lsize; int is_power; const char *name;
} KD;

static void set_args(KD *kd, cl_mem out, cl_mem vbuf, cl_uint vmask, cl_uint iters) {
    cl_uint seed = 0x1234ABCDu; cl_float s = 0.3718f;
    p_clSetKernelArg(kd->k, 0, sizeof(cl_mem), &out);
    if (kd->is_power) {
        p_clSetKernelArg(kd->k, 1, sizeof(cl_mem), &vbuf);
        p_clSetKernelArg(kd->k, 2, sizeof vmask, &vmask);
        p_clSetKernelArg(kd->k, 3, sizeof s, &s);
        p_clSetKernelArg(kd->k, 4, sizeof iters, &iters);
    } else {
        if (kd->id == 0) p_clSetKernelArg(kd->k, 1, sizeof seed, &seed); else p_clSetKernelArg(kd->k, 1, sizeof s, &s);
        p_clSetKernelArg(kd->k, 2, sizeof iters, &iters);
    }
}
static double run_timed(Dev *d, cl_command_queue q, KD *kd, cl_mem out, cl_mem vbuf, cl_uint vmask, cl_uint iters, cl_int *e) {
    size_t g = d->global; set_args(kd, out, vbuf, vmask, iters);
    double t0 = now_s();
    *e = enqueue_1d(q, kd->k, g, kd->lsize);
    if (*e == CL_SUCCESS) *e = p_clFinish(q);
    return now_s() - t0;
}

typedef struct { cl_event ev; cl_uint err[48]; int active; } CSlot;

static cl_mem alloc_power_vbuf(Dev *d, cl_command_queue q, cl_kernel kvinit, size_t *out_bytes, cl_uint *out_mask) {
    *out_bytes = 0; *out_mask = 0;
    cl_int e = CL_SUCCESS;
    /* Tampon de streaming VRAM/L2 en mode power : puissance de 2 en vecteurs uint4 (16 o), plafonné à 128 Mo et 15 % de la VRAM */
    cl_ulong cap = (cl_ulong)128 << 20;
    if (d->igpu) cap = (cl_ulong)16 << 20;
    if (d->gmem > 0) {
        cl_ulong p15 = d->gmem / 7;
        if (p15 < cap) cap = p15;
    }
    if (d->maxalloc > 0 && d->maxalloc / 2 < cap) cap = d->maxalloc / 2;
    size_t sz = (size_t)1 << 27; /* 128 Mo */
    while (sz > (size_t)cap && sz > (4u << 20)) sz >>= 1;
    cl_mem vb = NULL;
    while (sz >= (4u << 20)) {
        vb = mkbuf(d, sz, &e);
        if (e == CL_SUCCESS && vb) {
            cl_uint nvec = (cl_uint)(sz / 16u);
            size_t ginit = ((size_t)nvec + 255u) / 256u * 256u;
            p_clSetKernelArg(kvinit, 0, sizeof vb, &vb);
            p_clSetKernelArg(kvinit, 1, sizeof nvec, &nvec);
            e = enqueue_1d(q, kvinit, ginit, 256);
            if (e == CL_SUCCESS) e = p_clFinish(q);
            if (e == CL_SUCCESS) {
                *out_bytes = sz;
                *out_mask = nvec - 1u;
                return vb;
            }
            p_clReleaseMemObject(vb); vb = NULL;
        }
        sz >>= 1;
    }
    /* Repli minimal : petit tampon fictif de 64 o avec vmask=0 (pur compute) si VRAM trop petite */
    vb = mkbuf(d, 64, &e);
    if (e == CL_SUCCESS && vb) {
        p_clEnqueueWriteBuffer(q, vb, 1, 0, 64, ZEROS, 0, NULL, NULL);
        return vb;
    }
    return NULL;
}

static void *compute_worker(void *arg) {
    Dev *d = arg; cl_int e = CL_SUCCESS;
    cl_program pr = NULL, prh = NULL;
    cl_command_queue q = NULL;
    cl_kernel kcmp = NULL, kvinit = NULL;
    cl_mem out = NULL, vbuf = NULL;
    cl_mem errb[INFLIGHT] = { NULL, NULL, NULL };
    KD kd[3]; memset(kd, 0, sizeof kd); int nk = 0;
    size_t vbuf_bytes = 0; cl_uint vmask = 0;

    char *fsrc = d->power_only ? gen_power_src() : gen_fma_src(0);
    size_t l = strlen(SRC_COMMON) + strlen(fsrc) + 1; char *all = malloc(l);
    snprintf(all, l, "%s%s", SRC_COMMON, fsrc); free(fsrc);
    pr = build_prog(d, all, d->power_only ? 1 : 0); free(all);
    int power_fallback = 0;
    if (!pr && d->power_only) {
        /* Repli universel si un vieux pilote OpenCL 1.2 rejette k_power */
        power_fallback = 1;
        char *f2 = gen_fma_src(0);
        size_t l2 = strlen(SRC_COMMON) + strlen(f2) + 1; char *all2 = malloc(l2);
        snprintf(all2, l2, "%s%s", SRC_COMMON, f2); free(f2);
        pr = build_prog(d, all2, 0); free(all2);
    }
    if (!pr) goto cleanup;

    if (!d->power_only && d->fp16) { char *hs = gen_fma_src(1); prh = build_prog(d, hs, 1); free(hs); if (!prh) d->fp16 = 0; }
    q = p_clCreateCommandQueue(d->ctx, d->dev, 0, &e);
    if (e != CL_SUCCESS) { dev_fail(d, "clCreateCommandQueue (calcul)", e); goto cleanup; }

    kcmp = p_clCreateKernel(pr, "k_cmp", &e);
    if (e != CL_SUCCESS) { dev_fail(d, "clCreateKernel (k_cmp)", e); goto cleanup; }
    kvinit = p_clCreateKernel(pr, "k_vinit", &e);

    if (d->power_only && !power_fallback) {
        cl_kernel kp = p_clCreateKernel(pr, "k_power", &e);
        if (e != CL_SUCCESS) { dev_fail(d, "clCreateKernel (k_power)", e); goto cleanup; }
        if (kvinit) vbuf = alloc_power_vbuf(d, q, kvinit, &vbuf_bytes, &vmask);
        if (!vbuf) { dev_fail(d, "clCreateBuffer (tampon VRAM power)", e); goto cleanup; }
        d->mem_tested = vbuf_bytes;
        kd[nk++] = (KD){ kp, 1, 32, NULL, 1152.0, 26.0, vmask ? 16.0 : 0.0, choose_lsize(d, kp), 1, "k_power" };
    } else if (d->power_only) {
        cl_kernel kf = p_clCreateKernel(pr, "k_fma", &e);
        if (e != CL_SUCCESS) { dev_fail(d, "clCreateKernel (k_fma)", e); goto cleanup; }
        kd[nk++] = (KD){ kf, 1, 32, NULL, 256.0, 0.0, 0.0, choose_lsize(d, kf), 0, "k_fma" };
    } else {
        cl_kernel ki = p_clCreateKernel(pr, "k_int", &e);
        cl_kernel kf = p_clCreateKernel(pr, "k_fma", &e);
        if (e != CL_SUCCESS || !ki || !kf) { dev_fail(d, "clCreateKernel (calcul)", e); goto cleanup; }
        kd[nk++] = (KD){ ki, 0, 32, NULL, 24.0, 0.0, 0.0, choose_lsize(d, ki), 0, "k_int" };
        kd[nk++] = (KD){ kf, 1, 32, NULL, 256.0, 0.0, 0.0, choose_lsize(d, kf), 0, "k_fma" };
        if (prh) {
            cl_kernel kh = p_clCreateKernel(prh, "k_half", &e);
            if (e == CL_SUCCESS && kh) kd[nk++] = (KD){ kh, 2, 32, NULL, 256.0, 0.0, 0.0, choose_lsize(d, kh), 0, "k_half" };
        }
    }

    size_t lcmp = choose_lsize(d, kcmp);
    size_t lcm_wg = lcmp;
    for (int j = 0; j < nk; j++) if (kd[j].lsize > lcm_wg) lcm_wg = kd[j].lsize;
    if (lcm_wg < 1) lcm_wg = 1;
    d->lsize = kd[0].lsize;
    d->global = ((d->global + lcm_wg - 1) / lcm_wg) * lcm_wg;
    if (d->maxalloc > 0 && d->global > (size_t)(d->maxalloc / 4u)) {
        size_t capg = (size_t)(d->maxalloc / 4u);
        capg = (capg / lcm_wg) * lcm_wg;
        if (capg >= lcm_wg) d->global = capg;
    }
    size_t g = d->global, bytes = g * 4;

    out = mkbuf(d, bytes, &e); if (e != CL_SUCCESS) { dev_fail(d, "clCreateBuffer (sortie)", e); goto cleanup; }
    for (int i = 0; i < INFLIGHT; i++) {
        errb[i] = mkbuf(d, sizeof(cl_uint) * 48, &e);
        if (e != CL_SUCCESS) { dev_fail(d, "clCreateBuffer (erreurs)", e); goto cleanup; }
    }
    for (int j = 0; j < nk; j++) {
        kd[j].gold = mkbuf(d, bytes, &e);
        if (e != CL_SUCCESS) { dev_fail(d, "clCreateBuffer (référence)", e); goto cleanup; }
    }

    /* calibration : ~120 ms en mode power (courbe plate sans risque watchdog), ~80 ms en mode mixte */
    for (int j = 0; j < nk; j++) {
        if (g_stop) goto done;
        cl_uint it = 32; double t = 0;
        run_timed(d, q, &kd[j], out, vbuf, vmask, 1, &e);       /* échauffement JIT */
        if (e != CL_SUCCESS) { dev_fail(d, "échauffement du noyau", e); goto cleanup; }
        for (;;) {
            t = run_timed(d, q, &kd[j], out, vbuf, vmask, it, &e);
            if (e != CL_SUCCESS) { dev_fail(d, "lancement du noyau (calibration)", e); goto cleanup; }
            if (t >= 0.02 || it >= (1u << 22)) break;
            it *= 2;
        }
        double tgt = d->power_only ? 0.12 : 0.08;
        double ni = (double)it * tgt / (t > 1e-6 ? t : 1e-6);
        kd[j].iters = ni < 1 ? 1 : (ni > 2e9 ? 2000000000u : (cl_uint)ni);
        for (int r = 0; r < 4; r++) {
            t = run_timed(d, q, &kd[j], out, vbuf, vmask, kd[j].iters, &e);
            if (e != CL_SUCCESS) { dev_fail(d, "calibration (affinage)", e); goto cleanup; }
            if (t > 0.6 * tgt && t < 1.35 * tgt) break;
            if (t > 0.45 && kd[j].iters == 1) break;
            ni = (double)kd[j].iters * tgt / (t > 1e-6 ? t : 1e-6);
            kd[j].iters = ni < 1 ? 1 : (ni > 2e9 ? 2000000000u : (cl_uint)ni);
        }
        /* référence : 1er calcul dans gold ; 2e calcul dans out comparé côté hôte */
        run_timed(d, q, &kd[j], kd[j].gold, vbuf, vmask, kd[j].iters, &e);
        if (e != CL_SUCCESS) { dev_fail(d, "calcul référence (calibration)", e); goto cleanup; }
        double t2 = run_timed(d, q, &kd[j], out, vbuf, vmask, kd[j].iters, &e);
        if (e != CL_SUCCESS) { dev_fail(d, "vérification référence (calibration)", e); goto cleanup; }
        uint32_t *a = malloc(bytes), *b = malloc(bytes);
        if (a && b) {
            p_clEnqueueReadBuffer(q, kd[j].gold, 1, 0, bytes, a, 0, NULL, NULL);
            p_clEnqueueReadBuffer(q, out, 1, 0, bytes, b, 0, NULL, NULL);
            uint64_t diff = 0; for (size_t i = 0; i < g; i++) if (a[i] != b[i]) diff++;
            if (diff) { ADD(&d->c_err, diff); char m[200]; snprintf(m, sizeof m, "%s : deux calculs identiques donnent des résultats différents (%llu sur %zu) dès la calibration", kd[j].name, (unsigned long long)diff, g); report_error(d, "compute", m, diff); }
            if (kd[j].id == 0) {
                size_t m = g < 4096 ? g : 4096; uint64_t bad = 0;
                for (size_t i = 0; i < m; i++) if (ref_int((uint32_t)i, 0x1234ABCDu, kd[j].iters) != a[i]) bad++;
                if (bad) { ADD(&d->c_err, bad); char mm[200]; snprintf(mm, sizeof mm, "k_int : %llu résultats différents du calcul CPU sur %zu", (unsigned long long)bad, m); report_error(d, "compute", mm, bad); }
            }
        }
        free(a); free(b);
        pthread_mutex_lock(&g_print);
        printf("CALIB dev=%d kernel=%s iters=%u wg=%zu launch_ms=%.1f vram_stream_mb=%llu\n",
               d->idx, kd[j].name, kd[j].iters, kd[j].lsize, t2 * 1000.0, (unsigned long long)(vbuf_bytes >> 20));
        fflush(stdout);
        pthread_mutex_unlock(&g_print);
    }

    __atomic_store_n(&d->c_ready, 1, __ATOMIC_RELEASE);
    if (getenv("OCLBURN_INJECT")) {
        cl_uint bad = 0xDEADBEEFu; p_clEnqueueWriteBuffer(q, kd[0].gold, 1, 5 * sizeof(cl_uint), sizeof bad, &bad, 0, NULL, NULL);
    }

    /* File circulaire à INFLIGHT=3 lots en vol : aucun trou entre les exécutions GPU */
    CSlot slot[INFLIGHT]; memset(slot, 0, sizeof slot);
    #define ISSUE(S, N) do { \
        p_clEnqueueWriteBuffer(q, errb[N], 0, 0, sizeof(cl_uint) * 48, ZEROS, 0, NULL, NULL); \
        for (int j = 0; j < nk; j++) { size_t gg = g; set_args(&kd[j], out, vbuf, vmask, kd[j].iters); \
            e = enqueue_1d(q, kd[j].k, gg, kd[j].lsize); \
            if (e != CL_SUCCESS) { dev_fail(d, "lancement du noyau de calcul", e); goto done; } \
            p_clSetKernelArg(kcmp, 0, sizeof(cl_mem), &out); p_clSetKernelArg(kcmp, 1, sizeof(cl_mem), &kd[j].gold); \
            p_clSetKernelArg(kcmp, 2, sizeof(cl_mem), &errb[N]); cl_uint base = 16u * (cl_uint)j; p_clSetKernelArg(kcmp, 3, sizeof base, &base); \
            e = enqueue_1d(q, kcmp, gg, lcmp); \
            if (e != CL_SUCCESS) { dev_fail(d, "lancement de la comparaison", e); goto done; } } \
        e = p_clEnqueueReadBuffer(q, errb[N], 0, 0, sizeof(cl_uint) * 48, (S)->err, 0, NULL, &(S)->ev); \
        p_clFlush(q); if (e != CL_SUCCESS) { dev_fail(d, "file de commandes (calcul)", e); goto done; } \
        (S)->active = 1; } while (0)
    #define PROCESS(S) do { \
        if ((S)->active) { (S)->active = 0; cl_int wc; int okw = wait_ok((S)->ev, &wc); (S)->ev = NULL; \
            if (!okw) { dev_fail(d, "lot de calcul échoué (reset du GPU ?)", wc); goto done; } \
            for (int j = 0; j < nk; j++) { \
                double fl = (double)g * kd[j].iters * kd[j].flops_it; \
                if (kd[j].id == 0) ADD(&d->int_ops, fl); else if (kd[j].id == 1) ADD(&d->fp32_flops, fl); else ADD(&d->fp16_flops, fl); \
                if (kd[j].int_it > 0.0) ADD(&d->int_ops, (double)g * kd[j].iters * kd[j].int_it); \
                if (kd[j].mem_it > 0.0) ADD(&d->mem_bytes, (double)g * kd[j].iters * kd[j].mem_it); \
                cl_uint n = (S)->err[16 * j]; \
                if (n) { ADD(&d->c_err, n); char m[240]; \
                    snprintf(m, sizeof m, "%s : %u résultat(s) différent(s) de la référence ; 1er : élément %u attendu 0x%08x obtenu 0x%08x", kd[j].name, n, (S)->err[16*j+1], (S)->err[16*j+2], (S)->err[16*j+3]); \
                    report_error(d, "compute", m, n); } } \
            ADD(&d->launches, nk); } } while (0)

    int head = 0, tail = 0, inflight = 0;
    while (!g_stop && inflight < INFLIGHT) {
        ISSUE(&slot[tail], tail);
        tail = (tail + 1) % INFLIGHT;
        inflight++;
    }
    while (!g_stop) {
        PROCESS(&slot[head]);
        head = (head + 1) % INFLIGHT;
        inflight--;
        if (g_stop) break;
        ISSUE(&slot[tail], tail);
        tail = (tail + 1) % INFLIGHT;
        inflight++;
    }
    while (inflight > 0) {
        PROCESS(&slot[head]);
        head = (head + 1) % INFLIGHT;
        inflight--;
    }

done:
    for (int i = 0; i < INFLIGHT; i++) {
        if (slot[i].active && slot[i].ev) {
            p_clWaitForEvents(1, &slot[i].ev);
            p_clReleaseEvent(slot[i].ev);
            slot[i].ev = NULL;
            slot[i].active = 0;
        }
    }
    if (q) p_clFinish(q);

cleanup:
    for (int i = 0; i < INFLIGHT; i++) if (errb[i]) p_clReleaseMemObject(errb[i]);
    for (int j = 0; j < nk; j++) {
        if (kd[j].gold) p_clReleaseMemObject(kd[j].gold);
        if (kd[j].k) p_clReleaseKernel(kd[j].k);
    }
    if (out) p_clReleaseMemObject(out);
    if (vbuf) p_clReleaseMemObject(vbuf);
    if (kcmp) p_clReleaseKernel(kcmp);
    if (kvinit) p_clReleaseKernel(kvinit);
    if (q) p_clReleaseCommandQueue(q);
    if (prh) p_clReleaseProgram(prh);
    if (pr) p_clReleaseProgram(pr);
    return NULL;
}

/* ───────────── worker mémoire ───────────── */
typedef struct { cl_event ev; cl_uint err[16]; } MSlot;

static void *memory_worker(void *arg) {
    Dev *d = arg; cl_int e = CL_SUCCESS;
    while (d->run_c && !__atomic_load_n(&d->c_ready, __ATOMIC_ACQUIRE) && !__atomic_load_n(&d->failed, __ATOMIC_ACQUIRE) && !g_stop) usleep(50000);
    if (g_stop || __atomic_load_n(&d->failed, __ATOMIC_ACQUIRE)) return NULL;
    cl_program pr = build_prog(d, SRC_MEM, 0); if (!pr) return NULL;
    cl_command_queue q = p_clCreateCommandQueue(d->ctx, d->dev, 0, &e);
    if (e != CL_SUCCESS) { dev_fail(d, "clCreateCommandQueue (mémoire)", e); p_clReleaseProgram(pr); return NULL; }
    cl_kernel kw = p_clCreateKernel(pr, "k_mw", &e), kc = p_clCreateKernel(pr, "k_mc", &e);
    size_t lmw = choose_lsize(d, kw), lmc = choose_lsize(d, kc);
    size_t chunk = d->maxalloc < ((size_t)1 << 31) ? (size_t)d->maxalloc : ((size_t)1 << 31);
    cl_ulong reserve = (cl_ulong)768 << 20;
    cl_ulong target = d->gmem / 100 * (cl_ulong)d->vram_pct;
    if (d->gmem > reserve && target > d->gmem - reserve) target = d->gmem - reserve;
    if (chunk > target) chunk = (size_t)target;
    chunk &= ~(size_t)0xFFFF;
    if (chunk < (1u << 20) && target >= (1u << 20)) chunk = (1u << 20);
    cl_mem bufs[512]; size_t sizes[512]; int nb = 0; cl_ulong total = 0;
    size_t gw = d->global;
    while (total + chunk <= target && nb < 512 && !g_stop && chunk > 0) {
        cl_mem b = mkbuf(d, chunk, &e); if (e != CL_SUCCESS) break;
        cl_ulong n = chunk / 4; cl_uint pat = 0, mode = 2;
        p_clSetKernelArg(kw, 0, sizeof b, &b); p_clSetKernelArg(kw, 1, sizeof n, &n); p_clSetKernelArg(kw, 2, sizeof pat, &pat); p_clSetKernelArg(kw, 3, sizeof mode, &mode);
        e = enqueue_1d(q, kw, gw, lmw); if (e == CL_SUCCESS) e = p_clFinish(q);
        if (e != CL_SUCCESS) { p_clReleaseMemObject(b); break; }
        bufs[nb] = b; sizes[nb] = chunk; nb++; total += chunk;
    }
    if (nb == 0) {
        dev_fail(d, "aucune allocation mémoire possible pour le test VRAM", e);
        p_clReleaseKernel(kw); p_clReleaseKernel(kc); p_clReleaseCommandQueue(q); p_clReleaseProgram(pr);
        return NULL;
    }
    d->mem_tested = total;
    pthread_mutex_lock(&g_print);
    printf("MEMORY dev=%d buffers=%d tested_mb=%llu of_mb=%llu\n", d->idx, nb, (unsigned long long)(total >> 20), (unsigned long long)(d->gmem >> 20)); fflush(stdout);
    pthread_mutex_unlock(&g_print);
    cl_mem errb[2] = { mkbuf(d, sizeof(cl_uint) * 16, &e), mkbuf(d, sizeof(cl_uint) * 16, &e) };
    MSlot slot[2]; memset(slot, 0, sizeof slot);
    uint64_t pass_no = 0; int inject = getenv("OCLBURN_INJECT") != NULL;
    #define MISSUE(S, N) do { \
        p_clEnqueueWriteBuffer(q, errb[N], 0, 0, sizeof(cl_uint) * 16, ZEROS, 0, NULL, NULL); \
        cl_uint mode = (cl_uint)(pass_no % 3); cl_uint base = (cl_uint)(pass_no * 0x9E3779B1u) ^ (mode == 2 ? ((pass_no & 1) ? 0xAAAAAAAAu : 0x55555555u) : 0u); pass_no++; \
        for (int b = 0; b < nb; b++) { cl_ulong n = sizes[b] / 4; cl_uint pat = base + (cl_uint)b * 0x7F4A7C15u; cl_uint cpat = (inject && pass_no == 4 && b == 0) ? pat ^ 1u : pat; \
            p_clSetKernelArg(kw, 0, sizeof(cl_mem), &bufs[b]); p_clSetKernelArg(kw, 1, sizeof n, &n); p_clSetKernelArg(kw, 2, sizeof pat, &pat); p_clSetKernelArg(kw, 3, sizeof mode, &mode); \
            e = enqueue_1d(q, kw, gw, lmw); \
            if (e != CL_SUCCESS) { dev_fail(d, "lancement de l'écriture mémoire", e); goto mdone; } \
            p_clSetKernelArg(kc, 0, sizeof(cl_mem), &bufs[b]); p_clSetKernelArg(kc, 1, sizeof n, &n); p_clSetKernelArg(kc, 2, sizeof cpat, &cpat); p_clSetKernelArg(kc, 3, sizeof mode, &mode); \
            p_clSetKernelArg(kc, 4, sizeof(cl_mem), &errb[N]); \
            e = enqueue_1d(q, kc, gw, lmc); \
            if (e != CL_SUCCESS) { dev_fail(d, "lancement de la lecture mémoire", e); goto mdone; } } \
        e = p_clEnqueueReadBuffer(q, errb[N], 0, 0, sizeof(cl_uint) * 16, (S)->err, 0, NULL, &(S)->ev); \
        p_clFlush(q); if (e != CL_SUCCESS) { dev_fail(d, "file de commandes (mémoire)", e); goto mdone; } } while (0)
    #define MPROCESS(S) do { cl_int wc; int okw = wait_ok((S)->ev, &wc); (S)->ev = NULL; \
        if (!okw) { dev_fail(d, "passe mémoire échouée (reset du GPU ?)", wc); goto mdone; } \
        ADD(&d->mem_bytes, 2 * total); ADD(&d->passes, 1); \
        cl_uint n = (S)->err[0]; \
        if (n) { ADD(&d->m_err, n); char m[240]; \
            snprintf(m, sizeof m, "mémoire : %u mot(s) relu(s) différent(s) de ce qui avait été écrit ; 1er : mot %u attendu 0x%08x obtenu 0x%08x", n, (S)->err[1], (S)->err[2], (S)->err[3]); \
            report_error(d, "memory", m, n); } } while (0)
    MISSUE(&slot[0], 0);
    int cur = 0;
    while (!g_stop) { MISSUE(&slot[cur ^ 1], cur ^ 1); MPROCESS(&slot[cur]); cur ^= 1; }
    MPROCESS(&slot[cur]);
mdone:
    p_clFinish(q);
    for (int i = 0; i < 2; i++) if (errb[i]) p_clReleaseMemObject(errb[i]);
    for (int b = 0; b < nb; b++) p_clReleaseMemObject(bufs[b]);
    p_clReleaseKernel(kw); p_clReleaseKernel(kc); p_clReleaseCommandQueue(q); p_clReleaseProgram(pr);
    return NULL;
}

/* ───────────── énumération & déduplication par bus PCIe ───────────── */
static int enumerate(Dev **out, int want_cpu, int dedup) {
    cl_uint np = 0; if (p_clGetPlatformIDs(0, NULL, &np) != CL_SUCCESS || np == 0) return 0;
    cl_platform_id *pl = calloc(np, sizeof *pl); p_clGetPlatformIDs(np, pl, NULL);
    Dev *list = calloc(256, sizeof(Dev)); int n = 0;
    for (cl_uint i = 0; i < np; i++) {
        cl_uint nd = 0; cl_bitfield tp = want_cpu ? CL_DEVICE_TYPE_ALL : (CL_DEVICE_TYPE_GPU | CL_DEVICE_TYPE_ACCELERATOR);
        if (p_clGetDeviceIDs(pl[i], tp, 0, NULL, &nd) != CL_SUCCESS || nd == 0) continue;
        cl_device_id *ds = calloc(nd, sizeof *ds); p_clGetDeviceIDs(pl[i], tp, nd, ds, NULL);
        for (cl_uint j = 0; j < nd && n < 256; j++) {
            Dev tmp; memset(&tmp, 0, sizeof tmp);
            tmp.plat = pl[i]; tmp.dev = ds[j];
            p_clGetPlatformInfo(pl[i], CL_PLATFORM_NAME, sizeof tmp.plat_name - 1, tmp.plat_name, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_NAME, sizeof tmp.name - 1, tmp.name, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_VENDOR, sizeof tmp.vendor - 1, tmp.vendor, NULL);
            tmp.exts = get_dev_str_dyn(ds[j], CL_DEVICE_EXTENSIONS);
            cl_bitfield t = 0; p_clGetDeviceInfo(ds[j], CL_DEVICE_TYPE, sizeof t, &t, NULL);
            strcpy(tmp.type, (t & CL_DEVICE_TYPE_GPU) ? "GPU" : (t & CL_DEVICE_TYPE_CPU) ? "CPU" : "ACC");
            p_clGetDeviceInfo(ds[j], CL_DEVICE_MAX_COMPUTE_UNITS, sizeof tmp.cu, &tmp.cu, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_MAX_WORK_GROUP_SIZE, sizeof tmp.max_wg, &tmp.max_wg, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_MAX_CLOCK_FREQUENCY, sizeof tmp.mhz, &tmp.mhz, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_GLOBAL_MEM_SIZE, sizeof tmp.gmem, &tmp.gmem, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_MAX_MEM_ALLOC_SIZE, sizeof tmp.maxalloc, &tmp.maxalloc, NULL);
            p_clGetDeviceInfo(ds[j], CL_DEVICE_LOCAL_MEM_SIZE, sizeof tmp.lmem, &tmp.lmem, NULL);
            cl_uint hu = 0; p_clGetDeviceInfo(ds[j], CL_DEVICE_HOST_UNIFIED_MEMORY, sizeof hu, &hu, NULL);
            tmp.igpu = hu ? 1 : 0;
            tmp.fp16 = (tmp.exts && strstr(tmp.exts, "cl_khr_fp16")) ? 1 : 0;
            tmp.plat_rank = platform_rank(tmp.plat_name);

            /* Adresse PCIe : tentative KHR (même si la chaîne d'extensions est partielle), puis NV et AMD */
            tmp.pci[0] = 0;
            {
                cl_uint v[4] = {0, 0, 0, 0};
                if (p_clGetDeviceInfo(ds[j], CL_DEVICE_PCI_BUS_INFO_KHR, sizeof v, v, NULL) == CL_SUCCESS && (v[0] | v[1] | v[2] | v[3]) != 0)
                    snprintf(tmp.pci, sizeof tmp.pci, "%04x:%02x:%02x.%x", v[0] & 0xffffu, v[1] & 0xffu, v[2] & 0x1fu, v[3] & 7u);
            }
            if (!tmp.pci[0] && tmp.exts && strstr(tmp.exts, "cl_nv_device_attribute_query")) {
                cl_uint bus = 0, slot = 0;
                if (p_clGetDeviceInfo(ds[j], CL_DEVICE_PCI_BUS_ID_NV, sizeof bus, &bus, NULL) == CL_SUCCESS &&
                    p_clGetDeviceInfo(ds[j], CL_DEVICE_PCI_SLOT_ID_NV, sizeof slot, &slot, NULL) == CL_SUCCESS)
                    snprintf(tmp.pci, sizeof tmp.pci, "0000:%02x:%02x.%x", bus & 0xffu, (slot >> 3) & 0x1fu, slot & 7u);
            }
            if (!tmp.pci[0] && tmp.exts && strstr(tmp.exts, "cl_amd_device_attribute_query")) {
                unsigned char top[24]; memset(top, 0, sizeof top);
                if (p_clGetDeviceInfo(ds[j], CL_DEVICE_TOPOLOGY_AMD, sizeof top, top, NULL) == CL_SUCCESS && top[0] == 1)
                    snprintf(tmp.pci, sizeof tmp.pci, "0000:%02x:%02x.%x", top[21], top[22], top[23]);
            }

            /* Déduplication par bus PCIe : évite de charger deux fois le même GPU via deux ICD (ex. Intel NEO + Rusticl) */
            int dup_idx = -1;
            if (dedup && tmp.pci[0]) {
                for (int k = 0; k < n; k++) {
                    if (list[k].pci[0] && strcasecmp(list[k].pci, tmp.pci) == 0) {
                        dup_idx = k;
                        break;
                    }
                }
            }
            if (dup_idx >= 0) {
                if (tmp.plat_rank > list[dup_idx].plat_rank) {
                    printf("DEDUP pci=%s kept=\"%s\" dropped=\"%s\"\n", tmp.pci, tmp.plat_name, list[dup_idx].plat_name);
                    free(list[dup_idx].exts);
                    list[dup_idx] = tmp;
                } else {
                    printf("DEDUP pci=%s kept=\"%s\" dropped=\"%s\"\n", tmp.pci, list[dup_idx].plat_name, tmp.plat_name);
                    free(tmp.exts);
                }
            } else {
                list[n++] = tmp;
            }
        }
        free(ds);
    }
    for (int i = 0; i < n; i++) list[i].idx = i;
    free(pl); *out = list; return n;
}

static void usage(void) {
    fprintf(stderr, "usage : oclburn -l [--no-dedup] [--cpu] | [-d 0,1] [-t secondes] [-m %%VRAM] [-M power|all|compute|memory] [-i intervalle] [-w work-items/CU] [-F 1|2|4] [--no-dedup] [--cpu]\n");
}

int main(int argc, char **argv) {
    int list_only = 0, want_cpu = 0, dedup = 1, vram_pct = 90, wmul = 4096;
    double dur = 60, interval = 5; char devsel[256] = ""; char mode[16] = "power";
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-l")) list_only = 1;
        else if (!strcmp(argv[i], "--cpu")) want_cpu = 1;
        else if (!strcmp(argv[i], "--no-dedup")) dedup = 0;
        else if (!strcmp(argv[i], "-d") && i + 1 < argc) snprintf(devsel, sizeof devsel, "%s", argv[++i]);
        else if (!strcmp(argv[i], "-t") && i + 1 < argc) dur = atof(argv[++i]);
        else if (!strcmp(argv[i], "-m") && i + 1 < argc) vram_pct = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-M") && i + 1 < argc) snprintf(mode, sizeof mode, "%s", argv[++i]);
        else if (!strcmp(argv[i], "-i") && i + 1 < argc) interval = atof(argv[++i]);
        else if (!strcmp(argv[i], "-w") && i + 1 < argc) wmul = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-F") && i + 1 < argc) { g_fold = atoi(argv[++i]); if (g_fold != 2 && g_fold != 4) g_fold = 1; }
        else { usage(); return 1; }
    }
    if (vram_pct < 5) vram_pct = 5;
    if (vram_pct > 95) vram_pct = 95;
    if (wmul < 64) wmul = 64;
    if (cl_load() != 0) return 2;
    Dev *all = NULL; int nall = enumerate(&all, want_cpu || list_only == 2, dedup);
    if (list_only) {
        for (int i = 0; i < nall; i++) {
            Dev *d = &all[i];
            printf("DEVICE idx=%d platform=\"%s\" name=\"%s\" vendor=\"%s\" type=%s cu=%u mhz=%u max_wg=%zu mem_mb=%llu maxalloc_mb=%llu fp16=%d igpu=%d pci=%s\n",
                   d->idx, d->plat_name, d->name, d->vendor, d->type, d->cu, d->mhz, d->max_wg,
                   (unsigned long long)(d->gmem >> 20), (unsigned long long)(d->maxalloc >> 20), d->fp16, d->igpu, d->pci[0] ? d->pci : "-");
        }
        for (int i = 0; i < nall; i++) free(all[i].exts);
        free(all);
        if (!nall) { printf("NODEVICE\n"); return 2; }
        return 0;
    }
    if (!nall) { printf("NODEVICE aucun GPU OpenCL (pilote OpenCL absent ? clinfo -l)\n"); free(all); return 2; }
    /* sélection */
    int sel[256], nsel = 0;
    if (devsel[0] && strcmp(devsel, "all")) {
        for (char *tok = strtok(devsel, ","); tok; tok = strtok(NULL, ",")) {
            int k = atoi(tok), dup = 0;
            for (int z = 0; z < nsel; z++) if (sel[z] == k) dup = 1;
            if (k >= 0 && k < nall && !dup) sel[nsel++] = k;
        }
    } else for (int i = 0; i < nall; i++) sel[nsel++] = i;
    if (!nsel) {
        printf("NODEVICE sélection vide\n");
        for (int i = 0; i < nall; i++) free(all[i].exts);
        free(all);
        return 2;
    }
    int power_only = strcmp(mode, "power") == 0;
    int do_c = strcmp(mode, "memory") != 0, do_m = strcmp(mode, "compute") != 0 && !power_only;
    signal(SIGINT, on_sig); signal(SIGTERM, on_sig);
    g_start = now_s();
    Dev **act = calloc(nsel, sizeof *act);
    for (int s = 0; s < nsel; s++) {
        Dev *d = &all[sel[s]]; act[s] = d; cl_int e;
        cl_prop props[3] = { CL_CONTEXT_PLATFORM, (cl_prop)d->plat, 0 };
        d->ctx = p_clCreateContext(props, 1, &d->dev, NULL, NULL, &e);
        if (e != CL_SUCCESS) { dev_fail(d, "clCreateContext", e); continue; }
        d->vram_pct = d->igpu ? (vram_pct > 30 ? 30 : vram_pct) : vram_pct;
        size_t cu = d->cu ? (size_t)d->cu : 16;
        d->global = cu * (size_t)wmul;
        if (d->global < 1024) d->global = 1024;
        if (d->global > 4194304u) d->global = 4194304u;
        d->global = (d->global + 255) / 256 * 256;
        d->do_compute = do_c; d->do_memory = do_m; d->power_only = power_only;
        printf("START dev=%d name=\"%s\" platform=\"%s\" type=%s cu=%u max_wg=%zu mem_mb=%llu fp16=%d mode=%s duration=%.0f vram_pct=%d global=%zu pci=%s\n",
               d->idx, d->name, d->plat_name, d->type, d->cu, d->max_wg,
               (unsigned long long)(d->gmem >> 20), d->fp16, mode, dur, d->vram_pct, d->global, d->pci[0] ? d->pci : "-");
        fflush(stdout);
        if (do_c) d->run_c = pthread_create(&d->th_c, NULL, compute_worker, d) == 0;
        if (do_m) d->run_m = pthread_create(&d->th_m, NULL, memory_worker, d) == 0;
    }
    /* suivi : une ligne STAT par périphérique et par intervalle */
    uint64_t last[256][6]; memset(last, 0, sizeof last); double last_t = g_start;
    while (!g_stop) {
        usleep(200000);
        double t = now_s();
        if (dur > 0 && t - g_start >= dur) { g_stop = 1; break; }
        int any_failed = 0, all_failed = 1;
        for (int s = 0; s < nsel; s++) { if (__atomic_load_n(&act[s]->failed, __ATOMIC_ACQUIRE)) any_failed = 1; else all_failed = 0; }
        (void)any_failed; if (all_failed) { g_stop = 1; break; }
        if (t - last_t >= interval) {
            double dt = t - last_t;
            for (int s = 0; s < nsel; s++) {
                Dev *d = act[s]; if (__atomic_load_n(&d->failed, __ATOMIC_ACQUIRE)) continue;
                uint64_t v[6] = { GET(&d->fp32_flops), GET(&d->fp16_flops), GET(&d->int_ops), GET(&d->mem_bytes), GET(&d->c_err), GET(&d->m_err) };
                pthread_mutex_lock(&g_print);
                printf("STAT t=%.1f dev=%d fp32_gflops=%.1f fp16_gflops=%.1f giops=%.1f mem_gbs=%.1f compute_errors=%llu memory_errors=%llu\n", t - g_start, d->idx,
                       (v[0] - last[s][0]) / dt / 1e9, (v[1] - last[s][1]) / dt / 1e9, (v[2] - last[s][2]) / dt / 1e9, (v[3] - last[s][3]) / dt / 1e9,
                       (unsigned long long)v[4], (unsigned long long)v[5]);
                fflush(stdout); pthread_mutex_unlock(&g_print);
                memcpy(last[s], v, sizeof v);
            }
            last_t = t;
        }
    }
    g_stop = 1;
    for (int s = 0; s < nsel; s++) { Dev *d = act[s]; if (d->run_c) pthread_join(d->th_c, NULL); if (d->run_m) pthread_join(d->th_m, NULL); }
    double tot = now_s() - g_start; if (tot < 1e-3) tot = 1e-3;
    uint64_t errs = 0; int failed = 0;
    for (int s = 0; s < nsel; s++) {
        Dev *d = act[s];
        errs += d->c_err + d->m_err; failed |= d->failed;
        printf("RESULT dev=%d name=\"%s\" t=%.1f fp32_gflops=%.1f fp16_gflops=%.1f giops=%.1f mem_gbs=%.1f mem_tested_mb=%llu compute_errors=%llu memory_errors=%llu launches=%llu passes=%llu%s\n",
               d->idx, d->name, tot, d->fp32_flops / tot / 1e9, d->fp16_flops / tot / 1e9, d->int_ops / tot / 1e9, d->mem_bytes / tot / 1e9,
               (unsigned long long)(d->mem_tested >> 20), (unsigned long long)d->c_err, (unsigned long long)d->m_err, (unsigned long long)d->launches,
               (unsigned long long)d->passes, d->failed ? " failed=1" : "");
        if (d->ctx) p_clReleaseContext(d->ctx);
    }
    printf("SUMMARY status=%s errors=%llu devices=%d duration=%.1f\n", failed ? "FAILED" : (errs ? "FAIL" : "PASS"), (unsigned long long)errs, nsel, tot);
    fflush(stdout);
    for (int i = 0; i < nall; i++) free(all[i].exts);
    free(act); free(all);
    return failed ? 2 : (errs ? 3 : 0);
}
