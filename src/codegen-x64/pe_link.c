/* pe_link.c -- a PE linker for the own-entry subset.
 *
 * Replaces the GNU ld invocation for modules r6 links without the MinGW
 * start-up (r6_module_native_entry). The inputs are the R6 object, the
 * runtime archive, the gcc/mingwex/mingw32 code archives and the mingw
 * import libraries, in the order the driver grouped them for ld.
 *
 * The relocation inventory behind this file, measured with objdump on the
 * archives above: IMAGE_REL_AMD64_REL32, ADDR32NB, SECREL and ADDR64 only.
 * Anything else fails closed with one LINK diagnostic, as do the start-up
 * sections pe_startup_section forbids and any section this file does not
 * classify. No silent fallbacks: a module this linker refuses does not
 * link at all. */

#include "pe_link.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint16_t rd16(const uint8_t *p) {
    return (uint16_t)(p[0] | ((unsigned)p[1] << 8));
}
static uint32_t rd32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}
static uint64_t rd64(const uint8_t *p) {
    return (uint64_t)rd32(p) | ((uint64_t)rd32(p + 4) << 32);
}
static void wr16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}
static void wr32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}
static void wr64(uint8_t *p, uint64_t v) {
    wr32(p, (uint32_t)v);
    wr32(p + 4, (uint32_t)(v >> 32));
}
static uint64_t align_up(uint64_t v, uint64_t a) {
    return (v + a - 1) & ~(a - 1);
}
static char *xstrdup(const char *s) {
    size_t n = strlen(s) + 1;
    char *p = (char *)malloc(n);
    if (p) memcpy(p, s, n);
    return p;
}
static char *xstrndup(const char *s, size_t n) {
    char *p = (char *)malloc(n + 1);
    if (!p) return NULL;
    memcpy(p, s, n);
    p[n] = '\0';
    return p;
}

/* Growable byte buffer for section contents. */
typedef struct {
    uint8_t *data;
    size_t len;
    size_t cap;
} Buf;

static int buf_reserve(Buf *b, size_t extra) {
    size_t need = b->len + extra;
    if (need <= b->cap) return 1;
    size_t cap = b->cap ? b->cap : 4096;
    while (cap < need) cap *= 2;
    uint8_t *p = (uint8_t *)realloc(b->data, cap);
    if (!p) return 0;
    memset(p + b->len, 0, cap - b->len);
    b->data = p;
    b->cap = cap;
    return 1;
}
static int buf_put(Buf *b, const void *bytes, size_t n) {
    if (!buf_reserve(b, n)) return 0;
    if (n) memcpy(b->data + b->len, bytes, n);
    b->len += n;
    return 1;
}
static int buf_zeros(Buf *b, size_t n) {
    if (!buf_reserve(b, n)) return 0;
    b->len += n;
    return 1;
}
static int buf_align(Buf *b, size_t a, size_t *offset) {
    size_t off = (size_t)align_up(b->len, a);
    if (!buf_zeros(b, off - b->len)) return 0;
    *offset = off;
    return 1;
}

/* ------------------------------------------------------------------ */
/* Archives                                                            */
/* ------------------------------------------------------------------ */

typedef struct {
    char *name;
    const uint8_t *data;
    size_t size;
    size_t hdr_offset;
} ArchMember;

typedef struct {
    char *sym;
    size_t member_offset;
} ArchIndex;

typedef struct {
    uint8_t *buf;
    size_t len;
    ArchMember *members;
    size_t count;
    size_t cap;
    ArchIndex *index;
    size_t nindex;
} Arch;

/* Parse one archive into member slices over its buffer. The symbol-table
 * member ("/") and the long-name member ("//") are consumed, not indexed.
 * Returns 0 with a message in err on malformed input. */
static int arch_parse(const char *path, Arch *arch, char *err, size_t errcap) {
    FILE *fp = fopen(path, "rb");
    if (!fp) {
        snprintf(err, errcap, "cannot open archive %s", path);
        return 0;
    }
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        snprintf(err, errcap, "cannot size archive %s", path);
        return 0;
    }
    long end = ftell(fp);
    if (end < 0 || fseek(fp, 0, SEEK_SET) != 0) {
        fclose(fp);
        snprintf(err, errcap, "cannot size archive %s", path);
        return 0;
    }
    arch->buf = (uint8_t *)malloc((size_t)end ? (size_t)end : 1);
    arch->len = fread(arch->buf, 1, (size_t)end, fp);
    fclose(fp);
    if (arch->len < 8 || memcmp(arch->buf, "!<arch>\n", 8) != 0) {
        snprintf(err, errcap, "%s is not an archive", path);
        return 0;
    }
    const uint8_t *names = NULL;
    size_t names_len = 0;
    size_t pos = 8;
    while (pos + 60 <= arch->len) {
        const uint8_t *hdr = arch->buf + pos;
        char sizebuf[13];
        memcpy(sizebuf, hdr + 48, 12);
        sizebuf[12] = '\0';
        long msize = atol(sizebuf);
        if (msize < 0 || pos + 60 + (size_t)msize > arch->len) {
            snprintf(err, errcap, "truncated member in %s", path);
            return 0;
        }
        char rawname[17];
        memcpy(rawname, hdr, 16);
        rawname[16] = '\0';
        const uint8_t *data = hdr + 60;
        if (strcmp(rawname, "//") == 0 || strncmp(rawname, "// ", 3) == 0) {
            for (int i = 15; i > 0 && rawname[i] == ' '; i--) rawname[i] = '\0';
            if (strcmp(rawname, "//") == 0) {
                names = data;
                names_len = (size_t)msize;
                goto next;
            }
        }
        if (strcmp(rawname, "/") == 0 || strncmp(rawname, "/ ", 2) == 0) {
            /* Symbol index: u32be count, u32be member offsets, then the
             * symbol names as a NUL-separated string block. */
            if (msize >= 4) {
                uint32_t cnt = ((uint32_t)data[0] << 24) | ((uint32_t)data[1] << 16) |
                               ((uint32_t)data[2] << 8) | (uint32_t)data[3];
                size_t off = 4 + (size_t)cnt * 4;
                if (off <= (size_t)msize) {
                    arch->index = (ArchIndex *)calloc(cnt ? cnt : 1, sizeof(ArchIndex));
                    if (arch->index) {
                        size_t p = off;
                        for (uint32_t ci = 0; ci < cnt && p < (size_t)msize; ci++) {
                            uint32_t mo = ((uint32_t)data[4 + (size_t)ci * 4] << 24) |
                                          ((uint32_t)data[5 + (size_t)ci * 4] << 16) |
                                          ((uint32_t)data[6 + (size_t)ci * 4] << 8) |
                                          (uint32_t)data[7 + (size_t)ci * 4];
                            arch->index[ci].sym = xstrdup((const char *)data + p);
                            arch->index[ci].member_offset = mo;
                            while (p < (size_t)msize && data[p]) p++;
                            p++;
                        }
                        arch->nindex = cnt;
                    }
                }
            }
            goto next;
        }
        {
            char *name = NULL;
            if (rawname[0] == '/' && rawname[1] >= '0' && rawname[1] <= '9') {
                long off = atol(rawname + 1);
                if (!names || (size_t)off >= names_len) {
                    snprintf(err, errcap, "bad long name in %s", path);
                    return 0;
                }
                size_t max = names_len - (size_t)off;
                size_t n = 0;
                while (n < max && names[off + n] != '/' && names[off + n] != '\n') n++;
                name = xstrndup((const char *)names + off, n);
            } else if (rawname[0] == '#') {
                snprintf(err, errcap, "BSD archive member names unsupported in %s", path);
                return 0;
            } else {
                char trimmed[17];
                memcpy(trimmed, rawname, 16);
                trimmed[16] = '\0';
                for (int i = 15; i > 0 && trimmed[i] == ' '; i--) trimmed[i] = '\0';
                size_t n = strlen(trimmed);
                if (n && trimmed[n - 1] == '/') trimmed[n - 1] = '\0';
                name = xstrdup(trimmed);
            }
            if (!name) {
                snprintf(err, errcap, "out of memory on %s", path);
                return 0;
            }
            if (arch->count == arch->cap) {
                size_t cap = arch->cap ? arch->cap * 2 : 64;
                ArchMember *m = (ArchMember *)realloc(arch->members, cap * sizeof(*m));
                if (!m) {
                    free(name);
                    snprintf(err, errcap, "out of memory on %s", path);
                    return 0;
                }
                arch->members = m;
                arch->cap = cap;
            }
            arch->members[arch->count].name = name;
            arch->members[arch->count].data = data;
            arch->members[arch->count].size = (size_t)msize;
            arch->members[arch->count].hdr_offset = pos;
            arch->count++;
        }
    next:
        pos += 60 + (size_t)msize + ((size_t)msize & 1u);
    }
    return 1;
}

static void arch_free(Arch *arch) {
    for (size_t i = 0; i < arch->count; i++) free(arch->members[i].name);
    free(arch->members);
    for (size_t i = 0; i < arch->nindex; i++) free(arch->index[i].sym);
    free(arch->index);
    free(arch->buf);
    memset(arch, 0, sizeof(*arch));
}

/* ------------------------------------------------------------------ */
/* COFF objects                                                        */
/* ------------------------------------------------------------------ */

enum {
    GRP_TEXT = 0,
    GRP_RDATA,
    GRP_DATA,
    GRP_PDATA,
    GRP_XDATA,
    GRP_BSS,
    GRP_TLS,
    GRP_TLSZ,
    GRP_CTOR,
    GRP_COUNT
};

typedef struct {
    char name[64];
    uint32_t vsize;
    uint32_t rawsize;
    const uint8_t *raw;
    uint32_t chars;
    uint32_t nreloc;
    const uint8_t *relocs;
    int group;       /* GRP_* or -1 to skip; -2 rejected later */
    int ctor_kind;   /* GRP_CTOR ordering: 0 ctors list, 1 dtors list,
                        2..7 the .CRT$XC/XI/XL/XP/XT/XD groups, ld-script order */
    uint64_t group_off;
    uint32_t align;
} CoffSection;

typedef struct {
    char *name;
    uint32_t value;
    int16_t section; /* 1-based; 0 undefined, -1 absolute, -2 common */
    uint16_t type;
    uint8_t storage;
    int is_aux;
} CoffSymbol;

typedef struct CoffObj {
    const uint8_t *base;
    size_t len;
    uint8_t *owned; /* non-NULL only for the main object file */
    char *label;
    CoffSection *secs;
    size_t nsec;
    CoffSymbol *syms;
    size_t nsyms;
    int included;
} CoffObj;

static void coff_free(CoffObj *o) {
    if (!o) return;
    for (size_t i = 0; i < o->nsyms; i++) free(o->syms[i].name);
    free(o->syms);
    free(o->secs);
    free(o->owned);
    free(o->label);
    free(o);
}

static const char *coff_str(const uint8_t *strtab, size_t strtab_len, uint32_t off) {
    if (off >= strtab_len) return "";
    return (const char *)strtab + off;
}

/* Parse one COFF object over base[0..len). Records the string table
 * names as fresh copies; section raw bytes stay borrowed. */
static CoffObj *coff_parse(const uint8_t *base, size_t len, const char *label,
                           char *err, size_t errcap) {
    if (len < 20 || rd16(base) != 0x8664) {
        snprintf(err, errcap, "%s is not an x86-64 COFF object", label);
        return NULL;
    }
    uint16_t nsec = rd16(base + 2);
    uint32_t symtab = rd32(base + 8);
    uint32_t nsyms = rd32(base + 12);
    uint16_t optsize = rd16(base + 16);
    if (symtab == 0 || (uint64_t)symtab + (uint64_t)nsyms * 18 > len) {
        snprintf(err, errcap, "%s has no readable symbol table", label);
        return NULL;
    }
    const uint8_t *strtab = base + symtab + (size_t)nsyms * 18;
    size_t strtab_len = (uint64_t)symtab + (uint64_t)nsyms * 18 <= len
                            ? len - (size_t)(symtab + (size_t)nsyms * 18)
                            : 0;
    if (strtab_len < 4) {
        snprintf(err, errcap, "%s has no string table", label);
        return NULL;
    }
    CoffObj *o = (CoffObj *)calloc(1, sizeof(*o));
    if (!o) {
        snprintf(err, errcap, "out of memory on %s", label);
        return NULL;
    }
    o->base = base;
    o->len = len;
    o->label = xstrdup(label);
    o->nsec = nsec;
    o->secs = (CoffSection *)calloc(nsec ? nsec : 1, sizeof(CoffSection));
    o->nsyms = nsyms;
    o->syms = (CoffSymbol *)calloc(nsyms ? nsyms : 1, sizeof(CoffSymbol));
    if (!o->label || !o->secs || !o->syms) {
        snprintf(err, errcap, "out of memory on %s", label);
        coff_free(o);
        return NULL;
    }
    const uint8_t *secrose = base + 20 + optsize;
    for (size_t i = 0; i < o->nsec; i++) {
        const uint8_t *s = secrose + i * 40;
        if (s + 40 > base + len) {
            snprintf(err, errcap, "%s has a truncated section table", label);
            coff_free(o);
            return NULL;
        }
        CoffSection *cs = &o->secs[i];
        if (s[0] == '/' && s[1] >= '0' && s[1] <= '9') {
            const char *nm = coff_str(strtab, strtab_len, (uint32_t)atol((const char *)s + 1));
            snprintf(cs->name, sizeof cs->name, "%s", nm);
        } else {
            memcpy(cs->name, s, 8);
            cs->name[8] = '\0';
        }
        cs->vsize = rd32(s + 8);
        cs->rawsize = rd32(s + 16);
        cs->chars = rd32(s + 36);
        uint32_t rawptr = rd32(s + 20);
        if (cs->chars & 0x80u) {
            /* CNT_UNINITIALIZED_DATA: rawsize still carries the size in an
             * object file, but there are no bytes behind the pointer. */
            cs->raw = NULL;
        } else {
            cs->raw = (cs->rawsize && rawptr < len) ? base + rawptr : NULL;
            if (cs->rawsize && (!cs->raw || rawptr + cs->rawsize > len)) {
                snprintf(err, errcap, "%s section %s is truncated", label, cs->name);
                coff_free(o);
                return NULL;
            }
        }
        cs->nreloc = rd16(s + 32);
        uint32_t relptr = rd32(s + 24);
        cs->relocs = (cs->nreloc && relptr < len) ? base + relptr : NULL;
        if (cs->nreloc == 0xFFFF || (cs->nreloc && (!cs->relocs || (uint64_t)relptr + (uint64_t)cs->nreloc * 10 > len))) {
            snprintf(err, errcap, "%s section %s relocations unsupported", label, cs->name);
            coff_free(o);
            return NULL;
        }
        uint32_t expn = (cs->chars & 0x00F00000u) >> 20;
        cs->align = expn <= 15 ? (1u << expn) : 1u;
        if (cs->align == 0) cs->align = 1;
        cs->group = -1;
    }
    size_t i = 0;
    while (i < nsyms) {
        const uint8_t *sym = base + symtab + i * 18;
        CoffSymbol *cs = &o->syms[i];
        if (sym[0] == 0 && sym[1] == 0 && sym[2] == 0 && sym[3] == 0) {
            cs->name = xstrdup(coff_str(strtab, strtab_len, rd32(sym + 4)));
        } else {
            char tmp[9];
            memcpy(tmp, sym, 8);
            tmp[8] = '\0';
            cs->name = xstrdup(tmp);
        }
        cs->value = rd32(sym + 8);
        cs->section = (int16_t)rd16(sym + 12);
        cs->type = rd16(sym + 14);
        cs->storage = sym[16];
        cs->is_aux = 0;
        if (!cs->name) {
            snprintf(err, errcap, "out of memory on %s", label);
            coff_free(o);
            return NULL;
        }
        uint8_t aux = sym[17];
        for (uint8_t a = 1; a <= aux && i + a < nsyms; a++) o->syms[i + a].is_aux = 1;
        i += 1u + aux;
    }
    return o;
}

/* ------------------------------------------------------------------ */
/* String map (open addressing, keys owned by callers' tables)         */
/* ------------------------------------------------------------------ */

typedef struct {
    const char **keys;
    int64_t *vals;
    size_t cap;
    size_t count;
} StrMap;

static uint64_t hash_str(const char *s) {
    uint64_t h = 1469598103934665603ULL;
    while (*s) {
        h ^= (uint8_t)*s++;
        h *= 1099511628211ULL;
    }
    return h;
}
static int strmap_init(StrMap *m, size_t cap) {
    m->keys = (const char **)calloc(cap, sizeof(const char *));
    m->vals = (int64_t *)calloc(cap, sizeof(int64_t));
    if (!m->keys || !m->vals) return 0;
    m->cap = cap;
    m->count = 0;
    return 1;
}
static int strmap_get(const StrMap *m, const char *key, int64_t *out) {
    if (!m->cap) return 0;
    size_t mask = m->cap - 1;
    size_t i = (size_t)hash_str(key) & mask;
    while (m->keys[i]) {
        if (strcmp(m->keys[i], key) == 0) {
            *out = m->vals[i];
            return 1;
        }
        i = (i + 1) & mask;
    }
    return 0;
}
static int strmap_put(StrMap *m, const char *key, int64_t val, int overwrite) {
    if (!m->cap || m->count * 2 >= m->cap) return 0;
    size_t mask = m->cap - 1;
    size_t i = (size_t)hash_str(key) & mask;
    while (m->keys[i]) {
        if (strcmp(m->keys[i], key) == 0) {
            if (overwrite) m->vals[i] = val;
            return 1;
        }
        i = (i + 1) & mask;
    }
    m->keys[i] = key;
    m->vals[i] = val;
    m->count++;
    return 1;
}

/* ------------------------------------------------------------------ */
/* Link model                                                          */
/* ------------------------------------------------------------------ */

typedef enum {
    GS_UNDEF,
    GS_DEFINED,
    GS_COMMON,
    GS_IMPORT_IAT,
    GS_IMPORT_THUNK,
    GS_TLS_INDEX,
    GS_IMAGEBASE,
    GS_CTOR_LIST,
    GS_DTOR_LIST,
    GS_PSEUDO_LIST,
    GS_TLS_START,
    GS_TLS_END
} GKind;

typedef struct {
    char *impname;
    int dll;
    int used;
    int thunk_needed;
    uint64_t iat_va;
    uint64_t thunk_va;
    uint64_t thunk_off;
    uint64_t iat_off;
    uint64_t hintname_off;
} ImportRec;

typedef struct {
    char *name;
    GKind kind;
    CoffObj *obj;
    int symidx;
    uint64_t common_size;
    uint64_t common_off; /* offset inside the merged .bss group */
    int import_idx;
    int weak_undef;
} GSym;

typedef struct {
    CoffObj *obj;
    int included;
    int is_stub;
} ProvMember;

typedef enum { PROV_CODE, PROV_IMPORT } ProvKind;

typedef struct {
    Arch arch;
    ProvKind kind;
    const char *dll_name;
    char *path;
    ProvMember *members;
    size_t nmembers;
} Provider;

typedef struct {
    char *err;
    size_t errcap;
    Provider *provs;
    size_t nprovs;
    StrMap code_index;   /* symbol -> (provider << 20) | member */
    StrMap export_index; /* msvcrt export name -> 1 */
    GSym *gsyms;
    size_t ngsyms;
    size_t gsym_cap;
    StrMap gsym_index;   /* symbol -> gsym index */
    ImportRec *imports;
    size_t nimports;
    size_t import_cap;
    char **dlls;
    size_t ndlls;
    size_t dll_cap;
    CoffObj *main_obj;
    CoffObj **included;
    size_t ninc;
    char **comdat_seen;
    size_t ncomdat;
    size_t comdat_cap;
    /* group state filled in phase 3 */
    uint32_t *reloc_sites;
    size_t nreloc_sites;
    size_t reloc_cap;
    uint64_t reloc_rva;
    uint8_t *export_buf;
    uint64_t tls_dir_off;
    int tls_needed;
    int tls_dir_emitted;
    uint64_t tls_callbacks_off;
    int have_tls_callbacks;
    uint64_t entry_rva;
    const char *entry_symbol;
    int crt_mode;
    CoffSection **ctor_secs;
    CoffObj **ctor_objs;
    size_t nctor;
    size_t ctor_cap;
    uint64_t ctor_list_off;
    uint64_t dtor_list_off;
    uint64_t pseudo_list_off;
    Buf groups[GRP_COUNT];
    uint64_t group_rva[GRP_COUNT];
    uint64_t tls_zero;
    uint64_t tls_index_off;
    int tls_index_placed;
    uint8_t *idata;
    size_t idata_len;
    uint64_t idata_rva;
    Buf reloc_buf;
    int failed;
} Linker;

static int link_fail(Linker *lx, const char *msg) {
    if (!lx->failed) snprintf(lx->err, lx->errcap, "%s", msg);
    lx->failed = 1;
    return 0;
}
static int link_failf(Linker *lx, const char *fmt, const char *arg) {
    if (!lx->failed) snprintf(lx->err, lx->errcap, fmt, arg);
    lx->failed = 1;
    return 0;
}

static int dll_add(Linker *lx, const char *name) {
    for (size_t i = 0; i < lx->ndlls; i++)
        if (strcmp(lx->dlls[i], name) == 0) return (int)i;
    if (lx->ndlls == lx->dll_cap) {
        size_t cap = lx->dll_cap ? lx->dll_cap * 2 : 8;
        char **p = (char **)realloc(lx->dlls, cap * sizeof(char *));
        if (!p) return -1;
        lx->dlls = p;
        lx->dll_cap = cap;
    }
    lx->dlls[lx->ndlls] = xstrdup(name);
    if (!lx->dlls[lx->ndlls]) return -1;
    return (int)lx->ndlls++;
}

static int import_rec_new(Linker *lx, const char *impname, int dll) {
    for (size_t i = 0; i < lx->nimports; i++)
        if (lx->imports[i].dll == dll && strcmp(lx->imports[i].impname, impname) == 0)
            return (int)i;
    if (lx->nimports == lx->import_cap) {
        size_t cap = lx->import_cap ? lx->import_cap * 2 : 64;
        ImportRec *p = (ImportRec *)realloc(lx->imports, cap * sizeof(ImportRec));
        if (!p) return -1;
        lx->imports = p;
        lx->import_cap = cap;
    }
    ImportRec *r = &lx->imports[lx->nimports];
    memset(r, 0, sizeof(*r));
    r->impname = xstrdup(impname);
    r->dll = dll;
    if (!r->impname) return -1;
    return (int)lx->nimports++;
}

static int gsym_get_or_create(Linker *lx, const char *name, int *created) {
    int64_t idx;
    if (created) *created = 0;
    if (strmap_get(&lx->gsym_index, name, &idx)) return (int)idx;
    if (lx->ngsyms == lx->gsym_cap) {
        size_t cap = lx->gsym_cap ? lx->gsym_cap * 2 : 1024;
        GSym *p = (GSym *)realloc(lx->gsyms, cap * sizeof(GSym));
        if (!p) return -1;
        lx->gsyms = p;
        lx->gsym_cap = cap;
    }
    int id = (int)lx->ngsyms++;
    GSym *g = &lx->gsyms[id];
    memset(g, 0, sizeof(*g));
    g->name = xstrdup(name);
    g->kind = GS_UNDEF;
    g->import_idx = -1;
    if (!g->name || !strmap_put(&lx->gsym_index, g->name, id, 0)) return -1;
    if (created) *created = 1;
    return id;
}

static int member_is_import_stub(const CoffObj *o) {
    for (size_t i = 0; i < o->nsec; i++)
        if (strcmp(o->secs[i].name, ".idata$6") == 0) return 1;
    return 0;
}

static int provider_add(Linker *lx, const char *path, ProvKind kind, const char *dll_name) {
    lx->provs = (Provider *)realloc(lx->provs, (lx->nprovs + 1) * sizeof(Provider));
    if (!lx->provs) return link_fail(lx, "out of memory");
    Provider *pr = &lx->provs[lx->nprovs];
    memset(pr, 0, sizeof(*pr));
    pr->kind = kind;
    pr->dll_name = dll_name;
    pr->path = xstrdup(path);
    lx->nprovs++;
    char tmp[256];
    if (!arch_parse(path, &pr->arch, tmp, sizeof tmp)) return link_fail(lx, tmp);
    pr->members = (ProvMember *)calloc(pr->arch.count ? pr->arch.count : 1, sizeof(ProvMember));
    pr->nmembers = pr->arch.count;
    if (!pr->members) return link_fail(lx, "out of memory");
    for (size_t i = 0; i < pr->arch.count; i++) pr->members[i].is_stub = -1;
    return 1;
}

/* Parse (once) and return one archive member's object. */
static CoffObj *member_obj(Linker *lx, Provider *pr, size_t mi) {
    ProvMember *pm = &pr->members[mi];
    if (pm->obj) return pm->obj;
    char label[200];
    char tmp[512];
    snprintf(label, sizeof label, "%s(%s)", pr->path, pr->arch.members[mi].name);
    CoffObj *o = coff_parse(pr->arch.members[mi].data, pr->arch.members[mi].size, label, tmp, sizeof tmp);
    if (!o) {
        link_fail(lx, tmp);
        return NULL;
    }
    pm->obj = o;
    pm->is_stub = member_is_import_stub(o);
    return o;
}

/* Import-object members (the sqlite3.lib form): a 20-byte header
 * (Sig1 0, Sig2 0xFFFF, machine, type-info) then symbol and module
 * strings. They carry no sections; the linker turns them into imports. */
static int member_is_import_object(const uint8_t *data, size_t len) {
    return len >= 20 && rd16(data) == 0 && rd16(data + 2) == 0xFFFF;
}

static const char *import_object_strings(const uint8_t *data, size_t len,
                                         const char **dll_out) {
    if (len < 21) return NULL;
    const char *sym = (const char *)data + 20;
    size_t max = len - 20;
    size_t n = 0;
    while (n < max && sym[n]) n++;
    if (n == max || n + 1 >= max) return NULL;
    *dll_out = sym + n + 1;
    return sym;
}

static const char *stub_impname(const CoffObj *o) {
    for (size_t s = 0; s < o->nsec; s++)
        if (strcmp(o->secs[s].name, ".idata$6") == 0 && o->secs[s].raw && o->secs[s].rawsize > 2)
            return (const char *)o->secs[s].raw + 2;
    return NULL;
}

/* Build symbol -> (provider, member) from each archive's own index when it
 * has one (parsed lazily: only the members actually pulled get parsed).
 * First provider wins, in the order the driver grouped the archives for
 * ld. Archives without an index fall back to scanning their members. */
static int build_symbol_index(Linker *lx) {
    for (size_t pi = 0; pi < lx->nprovs; pi++) {
        Provider *pr = &lx->provs[pi];
        if (pr->arch.nindex) {
            for (size_t ii = 0; ii < pr->arch.nindex; ii++) {
                size_t off = pr->arch.index[ii].member_offset;
                size_t lo = 0, hi = pr->nmembers;
                while (lo < hi) {
                    size_t mid = (lo + hi) / 2;
                    if (pr->arch.members[mid].hdr_offset < off) lo = mid + 1;
                    else hi = mid;
                }
                if (lo >= pr->nmembers || pr->arch.members[lo].hdr_offset != off) continue;
                int64_t enc = ((int64_t)pi << 20) | (int64_t)lo;
                strmap_put(&lx->code_index, pr->arch.index[ii].sym, enc, 0);
            }
            continue;
        }
        for (size_t mi = 0; mi < pr->nmembers; mi++) {
            if (member_is_import_object(pr->arch.members[mi].data,
                                        pr->arch.members[mi].size)) {
                const char *dll = NULL;
                const char *sym = import_object_strings(pr->arch.members[mi].data,
                                                        pr->arch.members[mi].size, &dll);
                if (sym) {
                    int64_t enc = ((int64_t)pi << 20) | (int64_t)mi;
                    strmap_put(&lx->code_index, sym, enc, 0);
                    if (strncmp(sym, "__imp_", 6) == 0) {
                        strmap_put(&lx->code_index, sym + 6, enc, 0);
                    } else {
                        char buf[256];
                        snprintf(buf, sizeof buf, "__imp_%s", sym);
                        char *dup = xstrdup(buf);
                        if (dup) strmap_put(&lx->code_index, dup, enc, 0);
                    }
                }
                continue;
            }
            CoffObj *o = member_obj(lx, pr, mi);
            if (!o) return 0;
            for (size_t si = 0; si < o->nsyms; si++) {
                CoffSymbol *sym = &o->syms[si];
                if (sym->is_aux || sym->storage != 2 || sym->section <= 0) continue;
                int64_t enc = ((int64_t)pi << 20) | (int64_t)mi;
                strmap_put(&lx->code_index, sym->name, enc, 0);
            }
        }
    }
    return 1;
}

static int special_symbol(const char *name, GKind *kind);

/* Register one included object's defined and undefined externals. */
static int register_object(Linker *lx, CoffObj *o) {
    for (size_t si = 0; si < o->nsyms; si++) {
        CoffSymbol *sym = &o->syms[si];
        if (sym->is_aux || sym->storage != 2) continue;
        int gi = gsym_get_or_create(lx, sym->name, NULL);
        if (gi < 0) return link_fail(lx, "out of memory");
        GSym *g = &lx->gsyms[gi];
        {
            /* Linker-synthesized symbols win over object definitions: the
             * loader writes the TLS index into our slot, so a second
             * _tls_index storage in some member must stay unreferenced. */
            GKind sk;
            if (special_symbol(sym->name, &sk) &&
                (sk == GS_CTOR_LIST || sk == GS_DTOR_LIST ||
                 sk == GS_PSEUDO_LIST || sk == GS_TLS_START || sk == GS_TLS_END)) {
                g->kind = sk;
                continue;
            }
        }
        if (sym->section > 0) {
            if (g->kind == GS_DEFINED && g->obj != o) {
                /* COMDAT definitions (the .refptr.* sections mingw emits
                 * per member) collapse to the first one, as ld discards
                 * the later copies. */
                CoffSymbol *ds = &g->obj->syms[g->symidx];
                const char *oldsec = ds->section > 0 ? g->obj->secs[ds->section - 1].name : "";
                const char *newsec = o->secs[sym->section - 1].name;
                uint32_t oldchars = ds->section > 0 ? g->obj->secs[ds->section - 1].chars : 0;
                uint32_t newchars = o->secs[sym->section - 1].chars;
                if ((oldchars & 0x1000u) && (newchars & 0x1000u) &&
                    strcmp(oldsec, newsec) == 0)
                    continue;
                return link_failf(lx, "multiple definition of %s", sym->name);
            }
            g->kind = GS_DEFINED;
            g->obj = o;
            g->symidx = (int)si;
            g->import_idx = -1;
        } else if (sym->section == -2) {
            if (g->kind == GS_UNDEF) {
                g->kind = GS_COMMON;
                g->common_size = sym->value;
            } else if (g->kind == GS_COMMON && sym->value > g->common_size) {
                g->common_size = sym->value;
            }
        }
    }
    o->included = 1;
    /* Merge order is registration (pull) order, as in ld: the first
     * definition registered is the first COMDAT copy placed. */
    {
        CoffObj **p = (CoffObj **)realloc(lx->included, (lx->ninc + 1) * sizeof(CoffObj *));
        if (!p) return link_fail(lx, "out of memory");
        lx->included = p;
        lx->included[lx->ninc++] = o;
    }
    return 1;
}

static int include_member(Linker *lx, size_t pi, size_t mi) {
    Provider *pr = &lx->provs[pi];
    ProvMember *pm = &pr->members[mi];
    if (pm->included) return 1;
    if (!member_obj(lx, pr, mi)) return 0;
    pm->included = 1;
    return register_object(lx, pm->obj);
}

static int special_symbol(const char *name, GKind *kind) {
    if (strcmp(name, "_tls_index") == 0) {
        *kind = GS_TLS_INDEX;
        return 1;
    }
    if (strcmp(name, "__image_base__") == 0 || strcmp(name, "___image_base__") == 0 ||
        strcmp(name, "__ImageBase") == 0) {
        *kind = GS_IMAGEBASE;
        return 1;
    }
    if (strcmp(name, "__CTOR_LIST__") == 0 || strcmp(name, "___CTOR_LIST__") == 0) {
        *kind = GS_CTOR_LIST;
        return 1;
    }
    if (strcmp(name, "__DTOR_LIST__") == 0 || strcmp(name, "___DTOR_LIST__") == 0) {
        *kind = GS_DTOR_LIST;
        return 1;
    }
    if (strcmp(name, "__RUNTIME_PSEUDO_RELOC_LIST__") == 0 ||
        strcmp(name, "___RUNTIME_PSEUDO_RELOC_LIST__") == 0 ||
        strcmp(name, "__RUNTIME_PSEUDO_RELOC_LIST_END__") == 0 ||
        strcmp(name, "___RUNTIME_PSEUDO_RELOC_LIST_END__") == 0 ||
        strcmp(name, "__rt_psrelocs_start") == 0 || strcmp(name, "__rt_psrelocs_end") == 0) {
        *kind = GS_PSEUDO_LIST;
        return 1;
    }
    if (strcmp(name, "_tls_start") == 0 || strcmp(name, "__tls_start__") == 0) {
        *kind = GS_TLS_START;
        return 1;
    }
    if (strcmp(name, "_tls_end") == 0 || strcmp(name, "__tls_end__") == 0) {
        *kind = GS_TLS_END;
        return 1;
    }
    return 0;
}

/* One fixpoint pass over the strong undefined symbols. Returns the
 * number resolved this pass, or -1 on error. */
static int resolve_pass(Linker *lx) {
    int resolved = 0;
    for (size_t i = 0; i < lx->ngsyms; i++) {
        GSym *g = &lx->gsyms[i];
        if (g->kind != GS_UNDEF || g->weak_undef) continue;
        const char *name = g->name;
        GKind sk;
        if (special_symbol(name, &sk)) {
            g->kind = sk;
            resolved++;
            continue;
        }
        int64_t enc;
        if (strmap_get(&lx->code_index, name, &enc)) {
            size_t pi2 = (size_t)(enc >> 20), mi2 = (size_t)(enc & 0xFFFFF);
            Provider *pr = &lx->provs[pi2];
            ProvMember *pm = &pr->members[mi2];
            if (member_is_import_object(pr->arch.members[mi2].data,
                                        pr->arch.members[mi2].size)) {
                const char *dllname = NULL;
                const char *sym = import_object_strings(pr->arch.members[mi2].data,
                                                        pr->arch.members[mi2].size, &dllname);
                if (!sym || !dllname) {
                    link_failf(lx, "malformed import object for %s", name);
                    return -1;
                }
                const char *impname = strncmp(name, "__imp_", 6) == 0 ? name + 6 : name;
                int dll = dll_add(lx, dllname);
                int rec = dll >= 0 ? import_rec_new(lx, impname, dll) : -1;
                if (rec < 0) return -1;
                lx->gsyms[i].kind = strncmp(name, "__imp_", 6) == 0 ? GS_IMPORT_IAT : GS_IMPORT_THUNK;
                lx->gsyms[i].import_idx = rec;
                lx->imports[rec].used = 1;
                resolved++;
                continue;
            }
            CoffObj *mo = member_obj(lx, pr, mi2);
            if (!mo) return -1;
            if (pr->kind == PROV_IMPORT && pm->is_stub) {
                const char *impname = stub_impname(mo);
                if (!impname) {
                    link_failf(lx, "import stub for %s has no name", name);
                    return -1;
                }
                int dll = dll_add(lx, pr->dll_name);
                int rec = dll >= 0 ? import_rec_new(lx, impname, dll) : -1;
                if (rec < 0) return -1;
                lx->gsyms[i].kind = strncmp(name, "__imp_", 6) == 0 ? GS_IMPORT_IAT : GS_IMPORT_THUNK;
                lx->gsyms[i].import_idx = rec;
                lx->imports[rec].used = 1;
                resolved++;
                continue;
            }
            if (!include_member(lx, pi2, mi2)) return -1;
            resolved++;
            continue;
        }
        const char *expname = strncmp(name, "__imp_", 6) == 0 ? name + 6 : name;
        int64_t dummy;
        if (strmap_get(&lx->export_index, expname, &dummy)) {
            int dll = dll_add(lx, "msvcrt.dll");
            int rec = dll >= 0 ? import_rec_new(lx, expname, dll) : -1;
            if (rec < 0) return -1;
            g->kind = strncmp(name, "__imp_", 6) == 0 ? GS_IMPORT_IAT : GS_IMPORT_THUNK;
            g->import_idx = rec;
            lx->imports[rec].used = 1;
            resolved++;
        }
    }
    /* Refresh pointers: gsyms may have reallocated during includes. */
    return resolved;
}

/* ------------------------------------------------------------------ */
/* Section classification and merge                                    */
/* ------------------------------------------------------------------ */

static int starts_with(const char *s, const char *prefix) {
    return strncmp(s, prefix, strlen(prefix)) == 0;
}

static const char *const startup_sections[] = {
    ".ctors", ".dtors", ".init_array", ".fini_array", ".preinit_array", NULL
};

/* Map one input section to an output group. Returns the group, -1 to
 * skip the section, or -2 after recording the refusal. */
static int classify_section(Linker *lx, CoffSection *cs) {
    const char *name = cs->name;
    cs->ctor_kind = -1;
    if ((strcmp(name, ".ctors") == 0 || starts_with(name, ".ctors."))) {
        cs->ctor_kind = 0;
        return GRP_CTOR;
    }
    if ((strcmp(name, ".dtors") == 0 || starts_with(name, ".dtors."))) {
        cs->ctor_kind = 1;
        return GRP_CTOR;
    }
    if (starts_with(name, ".CRT$X")) {
        char g = name[6];
        int kind = g == 'C' ? 2 : g == 'I' ? 3 : g == 'L' ? 4 :
                   g == 'P' ? 5 : g == 'T' ? 6 : g == 'D' ? 7 : -1;
        if (kind >= 0) {
            cs->ctor_kind = kind;
            return GRP_CTOR;
        }
    }
    for (int i = 0; startup_sections[i]; i++) {
        size_t n = strlen(startup_sections[i]);
        if (strncmp(name, startup_sections[i], n) == 0 &&
            (name[n] == '\0' || name[n] == '$')) {
            link_failf(lx, "section %s needs the MinGW start-up", name);
            return -2;
        }
    }
    if (starts_with(name, ".CRT")) {
        link_failf(lx, "unsupported start-up section %s", name);
        return -2;
    }
    if (starts_with(name, ".debug") || starts_with(name, ".zdebug") ||
        starts_with(name, ".note") || starts_with(name, ".comment") ||
        starts_with(name, ".gnu."))
        return -1;
    if (starts_with(name, ".text")) return GRP_TEXT;
    if (starts_with(name, ".rdata")) return GRP_RDATA;
    if (starts_with(name, ".pdata")) return GRP_PDATA;
    if (starts_with(name, ".xdata")) return GRP_XDATA;
    if (starts_with(name, ".data")) return GRP_DATA;
    if (starts_with(name, ".bss")) return GRP_BSS;
    if (strcmp(name, ".tls") == 0 || starts_with(name, ".tls$"))
        return (cs->chars & 0x80u) ? GRP_TLSZ : GRP_TLS; /* CNT_UNINITIALIZED_DATA */
    if (starts_with(name, ".idata")) {
        link_failf(lx, "section %s belongs to an import library", name);
        return -2;
    }
    link_failf(lx, "unsupported section %s", name);
    return -2;
}

static int comdat_already_seen(Linker *lx, const char *name) {
    for (size_t i = 0; i < lx->ncomdat; i++)
        if (strcmp(lx->comdat_seen[i], name) == 0) return 1;
    if (lx->ncomdat == lx->comdat_cap) {
        size_t cap = lx->comdat_cap ? lx->comdat_cap * 2 : 64;
        char **p = (char **)realloc(lx->comdat_seen, cap * sizeof(char *));
        if (!p) return 1;
        lx->comdat_seen = p;
        lx->comdat_cap = cap;
    }
    lx->comdat_seen[lx->ncomdat] = xstrdup(name);
    if (!lx->comdat_seen[lx->ncomdat]) return 1;
    lx->ncomdat++;
    return 0;
}

static int place_section(Linker *lx, CoffObj *obj, CoffSection *cs) {
    if (cs->chars & 0x1000u) {
        /* COMDAT identity is the signature, not the section name alone:
         * every TU has a ".tls$" section with different variables, and
         * only the first defined global in the section distinguishes
         * them. Deduping by name alone threw arena_alloc's TLS variables
         * out of the template (measured: worker alloc reads perf's
         * variable at offset 0 and crashes). */
        size_t seci = (size_t)(cs - obj->secs);
        const char *sig = "";
        for (size_t i = 0; i < obj->nsyms; i++) {
            CoffSymbol *sym = &obj->syms[i];
            if (!sym->is_aux && sym->section == (int16_t)(seci + 1) &&
                sym->section > 0 && strcmp(sym->name, cs->name) != 0) {
                sig = sym->name;
                break;
            }
        }
        char key[192];
        snprintf(key, sizeof key, "%s|%s", cs->name, sig);
        if (comdat_already_seen(lx, key)) {
            cs->group = -1; /* discarded COMDAT copy; the first one is placed */
            return 1;
        }
    }
    int g = classify_section(lx, cs);
    if (g == -2) return 0;
    cs->group = g;
    if (g < 0) return 1;
    uint32_t eff = cs->rawsize > cs->vsize ? cs->rawsize : cs->vsize;
    size_t align = cs->align ? cs->align : 1;
    if (g == GRP_CTOR) {
        /* Placed later, sorted by name into the synthesized lists. */
        if (lx->nctor == lx->ctor_cap) {
            size_t cap = lx->ctor_cap ? lx->ctor_cap * 2 : 16;
            CoffSection **sp = (CoffSection **)realloc(lx->ctor_secs, cap * sizeof(CoffSection *));
            CoffObj **op = (CoffObj **)realloc(lx->ctor_objs, cap * sizeof(CoffObj *));
            if (!sp || !op) return link_fail(lx, "out of memory");
            lx->ctor_secs = sp;
            lx->ctor_objs = op;
            lx->ctor_cap = cap;
        }
        lx->ctor_secs[lx->nctor] = cs;
        lx->ctor_objs[lx->nctor] = obj;
        lx->nctor++;
        return 1;
    }
    if (g == GRP_BSS || g == GRP_TLSZ) {
        size_t off = (size_t)align_up(lx->groups[g].len, align);
        cs->group_off = off;
        lx->groups[g].len = off + eff;
        return 1;
    }
    size_t off;
    if (!buf_align(&lx->groups[g], align, &off)) return link_fail(lx, "out of memory");
    cs->group_off = off;
    size_t have = cs->rawsize < eff ? cs->rawsize : eff;
    if (have && cs->raw) {
        if (!buf_put(&lx->groups[g], cs->raw, have)) return link_fail(lx, "out of memory");
    } else if (have) {
        char msg[256];
        snprintf(msg, sizeof msg, "%s section %s has no contents", obj->label, cs->name);
        return link_fail(lx, msg);
    }
    if (eff > have && !buf_zeros(&lx->groups[g], eff - have)) return link_fail(lx, "out of memory");
    if (g == GRP_TLS) lx->tls_needed = 1;
    if (g == GRP_TLSZ) lx->tls_needed = 1;
    return 1;
}

static int collect_included(Linker *lx) {
    /* lx->included was built in registration order by register_object. */
    (void)lx;
    return 1;
}

static int place_ctor_kind(Linker *lx, int kind) {
    Buf *rd = &lx->groups[GRP_RDATA];
    for (size_t i = 0; i < lx->nctor; i++) {
        CoffSection *cs = lx->ctor_secs[i];
        if (cs->ctor_kind != kind) continue;
        uint32_t eff = cs->rawsize > cs->vsize ? cs->rawsize : cs->vsize;
        size_t o2;
        if (!buf_align(rd, 8, &o2)) return link_fail(lx, "out of memory");
        cs->group_off = o2;
        if (!lx->have_tls_callbacks && starts_with(cs->name, ".CRT$XLC")) {
            lx->tls_callbacks_off = o2;
            lx->have_tls_callbacks = 1;
        }
        size_t have = cs->rawsize < eff ? cs->rawsize : eff;
        if (have && cs->raw) {
            if (!buf_put(rd, cs->raw, have)) return link_fail(lx, "out of memory");
        } else if (have) {
            return link_failf(lx, "ctor section %s has no contents", cs->name);
        }
        if (eff > have && !buf_zeros(rd, eff - have)) return link_fail(lx, "out of memory");
    }
    return 1;
}

/* Synthesize the __CTOR_LIST__/__DTOR_LIST__ arrays into .rdata with the
 * ld script layout: -1, the sorted .ctors.* sections, 0, then -1, the
 * sorted .dtors.* sections, 0, then the .CRT$XC/XI/XL/XP/XT/XD groups in
 * that order, each name-sorted. Plus one zero qword for the empty
 * pseudo-reloc list. Their relocations apply with the rest. */
static int emit_ctor_lists(Linker *lx) {
    if (!lx->crt_mode && lx->nctor == 0) return 1;
    for (size_t i = 1; i < lx->nctor; i++) {
        CoffSection *cs = lx->ctor_secs[i];
        CoffObj *ob = lx->ctor_objs[i];
        size_t j = i;
        while (j > 0 && (lx->ctor_secs[j - 1]->ctor_kind > cs->ctor_kind ||
                         (lx->ctor_secs[j - 1]->ctor_kind == cs->ctor_kind &&
                          strcmp(lx->ctor_secs[j - 1]->name, cs->name) > 0))) {
            lx->ctor_secs[j] = lx->ctor_secs[j - 1];
            lx->ctor_objs[j] = lx->ctor_objs[j - 1];
            j--;
        }
        lx->ctor_secs[j] = cs;
        lx->ctor_objs[j] = ob;
    }
    Buf *rd = &lx->groups[GRP_RDATA];
    uint8_t neg1[8];
    uint8_t zero[8] = {0};
    size_t off;
    memset(neg1, 0xFF, sizeof neg1);
    if (!buf_align(rd, 8, &off)) return link_fail(lx, "out of memory");
    lx->ctor_list_off = off;
    if (!buf_put(rd, neg1, 8)) return link_fail(lx, "out of memory");
    if (!place_ctor_kind(lx, 0)) return 0;
    if (!buf_put(rd, zero, 8)) return link_fail(lx, "out of memory");
    if (!buf_align(rd, 8, &off)) return link_fail(lx, "out of memory");
    lx->dtor_list_off = off;
    if (!buf_put(rd, neg1, 8)) return link_fail(lx, "out of memory");
    if (!place_ctor_kind(lx, 1)) return 0;
    if (!buf_put(rd, zero, 8)) return link_fail(lx, "out of memory");
    for (int kind = 2; kind <= 7; kind++)
        if (!place_ctor_kind(lx, kind)) return 0;
    if (!buf_align(rd, 8, &off)) return link_fail(lx, "out of memory");
    lx->pseudo_list_off = off;
    if (!buf_put(rd, zero, 8)) return link_fail(lx, "out of memory");
    return 1;
}

static int merge_sections(Linker *lx) {
    /* _tls_index lives in .data even when no template section was pulled:
     * the loader only writes it when a TLS directory exists, and the
     * directory is emitted exactly when tls_needed ends up set. */
    int wants_tls_index = 0;
    for (size_t i = 0; i < lx->ngsyms; i++)
        if (lx->gsyms[i].kind == GS_TLS_INDEX) wants_tls_index = 1;
    if (wants_tls_index) {
        size_t off;
        if (!buf_align(&lx->groups[GRP_DATA], 4, &off)) return link_fail(lx, "out of memory");
        if (!buf_zeros(&lx->groups[GRP_DATA], 4)) return link_fail(lx, "out of memory");
        lx->tls_index_off = off;
        lx->tls_index_placed = 1;
    }
    for (size_t oi = 0; oi < lx->ninc; oi++) {
        CoffObj *o = lx->included[oi];
        for (size_t si = 0; si < o->nsec; si++)
            if (!place_section(lx, o, &o->secs[si])) return 0;
    }
    if (!emit_ctor_lists(lx)) return 0;
    /* Common symbols allocate at the end of .bss, 8-byte aligned. */
    for (size_t i = 0; i < lx->ngsyms; i++) {
        GSym *g = &lx->gsyms[i];
        if (g->kind != GS_COMMON) continue;
        size_t off = (size_t)align_up(lx->groups[GRP_BSS].len, 8);
        g->common_off = off;
        lx->groups[GRP_BSS].len = off + (size_t)g->common_size;
    }
    if (lx->groups[GRP_TLS].len || lx->groups[GRP_TLSZ].len) lx->tls_needed = 1;
    if (lx->tls_needed && !lx->tls_index_placed) {
        size_t off;
        if (!buf_align(&lx->groups[GRP_DATA], 4, &off)) return link_fail(lx, "out of memory");
        if (!buf_zeros(&lx->groups[GRP_DATA], 4)) return link_fail(lx, "out of memory");
        lx->tls_index_off = off;
        lx->tls_index_placed = 1;
    }
    return 1;
}

/* Mark every import record a relocation actually references, and append
 * a jmp-indirect thunk for each record referenced by its plain name. */
static int scan_thunks(Linker *lx) {
    static const uint8_t thunk[6] = {0xFF, 0x25, 0x00, 0x00, 0x00, 0x00};
    for (size_t oi = 0; oi < lx->ninc; oi++) {
        CoffObj *o = lx->included[oi];
        for (size_t si = 0; si < o->nsec; si++) {
            CoffSection *cs = &o->secs[si];
            if (!cs->nreloc || cs->group < 0) continue;
            for (uint32_t ri = 0; ri < cs->nreloc; ri++) {
                const uint8_t *r = cs->relocs + (size_t)ri * 10;
                uint32_t symidx = rd32(r + 4);
                if (symidx >= o->nsyms) return link_fail(lx, "relocation symbol out of range");
                CoffSymbol *sym = &o->syms[symidx];
                if (sym->is_aux || sym->section != 0 || sym->storage != 2) continue;
                int64_t gi;
                if (!strmap_get(&lx->gsym_index, sym->name, &gi)) continue;
                GSym *g = &lx->gsyms[gi];
                if (g->kind == GS_IMPORT_IAT) {
                    lx->imports[g->import_idx].used = 1;
                } else if (g->kind == GS_IMPORT_THUNK) {
                    ImportRec *rec = &lx->imports[g->import_idx];
                    rec->used = 1;
                    if (!rec->thunk_needed) {
                        rec->thunk_needed = 1;
                        rec->thunk_off = lx->groups[GRP_TEXT].len;
                        if (!buf_put(&lx->groups[GRP_TEXT], thunk, sizeof thunk))
                            return link_fail(lx, "out of memory");
                    }
                }
            }
        }
    }
    return 1;
}

/* ------------------------------------------------------------------ */
/* Layout, relocations, imports, PE emission                           */
/* ------------------------------------------------------------------ */

#define PE_IMAGE_BASE 0x140000000ULL

static uint64_t group_va(const Linker *lx, int g) {
    return PE_IMAGE_BASE + lx->group_rva[g];
}

static uint64_t section_va(const Linker *lx, const CoffObj *o, size_t seci) {
    const CoffSection *cs = &o->secs[seci];
    if (cs->group == GRP_TLSZ)
        return group_va(lx, GRP_TLS) + lx->groups[GRP_TLS].len + cs->group_off;
    if (cs->group == GRP_CTOR)
        return group_va(lx, GRP_RDATA) + cs->group_off;
    return group_va(lx, cs->group) + cs->group_off;
}

/* VA of a section, following a discarded COMDAT copy to the placed one
 * with the same name. Registration order makes the first definition the
 * placed one; this is the belt for any path that still lands here. */
static uint64_t placed_section_va(const Linker *lx, const CoffObj *o, size_t seci) {
    const CoffSection *cs = &o->secs[seci];
    if (cs->group >= 0) return section_va(lx, o, seci);
    for (size_t i = 0; i < lx->ninc; i++) {
        CoffObj *other = lx->included[i];
        for (size_t s = 0; s < other->nsec; s++)
            if (other->secs[s].group >= 0 && strcmp(other->secs[s].name, cs->name) == 0)
                return section_va(lx, other, s);
    }
    return PE_IMAGE_BASE;
}

static int gsym_find(const Linker *lx, const char *name) {
    int64_t idx;
    if (!strmap_get(&lx->gsym_index, name, &idx)) return -1;
    return (int)idx;
}

static int sym_va(Linker *lx, CoffObj *obj, int symidx, uint64_t *va, uint64_t *secbase) {
    if (symidx < 0 || (size_t)symidx >= obj->nsyms) return link_fail(lx, "relocation symbol out of range");
    CoffSymbol *sym = &obj->syms[symidx];
    if (sym->is_aux) return link_fail(lx, "relocation against an auxiliary symbol");
    *secbase = 0;
    if (sym->section > 0 && sym->storage != 2) {
        /* Local definition: this object's own section (placed_section_va
         * follows a discarded COMDAT copy to the placed one). SECREL is
         * section-relative to the OUTPUT section, so secbase is the
         * output group's base, not the input section's. */
        CoffSection *cs = &obj->secs[sym->section - 1];
        int eg = cs->group == GRP_CTOR ? GRP_RDATA : cs->group;
        int eg2 = eg == GRP_TLSZ ? GRP_TLS : eg;
        *secbase = group_va(lx, eg2);
        *va = placed_section_va(lx, obj, (size_t)sym->section - 1) + sym->value;
        return 1;
    }
    /* External definitions resolve through the global table so a COMDAT
     * copy discarded at merge still lands on the first definition. */
    if (sym->section == -1) {
        *va = sym->value;
        *secbase = *va;
        return 1;
    }
    int gi = gsym_find(lx, sym->name);
    if (gi < 0) return link_failf(lx, "relocation against unknown symbol %s", sym->name);
    GSym *g = &lx->gsyms[gi];
    switch (g->kind) {
    case GS_DEFINED: {
        CoffSymbol *ds = &g->obj->syms[g->symidx];
        {
            CoffSection *cs = &g->obj->secs[ds->section - 1];
            int eg = cs->group == GRP_CTOR ? GRP_RDATA : cs->group;
            int eg2 = eg == GRP_TLSZ ? GRP_TLS : eg;
            *secbase = group_va(lx, eg2);
        }
        *va = placed_section_va(lx, g->obj, (size_t)ds->section - 1) + ds->value;
        return 1;
    }
    case GS_COMMON:
        *va = group_va(lx, GRP_BSS) + g->common_off;
        *secbase = *va;
        return 1;
    case GS_IMPORT_IAT:
        *va = lx->imports[g->import_idx].iat_va;
        *secbase = *va;
        return 1;
    case GS_IMPORT_THUNK: {
        ImportRec *rec = &lx->imports[g->import_idx];
        *va = group_va(lx, GRP_TEXT) + rec->thunk_off;
        *secbase = *va;
        return 1;
    }
    case GS_TLS_INDEX:
        *va = group_va(lx, GRP_DATA) + lx->tls_index_off;
        *secbase = *va;
        return 1;
    case GS_CTOR_LIST:
        *va = group_va(lx, GRP_RDATA) + lx->ctor_list_off;
        *secbase = *va;
        return 1;
    case GS_DTOR_LIST:
        *va = group_va(lx, GRP_RDATA) + lx->dtor_list_off;
        *secbase = *va;
        return 1;
    case GS_PSEUDO_LIST:
        *va = group_va(lx, GRP_RDATA) + lx->pseudo_list_off;
        *secbase = *va;
        return 1;
    case GS_TLS_START:
        *va = group_va(lx, GRP_TLS);
        *secbase = *va;
        return 1;
    case GS_TLS_END:
        *va = group_va(lx, GRP_TLS) + lx->groups[GRP_TLS].len + lx->groups[GRP_TLSZ].len;
        *secbase = *va;
        return 1;
    case GS_IMAGEBASE:
        *va = PE_IMAGE_BASE;
        *secbase = *va;
        return 1;
    default:
        return link_failf(lx, "unresolved symbol %s", sym->name);
    }
}

static int note_site(Linker *lx, uint32_t rva) {
    if (lx->nreloc_sites == lx->reloc_cap) {
        size_t cap = lx->reloc_cap ? lx->reloc_cap * 2 : 256;
        uint32_t *p = (uint32_t *)realloc(lx->reloc_sites, cap * sizeof(uint32_t));
        if (!p) return link_fail(lx, "out of memory");
        lx->reloc_sites = p;
        lx->reloc_cap = cap;
    }
    lx->reloc_sites[lx->nreloc_sites++] = rva;
    return 1;
}

static int apply_relocations(Linker *lx) {
    for (size_t oi = 0; oi < lx->ninc; oi++) {
        CoffObj *o = lx->included[oi];
        for (size_t si = 0; si < o->nsec; si++) {
            CoffSection *cs = &o->secs[si];
            if (!cs->nreloc || cs->group < 0) continue;
            if (cs->group == GRP_BSS || cs->group == GRP_TLSZ) {
                char msg[256];
                snprintf(msg, sizeof msg, "relocation into zero-filled section %s of %s", cs->name, o->label);
                return link_fail(lx, msg);
            }
            int eg = cs->group == GRP_CTOR ? GRP_RDATA : cs->group;
            Buf *buf = &lx->groups[eg];
            for (uint32_t ri = 0; ri < cs->nreloc; ri++) {
                const uint8_t *r = cs->relocs + (size_t)ri * 10;
                uint32_t off = rd32(r);
                uint32_t symidx = rd32(r + 4);
                uint16_t type = rd16(r + 8);
                uint64_t loc_off = cs->group_off + off;
                uint64_t va, secbase;
                if (!sym_va(lx, o, (int)symidx, &va, &secbase)) return 0;
                uint64_t p = group_va(lx, eg) + loc_off;
                switch (type) {
                case 0x0001: /* ADDR64 */
                    if (loc_off + 8 > buf->len) return link_fail(lx, "relocation out of bounds");
                    wr64(buf->data + loc_off, va + rd64(buf->data + loc_off));
                    if (!note_site(lx, (uint32_t)(p - PE_IMAGE_BASE))) return 0;
                    break;
                case 0x0003: /* ADDR32NB */
                    if (loc_off + 4 > buf->len) return link_fail(lx, "relocation out of bounds");
                    wr32(buf->data + loc_off, (uint32_t)(va - PE_IMAGE_BASE) + rd32(buf->data + loc_off));
                    break;
                case 0x0004: { /* REL32: displacement is next-instruction
                                  relative; the stored addend does not carry
                                  the -4 (measured on R6 and GCC objects). */
                    if (loc_off + 4 > buf->len) return link_fail(lx, "relocation out of bounds");
                    int64_t diff = (int64_t)va + (int64_t)(int32_t)rd32(buf->data + loc_off) - (int64_t)p - 4;
                    if (diff < INT32_MIN || diff > INT32_MAX)
                        return link_fail(lx, "REL32 relocation overflow");
                    wr32(buf->data + loc_off, (uint32_t)(int32_t)diff);
                    break;
                }
                case 0x000B: /* SECREL */
                    if (loc_off + 4 > buf->len) return link_fail(lx, "relocation out of bounds");
                    wr32(buf->data + loc_off, (uint32_t)(va - secbase) + rd32(buf->data + loc_off));
                    break;
                default: {
                    char msg[256];
                    snprintf(msg, sizeof msg, "unsupported relocation type %u in %s", type, o->label);
                    return link_fail(lx, msg);
                }
                }
            }
        }
    }
    /* Thunk displacements now that both ends have addresses. */
    for (size_t i = 0; i < lx->nimports; i++) {
        ImportRec *rec = &lx->imports[i];
        if (!rec->used || !rec->thunk_needed) continue;
        uint64_t thunk_va = group_va(lx, GRP_TEXT) + rec->thunk_off;
        int64_t disp = (int64_t)rec->iat_va - (int64_t)(thunk_va + 6);
        wr32(lx->groups[GRP_TEXT].data + rec->thunk_off + 2, (uint32_t)(int32_t)disp);
    }
    return 1;
}

static int cmp_u32(const void *a, const void *b) {
    uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;
    return x < y ? -1 : x > y;
}

static int build_reloc_section(Linker *lx, Buf *out) {
    if (lx->nreloc_sites == 0) return 1;
    qsort(lx->reloc_sites, lx->nreloc_sites, sizeof(uint32_t), cmp_u32);
    size_t i = 0;
    while (i < lx->nreloc_sites) {
        uint32_t page = lx->reloc_sites[i] & ~0xFFFu;
        size_t j = i;
        while (j < lx->nreloc_sites && (lx->reloc_sites[j] & ~0xFFFu) == page) j++;
        size_t entries = j - i;
        size_t block = 8 + entries * 2;
        if (block & 2u) block += 2;
        Buf tmp = {0, 0, 0};
        uint8_t hdr[8];
        wr32(hdr, page);
        wr32(hdr + 4, (uint32_t)block);
        if (!buf_put(&tmp, hdr, 8)) return link_fail(lx, "out of memory");
        for (size_t k = i; k < j; k++) {
            uint8_t e[2];
            wr16(e, (uint16_t)((10u << 12) | (lx->reloc_sites[k] & 0xFFFu)));
            if (!buf_put(&tmp, e, 2)) return link_fail(lx, "out of memory");
        }
        if (block > 8 + entries * 2) {
            uint8_t pad[2] = {0, 0};
            if (!buf_put(&tmp, pad, 2)) return link_fail(lx, "out of memory");
        }
        int ok = buf_put(out, tmp.data, tmp.len);
        free(tmp.data);
        if (!ok) return link_fail(lx, "out of memory");
        i = j;
    }
    return 1;
}

/* Lay out the import directory inside the idata buffer and return its
 * size. Offsets are recorded; contents are filled after RVAs exist. */
static size_t idata_layout(Linker *lx, uint64_t **dll_ilt, uint64_t **dll_iat,
                           uint64_t **dll_name, int *dll_used) {
    size_t nused = 0;
    for (size_t d = 0; d < lx->ndlls; d++) {
        dll_used[d] = 0;
        for (size_t i = 0; i < lx->nimports; i++)
            if (lx->imports[i].used && lx->imports[i].dll == (int)d) { dll_used[d] = 1; break; }
        if (dll_used[d]) nused++;
    }
    size_t cur = (nused + 1) * 20;
    for (size_t d = 0; d < lx->ndlls; d++) {
        if (!dll_used[d]) continue;
        size_t cnt = 0;
        for (size_t i = 0; i < lx->nimports; i++)
            if (lx->imports[i].used && lx->imports[i].dll == (int)d) cnt++;
        dll_ilt[d] = (uint64_t *)(uintptr_t)cur;
        cur += (cnt + 1) * 8;
        dll_iat[d] = (uint64_t *)(uintptr_t)cur;
        cur += (cnt + 1) * 8;
        cur = (size_t)align_up(cur, 2);
        dll_name[d] = (uint64_t *)(uintptr_t)cur;
        cur += strlen(lx->dlls[d]) + 1;
        cur = (size_t)align_up(cur, 2);
        size_t slot = 0;
        for (size_t i = 0; i < lx->nimports; i++) {
            ImportRec *rec = &lx->imports[i];
            if (!rec->used || rec->dll != (int)d) continue;
            rec->iat_off = (uint64_t)(uintptr_t)dll_iat[d] + slot * 8;
            rec->hintname_off = cur;
            cur += 2 + strlen(rec->impname) + 1;
            cur = (size_t)align_up(cur, 2);
            slot++;
        }
    }
    return cur;
}

static int idata_fill(Linker *lx, uint64_t **dll_ilt, uint64_t **dll_iat,
                      uint64_t **dll_name, int *dll_used) {
    size_t desc = 0;
    for (size_t d = 0; d < lx->ndlls; d++) {
        if (!dll_used[d]) continue;
        uint64_t ilt = (uint64_t)(uintptr_t)dll_ilt[d];
        uint64_t iat = (uint64_t)(uintptr_t)dll_iat[d];
        uint64_t nm = (uint64_t)(uintptr_t)dll_name[d];
        wr32(lx->idata + desc + 0, (uint32_t)(lx->idata_rva + ilt));
        wr32(lx->idata + desc + 12, (uint32_t)(lx->idata_rva + nm));
        wr32(lx->idata + desc + 16, (uint32_t)(lx->idata_rva + iat));
        memcpy(lx->idata + lx->idata_rva * 0 + nm, lx->dlls[d], strlen(lx->dlls[d]) + 1);
        size_t slot = 0;
        for (size_t i = 0; i < lx->nimports; i++) {
            ImportRec *rec = &lx->imports[i];
            if (!rec->used || rec->dll != (int)d) continue;
            uint64_t hn = lx->idata_rva + rec->hintname_off;
            wr64(lx->idata + ilt + slot * 8, hn);
            wr64(lx->idata + iat + slot * 8, hn);
            wr16(lx->idata + rec->hintname_off, 0);
            memcpy(lx->idata + rec->hintname_off + 2, rec->impname, strlen(rec->impname) + 1);
            rec->iat_va = PE_IMAGE_BASE + lx->idata_rva + rec->iat_off;
            slot++;
        }
        desc += 20;
    }
    return 1;
}

typedef struct {
    char name[9];
    uint32_t vsize;
    uint32_t rva;
    uint32_t rawsize;
    uint32_t rawptr;
    uint32_t chars;
    const uint8_t *data;
} OutSec;

static int write_file_padded(FILE *fp, const uint8_t *data, size_t n) {
    if (n && fwrite(data, 1, n, fp) != n) return 0;
    return 1;
}
static int write_pad_to(FILE *fp, uint64_t *pos, uint64_t target) {
    static const uint8_t zeros[512] = {0};
    while (*pos < target) {
        size_t chunk = (size_t)((target - *pos) > sizeof zeros ? sizeof zeros : target - *pos);
        if (fwrite(zeros, 1, chunk, fp) != chunk) return 0;
        *pos += chunk;
    }
    return 1;
}

static int emit_pe(Linker *lx, const char *output) {
    /* Section order mirrors what ld produced for the same inputs. */
    static const struct { int group; const char *name; uint32_t chars; } order[] = {
        {GRP_TEXT, ".text", 0x60000020u},
        {GRP_RDATA, ".rdata", 0x40000040u},
        {GRP_DATA, ".data", 0xC0000040u},
        {GRP_PDATA, ".pdata", 0x40000040u},
        {GRP_XDATA, ".xdata", 0x40000040u},
        {GRP_BSS, ".bss", 0xC0000080u},
        {-1, ".idata", 0xC0000040u},
        {GRP_TLS, ".tls", 0xC0000040u},
        {-2, ".reloc", 0x42000040u},
    };
    OutSec secs[16];
    size_t nsec = 0;
    for (size_t i = 0; i < sizeof(order) / sizeof(order[0]); i++) {
        OutSec *s = &secs[nsec];
        memset(s, 0, sizeof(*s));
        snprintf(s->name, sizeof s->name, "%s", order[i].name);
        s->chars = order[i].chars;
        if (order[i].group == -1) {
            s->vsize = (uint32_t)lx->idata_len;
            s->rva = (uint32_t)lx->idata_rva;
            s->rawsize = (uint32_t)lx->idata_len;
            s->data = lx->idata;
        } else if (order[i].group == -2) {
            s->vsize = (uint32_t)lx->reloc_buf.len;
            s->rva = (uint32_t)lx->group_rva[GRP_TLS] + 0; /* patched below */
            s->rawsize = (uint32_t)lx->reloc_buf.len;
            s->data = lx->reloc_buf.data;
            s->chars = 0x42000040u;
            s->rva = (uint32_t)lx->reloc_rva;
        } else if (order[i].group == GRP_BSS) {
            s->vsize = (uint32_t)lx->groups[GRP_BSS].len;
            s->rva = (uint32_t)lx->group_rva[GRP_BSS];
            s->rawsize = 0;
            s->data = NULL;
        } else if (order[i].group == GRP_TLS) {
            s->vsize = (uint32_t)(lx->groups[GRP_TLS].len + lx->groups[GRP_TLSZ].len);
            s->rva = (uint32_t)lx->group_rva[GRP_TLS];
            s->rawsize = (uint32_t)lx->groups[GRP_TLS].len;
            s->data = lx->groups[GRP_TLS].data;
        } else {
            s->vsize = (uint32_t)lx->groups[order[i].group].len;
            s->rva = (uint32_t)lx->group_rva[order[i].group];
            s->rawsize = s->vsize;
            s->data = lx->groups[order[i].group].data;
        }
        if (s->vsize == 0) continue;
        nsec++;
    }
    /* The .reloc RVA was stashed in tls_dir_off's low bits by layout:
     * recompute from the section list instead (records are sequential). */
    uint64_t cursor = 0x1000;
    for (size_t i = 0; i < nsec; i++) {
        if (secs[i].rva == 0) secs[i].rva = (uint32_t)cursor;
        cursor = align_up((uint64_t)secs[i].rva + secs[i].vsize, 0x1000);
    }
    uint64_t headers_len = align_up(64 + 4 + 20 + 240 + (uint64_t)nsec * 40, 0x200);
    uint64_t filepos = headers_len;
    for (size_t i = 0; i < nsec; i++) {
        if (secs[i].rawsize == 0) {
            secs[i].rawptr = 0;
            continue;
        }
        secs[i].rawptr = (uint32_t)filepos;
        filepos += align_up(secs[i].rawsize, 0x200);
    }
    uint32_t size_image = (uint32_t)align_up(cursor, 0x1000);
    uint32_t size_code = 0, size_init = 0, size_uninit = 0;
    for (size_t i = 0; i < nsec; i++) {
        if (strcmp(secs[i].name, ".text") == 0) size_code = secs[i].rawsize;
        else if (secs[i].rawsize) size_init += secs[i].rawsize;
        else size_uninit += secs[i].vsize;
    }
    uint32_t import_rva = 0, import_size = 0, exc_rva = 0, exc_size = 0;
    uint32_t reloc_rva = 0, reloc_size = 0, tls_rva_dir = 0;
    size_t ndesc_bytes = 0;
    for (size_t i = 0; i < nsec; i++) {
        if (strcmp(secs[i].name, ".idata") == 0) { import_rva = secs[i].rva; }
        if (strcmp(secs[i].name, ".pdata") == 0) { exc_rva = secs[i].rva; exc_size = secs[i].vsize; }
        if (strcmp(secs[i].name, ".reloc") == 0) { reloc_rva = secs[i].rva; reloc_size = secs[i].vsize; }
    }
    for (size_t d = 0; d < lx->ndlls; d++) {
        int used = 0;
        for (size_t i = 0; i < lx->nimports; i++)
            if (lx->imports[i].used && lx->imports[i].dll == (int)d) used = 1;
        if (used) ndesc_bytes += 20;
    }
    import_size = (uint32_t)(ndesc_bytes + 20);
    if (lx->tls_dir_emitted) tls_rva_dir = (uint32_t)(lx->group_rva[GRP_RDATA] + lx->tls_dir_off);

    uint8_t hdr[64 + 4 + 20 + 240];
    memset(hdr, 0, sizeof hdr);
    hdr[0] = 'M';
    hdr[1] = 'Z';
    wr32(hdr + 0x3C, 64);
    memcpy(hdr + 64, "PE\0\0", 4);
    uint8_t *coff = hdr + 68;
    wr16(coff + 0, 0x8664);
    wr16(coff + 2, (uint16_t)nsec);
    wr16(coff + 16, 240);
    wr16(coff + 18, 0x0022);
    uint8_t *opt = hdr + 88;
    wr16(opt + 0, 0x020B);
    wr32(opt + 4, size_code);
    wr32(opt + 8, size_init);
    wr32(opt + 12, size_uninit);
    wr32(opt + 16, (uint32_t)lx->entry_rva);
    wr32(opt + 20, secs[0].rva);
    wr64(opt + 24, PE_IMAGE_BASE);
    wr32(opt + 32, 0x1000);
    wr32(opt + 36, 0x200);
    wr16(opt + 40, 6);  /* OS major */
    wr16(opt + 42, 0);  /* OS minor */
    wr16(opt + 48, 5);  /* subsystem major (mirrors the ld image) */
    wr16(opt + 50, 2);  /* subsystem minor */
    wr32(opt + 56, size_image);
    wr32(opt + 60, (uint32_t)headers_len);
    wr16(opt + 68, 3); /* console */
    wr16(opt + 70, 0x0160u);
    wr64(opt + 72, 16777216u);
    wr64(opt + 80, 0x1000u);
    wr64(opt + 88, 0x100000u);
    wr64(opt + 96, 0x1000u);
    wr32(opt + 108, 16);
    struct { int idx; uint32_t rva; uint32_t size; } dirs[8] = {
        {1, import_rva, import_size},
        {3, exc_rva, exc_size},
        {5, reloc_rva, reloc_size},
        {9, tls_rva_dir, tls_rva_dir ? 40u : 0u},
        {0, 0, 0}, {0, 0, 0}, {0, 0, 0}, {0, 0, 0},
    };
    for (int i = 0; dirs[i].idx; i++) {
        wr32(opt + 112 + dirs[i].idx * 8, dirs[i].rva);
        wr32(opt + 112 + dirs[i].idx * 8 + 4, dirs[i].size);
    }
    FILE *fp = fopen(output, "wb");
    if (!fp) return link_failf(lx, "cannot create %s", output);
    uint64_t pos = 0;
    int ok = write_file_padded(fp, hdr, 88 + 240);
    pos += 88 + 240;
    if (ok) {
        for (size_t i = 0; i < nsec && ok; i++) {
            uint8_t sh[40];
            memset(sh, 0, sizeof sh);
            memcpy(sh, secs[i].name, strlen(secs[i].name));
            wr32(sh + 8, secs[i].vsize);
            wr32(sh + 12, secs[i].rva);
            wr32(sh + 16, secs[i].rawsize);
            wr32(sh + 20, secs[i].rawptr);
            wr32(sh + 36, secs[i].chars);
            ok = write_file_padded(fp, sh, 40);
            pos += 40;
        }
    }
    if (ok) ok = write_pad_to(fp, &pos, headers_len);
    for (size_t i = 0; i < nsec && ok; i++) {
        if (secs[i].rawsize == 0) continue;
        ok = write_pad_to(fp, &pos, secs[i].rawptr);
        if (ok) ok = write_file_padded(fp, secs[i].data, secs[i].rawsize);
        pos += secs[i].rawsize;
    }
    if (fclose(fp) != 0) ok = 0;
    if (!ok) {
        remove(output);
        return link_fail(lx, "failed writing the executable");
    }
    return 1;
}

static int layout_and_link(Linker *lx, const char *output) {
    /* Both modes emit the TLS directory ld would: the loader calls the
     * .CRT$XLC callbacks per thread (reason 1 at load, 2 per new thread),
     * which is what initializes per-thread storage in worker threads.
     * Without it the first allocation on a worker thread crashes. */
    lx->tls_dir_emitted = lx->tls_needed;
    if (lx->tls_dir_emitted) {
        size_t off;
        if (!buf_align(&lx->groups[GRP_RDATA], 8, &off)) return link_fail(lx, "out of memory");
        lx->tls_dir_off = off;
        if (!buf_zeros(&lx->groups[GRP_RDATA], 40)) return link_fail(lx, "out of memory");
    }
    uint64_t **dll_ilt = (uint64_t **)calloc(lx->ndlls ? lx->ndlls : 1, sizeof(uint64_t *));
    uint64_t **dll_iat = (uint64_t **)calloc(lx->ndlls ? lx->ndlls : 1, sizeof(uint64_t *));
    uint64_t **dll_name = (uint64_t **)calloc(lx->ndlls ? lx->ndlls : 1, sizeof(uint64_t *));
    int *dll_used = (int *)calloc(lx->ndlls ? lx->ndlls : 1, sizeof(int));
    if (!dll_ilt || !dll_iat || !dll_name || !dll_used) {
        free(dll_ilt); free(dll_iat); free(dll_name); free(dll_used);
        return link_fail(lx, "out of memory");
    }
    lx->idata_len = idata_layout(lx, dll_ilt, dll_iat, dll_name, dll_used);
    lx->idata = (uint8_t *)calloc(lx->idata_len ? lx->idata_len : 1, 1);
    if (!lx->idata) {
        free(dll_ilt); free(dll_iat); free(dll_name); free(dll_used);
        return link_fail(lx, "out of memory");
    }
    static const int order[] = {GRP_TEXT, GRP_RDATA, GRP_DATA, GRP_PDATA, GRP_XDATA, GRP_BSS, -1, GRP_TLS};
    uint64_t cursor = 0x1000;
    for (size_t i = 0; i < sizeof(order) / sizeof(order[0]); i++) {
        int g = order[i];
        uint64_t size;
        if (g < 0) {
            size = lx->idata_len;
            if (size) {
                lx->idata_rva = cursor;
                cursor = align_up(cursor + size, 0x1000);
            }
            continue;
        }
        if (g == GRP_TLS)
            size = lx->groups[GRP_TLS].len + lx->groups[GRP_TLSZ].len;
        else
            size = lx->groups[g].len;
        if (size == 0) {
            lx->group_rva[g] = 0;
            continue;
        }
        lx->group_rva[g] = cursor;
        cursor = align_up(cursor + size, 0x1000);
    }
    for (size_t i = 0; i < lx->nimports; i++)
        if (lx->imports[i].used)
            lx->imports[i].iat_va = PE_IMAGE_BASE + lx->idata_rva + lx->imports[i].iat_off;
    if (!idata_fill(lx, dll_ilt, dll_iat, dll_name, dll_used)) {
        free(dll_ilt); free(dll_iat); free(dll_name); free(dll_used);
        return 0;
    }
    free(dll_ilt); free(dll_iat); free(dll_name); free(dll_used);
    if (!apply_relocations(lx)) return 0;
    if (lx->tls_dir_emitted) {
        /* The TLS directory carries absolute addresses; a rebased image
         * needs DIR64 entries for its four address fields. */
        uint32_t td = (uint32_t)(lx->group_rva[GRP_RDATA] + lx->tls_dir_off);
        if (!note_site(lx, td) || !note_site(lx, td + 8) || !note_site(lx, td + 16) ||
            !note_site(lx, td + 24)) return 0;
    }
    if (!build_reloc_section(lx, &lx->reloc_buf)) return 0;
    if (lx->reloc_buf.len) {
        lx->reloc_rva = align_up(cursor, 0x1000);
        cursor = lx->reloc_rva + align_up(lx->reloc_buf.len, 0x1000);
    }
    (void)cursor;
    if (lx->tls_dir_emitted) {
        uint8_t *td = lx->groups[GRP_RDATA].data + lx->tls_dir_off;
        uint64_t tls_va = group_va(lx, GRP_TLS);
        uint64_t index_va = group_va(lx, GRP_DATA) + lx->tls_index_off;
        int gi = gsym_find(lx, "_tls_index");
        if (gi >= 0 && lx->gsyms[gi].kind == GS_DEFINED) {
            GSym *g = &lx->gsyms[gi];
            CoffSymbol *ds = &g->obj->syms[g->symidx];
            index_va = placed_section_va(lx, g->obj, (size_t)ds->section - 1) + ds->value;
        }
        wr64(td + 0, tls_va);
        wr64(td + 8, tls_va + lx->groups[GRP_TLS].len);
        wr64(td + 16, index_va);
        wr64(td + 24, lx->have_tls_callbacks
                          ? group_va(lx, GRP_RDATA) + lx->tls_callbacks_off
                          : 0);
        wr32(td + 32, (uint32_t)lx->groups[GRP_TLSZ].len);
        wr32(td + 36, 0);
    }
    {
        const char *entry_name = lx->entry_symbol ? lx->entry_symbol : "orbit_start";
        int gi = gsym_find(lx, entry_name);
        if (gi < 0 || lx->gsyms[gi].kind != GS_DEFINED) {
            char msg[256];
            snprintf(msg, sizeof msg, "entry symbol %s is not defined", entry_name);
            return link_fail(lx, msg);
        }
        GSym *g = &lx->gsyms[gi];
        CoffSymbol *ds = &g->obj->syms[g->symidx];
        lx->entry_rva = placed_section_va(lx, g->obj, (size_t)ds->section - 1) + ds->value - PE_IMAGE_BASE;
    }
    return emit_pe(lx, output);
}

static int load_exports(Linker *lx, const char *path) {
    FILE *fp = fopen(path, "rb");
    if (!fp) return link_failf(lx, "cannot open %s", path);
    if (fseek(fp, 0, SEEK_END) != 0) { fclose(fp); return link_fail(lx, "cannot size msvcrt.dll"); }
    long end = ftell(fp);
    if (end < 0 || fseek(fp, 0, SEEK_SET) != 0) { fclose(fp); return link_fail(lx, "cannot size msvcrt.dll"); }
    lx->export_buf = (uint8_t *)malloc((size_t)end ? (size_t)end : 1);
    if (!lx->export_buf) { fclose(fp); return link_fail(lx, "out of memory"); }
    size_t len = fread(lx->export_buf, 1, (size_t)end, fp);
    fclose(fp);
    const uint8_t *b = lx->export_buf;
    if (len < 64 + 24) return link_fail(lx, "msvcrt.dll is not a PE image");
    uint32_t pe = rd32(b + 0x3C);
    if ((uint64_t)pe + 24 > len || memcmp(b + pe, "PE\0\0", 4) != 0)
        return link_fail(lx, "msvcrt.dll is not a PE image");
    uint16_t nsec = rd16(b + pe + 6);
    uint16_t optsize = rd16(b + pe + 20);
    const uint8_t *opt = b + pe + 24;
    const uint8_t *sectab = opt + optsize;
    if ((uint64_t)pe + 24 + optsize > len) return link_fail(lx, "msvcrt.dll header truncated");
    uint32_t exp_rva = rd32(opt + 112);
    if (!exp_rva) return link_fail(lx, "msvcrt.dll exports nothing");
    /* RVA -> file offset through this image's own section table. */
    uint64_t secoff = 0;
    int found = 0;
    for (uint16_t i = 0; i < nsec; i++) {
        const uint8_t *s = sectab + (size_t)i * 40;
        if (s + 40 > b + len) break;
        uint32_t va = rd32(s + 12);
        uint32_t span = rd32(s + 8) > rd32(s + 16) ? rd32(s + 8) : rd32(s + 16);
        if (exp_rva >= va && exp_rva < va + span) {
            secoff = (uint64_t)rd32(s + 20) + (exp_rva - va);
            found = 1;
            break;
        }
    }
    if (!found || secoff + 40 > len) return link_fail(lx, "msvcrt.dll export directory unreadable");
    uint32_t nnames = rd32(b + secoff + 24);
    uint32_t names_rva = rd32(b + secoff + 32);
    uint64_t names_off = 0;
    found = 0;
    for (uint16_t i = 0; i < nsec; i++) {
        const uint8_t *s = sectab + (size_t)i * 40;
        if (s + 40 > b + len) break;
        uint32_t va = rd32(s + 12);
        uint32_t span = rd32(s + 8) > rd32(s + 16) ? rd32(s + 8) : rd32(s + 16);
        if (names_rva >= va && names_rva < va + span) {
            names_off = (uint64_t)rd32(s + 20) + (names_rva - va);
            found = 1;
            break;
        }
    }
    if (!found) return link_fail(lx, "msvcrt.dll export names unreadable");
    for (uint32_t i = 0; i < nnames; i++) {
        uint64_t slot = names_off + (uint64_t)i * 4;
        if (slot + 4 > len) break;
        uint32_t nrva = rd32(b + slot);
        uint64_t noff = 0;
        int ok = 0;
        for (uint16_t k = 0; k < nsec; k++) {
            const uint8_t *s = sectab + (size_t)k * 40;
            if (s + 40 > b + len) break;
            uint32_t va = rd32(s + 12);
            uint32_t span = rd32(s + 8) > rd32(s + 16) ? rd32(s + 8) : rd32(s + 16);
            if (nrva >= va && nrva < va + span) {
                noff = (uint64_t)rd32(s + 20) + (nrva - va);
                ok = 1;
                break;
            }
        }
        if (!ok || noff >= len) continue;
        char *nm = xstrdup((const char *)b + noff);
        if (nm) strmap_put(&lx->export_index, nm, 1, 0);
    }
    return 1;
}

static void linker_free(Linker *lx) {
    for (size_t pi = 0; pi < lx->nprovs; pi++) {
        Provider *pr = &lx->provs[pi];
        for (size_t mi = 0; mi < pr->nmembers; mi++) coff_free(pr->members[mi].obj);
        free(pr->members);
        arch_free(&pr->arch);
        free(pr->path);
    }
    free(lx->provs);
    coff_free(lx->main_obj);
    free(lx->included);
    for (size_t i = 0; i < lx->ncomdat; i++) free(lx->comdat_seen[i]);
    free(lx->comdat_seen);
    free(lx->ctor_secs);
    free(lx->ctor_objs);
    for (size_t i = 0; i < lx->ngsyms; i++) free(lx->gsyms[i].name);
    free(lx->gsyms);
    for (size_t i = 0; i < lx->nimports; i++) free(lx->imports[i].impname);
    free(lx->imports);
    for (size_t i = 0; i < lx->ndlls; i++) free(lx->dlls[i]);
    free(lx->dlls);
    for (int g = 0; g < GRP_COUNT; g++) free(lx->groups[g].data);
    free(lx->idata);
    free(lx->reloc_buf.data);
    free(lx->reloc_sites);
    free(lx->export_buf);
    free(lx->code_index.keys);
    free(lx->code_index.vals);
    free(lx->gsym_index.keys);
    free(lx->gsym_index.vals);
    free(lx->export_index.keys);
    free(lx->export_index.vals);
}

static int provider_add_opt(Linker *lx, const char *path, ProvKind kind, const char *dll) {
    if (!path || !*path) return 1;
    return provider_add(lx, path, kind, dll);
}

/* Read and parse one object file (the R6 object or a start-up object). */
static CoffObj *read_cobject(Linker *lx, const char *path) {
    FILE *fp = fopen(path, "rb");
    if (!fp) {
        link_failf(lx, "cannot open object %s", path);
        return NULL;
    }
    if (fseek(fp, 0, SEEK_END) != 0) { fclose(fp); link_fail(lx, "cannot size object"); return NULL; }
    long end = ftell(fp);
    if (end < 0 || fseek(fp, 0, SEEK_SET) != 0) { fclose(fp); link_fail(lx, "cannot size object"); return NULL; }
    uint8_t *buf = (uint8_t *)malloc((size_t)end ? (size_t)end : 1);
    if (!buf) { fclose(fp); link_fail(lx, "out of memory"); return NULL; }
    size_t got = fread(buf, 1, (size_t)end, fp);
    fclose(fp);
    char tmp[512];
    CoffObj *o = coff_parse(buf, got, path, tmp, sizeof tmp);
    if (!o) {
        free(buf);
        link_fail(lx, tmp);
        return NULL;
    }
    o->owned = buf;
    return o;
}

static int resolve_all(Linker *lx) {
    for (;;) {
        int n = resolve_pass(lx);
        if (n < 0) return 0;
        if (n == 0) return 1;
    }
}

int r6_pe_link(const char *obj_path, const char *runtime_a,
               const char *sqlite_lib, int uses_net,
               const char *libgcc_a, const char *libmingwex_a,
               const char *libmingw32_a, const char *libmsvcrt_a,
               const char *libkernel32_a, const char *libadvapi32_a,
               const char *libws2_32_a, const char *msvcrt_dll,
               const char *crt2_path, const char *crtbegin_path,
               const char *crtend_path, const char *entry_symbol,
               const char *output, char *error, size_t error_cap) {
    Linker lx;
    memset(&lx, 0, sizeof lx);
    lx.err = error;
    lx.errcap = error_cap;
    if (error_cap) error[0] = '\0';
    int ok = 0;
    if (!strmap_init(&lx.code_index, 65536) || !strmap_init(&lx.gsym_index, 65536) ||
        !strmap_init(&lx.export_index, 65536)) {
        link_fail(&lx, "out of memory");
        goto done;
    }
    /* Archive order mirrors the ld group the driver built. */
    if (!provider_add(&lx, runtime_a, PROV_CODE, NULL)) goto done;
    if (!provider_add_opt(&lx, sqlite_lib, PROV_IMPORT, "sqlite3.dll")) goto done;
    if (uses_net && !provider_add_opt(&lx, libws2_32_a, PROV_IMPORT, "WS2_32.dll")) goto done;
    if (!provider_add_opt(&lx, libmingw32_a, PROV_CODE, NULL)) goto done;
    if (!provider_add_opt(&lx, libgcc_a, PROV_CODE, NULL)) goto done;
    if (!provider_add_opt(&lx, libmingwex_a, PROV_CODE, NULL)) goto done;
    if (!provider_add_opt(&lx, libmsvcrt_a, PROV_IMPORT, "msvcrt.dll")) goto done;
    if (!provider_add_opt(&lx, libkernel32_a, PROV_IMPORT, "KERNEL32.dll")) goto done;
    if (!provider_add_opt(&lx, libadvapi32_a, PROV_IMPORT, "ADVAPI32.dll")) goto done;
    if (!build_symbol_index(&lx)) goto done;
    if (msvcrt_dll && !load_exports(&lx, msvcrt_dll)) goto done;
    lx.entry_symbol = entry_symbol;
    lx.crt_mode = crt2_path != NULL;
    if (lx.crt_mode) {
        CoffObj *crt2 = read_cobject(&lx, crt2_path);
        if (!crt2) goto done;
        if (!register_object(&lx, crt2)) goto done;
        CoffObj *crtbegin = read_cobject(&lx, crtbegin_path);
        if (!crtbegin) goto done;
        if (!register_object(&lx, crtbegin)) goto done;
    }
    lx.main_obj = read_cobject(&lx, obj_path);
    if (!lx.main_obj) goto done;
    if (!register_object(&lx, lx.main_obj)) goto done;
    if (!resolve_all(&lx)) goto done;
    if (lx.crt_mode) {
        CoffObj *crtend = read_cobject(&lx, crtend_path);
        if (!crtend) goto done;
        if (!register_object(&lx, crtend)) goto done;
        if (!resolve_all(&lx)) goto done;
    }
    for (size_t i = 0; i < lx.ngsyms; i++) {
        GSym *g = &lx.gsyms[i];
        if (g->kind == GS_UNDEF && !g->weak_undef) {
            link_failf(&lx, "unresolved symbol %s", g->name);
            goto done;
        }
    }
    if (!collect_included(&lx)) goto done;
    if (!merge_sections(&lx)) goto done;
    if (!scan_thunks(&lx)) goto done;
    if (!layout_and_link(&lx, output)) goto done;
    ok = 1;
done:
    linker_free(&lx);
    return ok;
}

