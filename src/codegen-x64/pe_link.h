#ifndef R6_PE_LINK_H
#define R6_PE_LINK_H

#include <stddef.h>

/* Link the R6 object at obj_path with the runtime and system archives into
 * a PE executable at output, without an external linker.
 *
 * Two modes. Own-entry (crt2_path NULL): the entry symbol is orbit_start
 * and no start-up objects take part. CRT mode (crt2_path, crtbegin_path
 * and crtend_path non-NULL): the three MinGW start-up objects link first
 * and last like the ld argv did, entry_symbol is mainCRTStartup, the
 * __CTOR_LIST__/__DTOR_LIST__ arrays are synthesized from the .CRT$X*
 * sections, and the pseudo-reloc list is empty (an ADDR32 relocation
 * against an import fails closed instead of generating one). Anything
 * outside the measured input set fails closed with one message in error
 * and a false return.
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
               const char *crt2_path, const char *crtbegin_path,
               const char *crtend_path, const char *entry_symbol,
               const char *output, char *error, size_t error_cap);

#endif
