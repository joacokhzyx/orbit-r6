#ifndef R6_PE_LINK_H
#define R6_PE_LINK_H

#include <stddef.h>

/* Link the R6 object at obj_path with the runtime and system archives into
 * a PE executable at output, without an external linker. The supported
 * subset is the driver own-entry subset: no MinGW start-up objects, no
 * constructors, no pseudo-relocations. Anything outside it fails closed
 * with one message in error and a false return.
 *
 * Archive order mirrors the ld group the driver used: the runtime archive
 * first, then the gcc/mingwex/mingw32 code archives, then the import
 * libraries. sqlite_lib may be NULL. uses_net adds the Winsock import
 * library. msvcrt_dll is the system msvcrt.dll whose export table is the
 * last-resort import source (the `atexit` case ld handled by naming the
 * DLL directly); it may be NULL to disable that fallback. */
int r6_pe_link(const char *obj_path, const char *runtime_a,
               const char *sqlite_lib, int uses_net,
               const char *libgcc_a, const char *libmingwex_a,
               const char *libmingw32_a, const char *libmsvcrt_a,
               const char *libkernel32_a, const char *libadvapi32_a,
               const char *libws2_32_a, const char *msvcrt_dll,
               const char *output, char *error, size_t error_cap);

#endif
