# ZRAM with LZ4 and LZ4KD

- **`lz4kd-integration.patch`** adds the crypto and library Kconfig wiring, makes LZ4
  the default, and limits ZRAM to `lz4` and `lz4kd`. Other exported compression code
  stays for its existing users. The LZ4KD implementation is copied from the locked
  `SukiSU_patch` commit; its bounds, format and speed have not been reviewed here.
- **`0003-built-in-provider-load.patch`** returns `-EEXIST` when Android tries to load
  `zram` or `zsmalloc` as modules, because both are built in. It matches those two
  names exactly and is not the version-check bypass found in some patch collections.
  When rebasing it, check its position relative to the loader's blacklist, signature
  and version handling.

Choose a compressor before ZRAM is initialized; a live device cannot be switched.
Compare compression ratio, latency and CPU cost on real pages before changing the
default.
