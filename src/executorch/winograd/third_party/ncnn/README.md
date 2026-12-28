`convolution_3x3_winograd_int8.h` is copied unmodified from ncnn
(https://github.com/Tencent/ncnn, commit 7e36d25, `src/layer/arm/`), BSD-3-Clause,
see `LICENSE.txt`. Only its input transform, packing and int16 GEMM are used;
the output transform is replaced by `../../wino_int8.cpp` (exact recovery + XNNPACK requant).
