// Minimal stand-ins for the parts of ncnn used by
// third_party/ncnn/convolution_3x3_winograd_int8.h (Mat views, Option,
// thread/cpu helpers). Not a general ncnn Mat: no refcounted sharing of
// external data, no packing conversions.
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <algorithm>

#if defined(_OPENMP)
#include <omp.h>
#endif

#ifndef NCNN_GNU_INLINE_ASM
#define NCNN_GNU_INLINE_ASM 1
#endif
#define NCNN_LOGE(...) do { fprintf(stderr, __VA_ARGS__); fprintf(stderr, "\n"); } while (0)

namespace ncnn {

class Allocator
{
};

struct Option
{
    int num_threads = 1;
    Allocator* workspace_allocator = 0;
};

static inline int get_omp_thread_num()
{
#if defined(_OPENMP)
    return omp_get_thread_num();
#else
    return 0;
#endif
}

// Tile choice only; fixed values keep the packed-weight format stable.
static inline int get_cpu_level2_cache_size() { return 1024 * 1024; }
static inline int get_physical_cpu_count() { return 4; }
static inline int get_physical_big_cpu_count() { return 4; }

static inline size_t alignSize(size_t sz, int n) { return (sz + n - 1) & -n; }

class Mat
{
public:
    Mat() {}
    Mat(int _w, size_t _elemsize, Allocator* = 0) { create(_w, _elemsize); }
    Mat(int _w, int _h, int _c, size_t _elemsize, Allocator* = 0) { create(_w, _h, _c, _elemsize); }
    Mat(int _w, int _h, int _d, int _c, size_t _elemsize, Allocator* = 0) { create(_w, _h, _d, _c, _elemsize); }
    // external 2-D view
    Mat(int _w, int _h, void* _data, size_t _elemsize = 4u, Allocator* = 0)
        : data(_data), elemsize(_elemsize), dims(2), w(_w), h(_h), d(1), c(1)
    {
        cstep = (size_t)w * h;
    }
    // Copies share the allocation (intrusive refcount, no heap control block,
    // so nothing here can throw; allocation failure leaves the Mat empty).
    Mat(const Mat& m)
    {
        if (m.refcount)
            __atomic_add_fetch(m.refcount, 1, __ATOMIC_ACQ_REL);
        assign_(m);
    }
    Mat& operator=(const Mat& m)
    {
        if (this == &m)
            return *this;
        if (m.refcount)
            __atomic_add_fetch(m.refcount, 1, __ATOMIC_ACQ_REL);
        release();
        assign_(m);
        return *this;
    }
    ~Mat() { release(); }

    // external 3-D view (channel stride = cstep elements)
    static Mat view3d(int _w, int _h, int _c, size_t _cstep, void* _data, size_t _elemsize)
    {
        Mat m;
        m.data = _data;
        m.elemsize = _elemsize;
        m.dims = 3;
        m.w = _w;
        m.h = _h;
        m.d = 1;
        m.c = _c;
        m.cstep = _cstep;
        return m;
    }

    void create(int _w, size_t _elemsize, Allocator* = 0)
    {
        alloc_(1, _w, 1, 1, 1, _elemsize);
    }
    void create(int _w, int _h, int _c, size_t _elemsize, Allocator* = 0)
    {
        alloc_(3, _w, _h, 1, _c, _elemsize);
    }
    void create(int _w, int _h, int _d, int _c, size_t _elemsize, Allocator* = 0)
    {
        alloc_(4, _w, _h, _d, _c, _elemsize);
    }

    bool empty() const { return data == 0 || total() == 0; }
    size_t total() const { return cstep * c; }
    void release()
    {
        if (refcount && __atomic_sub_fetch(refcount, 1, __ATOMIC_ACQ_REL) == 0)
            free(base_);
        base_ = 0;
        refcount = 0;
        data = 0;
        w = h = d = c = dims = 0;
        cstep = 0;
    }

    Mat channel(int q) const
    {
        Mat m = *this;
        m.data = (unsigned char*)data + cstep * q * elemsize;
        m.dims = dims - 1;
        m.c = 1;
        if (m.dims == 3)
            m.cstep = (size_t)w * h * d; // 4-D -> 3-D (w, h, d)
        else
            m.cstep = (size_t)w * h;
        if (dims == 4)
        {
            m.c = d;
            m.d = 1;
            m.cstep = (size_t)w * h;
        }
        return m;
    }
    Mat depth(int z) const
    {
        Mat m = *this;
        m.data = (unsigned char*)data + (size_t)w * h * z * elemsize;
        m.dims = 2;
        m.d = 1;
        m.c = 1;
        m.cstep = (size_t)w * h;
        return m;
    }
    template<typename T>
    T* row(int y) const { return (T*)((unsigned char*)data + (size_t)w * y * elemsize); }
    unsigned char* row(int y) const { return (unsigned char*)data + (size_t)w * y * elemsize; }
    template<typename T>
    operator T*() { return (T*)data; }
    template<typename T>
    operator const T*() const { return (const T*)data; }

    void* data = 0;
    size_t elemsize = 0;
    int elempack = 1;
    Allocator* allocator = 0;
    int dims = 0, w = 0, h = 0, d = 0, c = 0;
    size_t cstep = 0;

private:
    void* base_ = 0;    // start of the owned block (data may point inside it)
    int* refcount = 0;  // stored at the end of the owned block

    void assign_(const Mat& m)
    {
        data = m.data;
        base_ = m.base_;
        refcount = m.refcount;
        elemsize = m.elemsize;
        elempack = m.elempack;
        allocator = m.allocator;
        dims = m.dims;
        w = m.w;
        h = m.h;
        d = m.d;
        c = m.c;
        cstep = m.cstep;
    }

    void alloc_(int _dims, int _w, int _h, int _d, int _c, size_t _elemsize)
    {
        release();
        if (_w <= 0 || _h <= 0 || _d <= 0 || _c <= 0 || _elemsize == 0)
            return;
        size_t _cstep;
        if (_dims <= 2)
            _cstep = (size_t)_w * _h;
        else
            _cstep = alignSize((size_t)_w * _h * _d * _elemsize, 16) / _elemsize;
        const unsigned long long need = (unsigned long long)_cstep * _c * _elemsize;
        if (need > (unsigned long long)((size_t)-1 / 2))
            return; // would overflow size_t (32-bit targets)
        const size_t bytes = alignSize((size_t)need, 64);
        void* p = 0;
        if (posix_memalign(&p, 64, bytes + 64) != 0 || p == 0)
            return;
        base_ = p;
        refcount = (int*)((unsigned char*)p + bytes);
        *refcount = 1;
        data = p;
        dims = _dims;
        w = _w;
        h = _h;
        d = _d;
        c = _c;
        elemsize = _elemsize;
        elempack = 1;
        cstep = _cstep;
    }
};

// Fixed-size array on a Mat: no exceptions, empty after a failed alloc().
template<typename T>
struct Array
{
    Mat m;
    int n = 0;
    bool alloc(int _n)
    {
        m.create(_n, sizeof(T));
        n = m.data ? _n : 0;
        return n > 0;
    }
    void release()
    {
        m.release();
        n = 0;
    }
    T& operator[](size_t i) { return ((T*)m.data)[i]; }
    const T& operator[](size_t i) const { return ((const T*)m.data)[i]; }
    T* data() { return (T*)m.data; }
    const T* data() const { return (const T*)m.data; }
    int size() const { return n; }
    bool empty() const { return n == 0; }
};

} // namespace ncnn
