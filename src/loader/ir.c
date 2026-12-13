#include "ir.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
#include <errno.h>
#include <math.h>

static char *dupstr(const char*s){size_t n=strlen(s)+1;char*p=malloc(n);if(p)memcpy(p,s,n);return p;}

static const char *const opcode_names[R6_OP_COUNT] = {
 "nop","load_const","load_var","store_var","decl_var","add","sub","mul","div","mod","eq","ne","lt","le","gt","ge","and_op","or_op","not_op","neg","begin_block","end_block","call","ret","jump","jump_if_false","alloc","free","db_get","db_set","db_all","db_where","http_response","label","copy","arg","load_field","store_field","switch_op","type_info","list_create","list_push","list_get","list_set","list_len","list_pop","map_create","map_set","map_get","map_has","map_delete","map_keys","result_ok","result_err","result_unwrap","result_is_ok","result_unwrap_err","union_create","union_get_tag","union_get_data",
 "bit_and","bit_or","bit_xor","shl","shr","bit_not",
 "str_len","byte_load","byte_store","bytes_alloc","str_offset","bytes_copy",
 "reinterpret","mem_load","mem_store",
 "float_bits","bits_float"
};
const char *r6_opcode_name(R6Opcode op) { return op >= 0 && op < R6_OP_COUNT ? opcode_names[op] : "<invalid>"; }
/* D-M1-125: every instruction compared its opcode name against the 77 names in
 * order. The table is built once and a probe compares only names whose length
 * matches. */
static uint32_t opcode_hash(const char *s, size_t n) {
    uint32_t h = 2166136261u;
    size_t i;
    for (i = 0; i < n; ++i) {
        h ^= (unsigned char)s[i];
        h *= 16777619u;
    }
    return h;
}

static int opcode_lookup(const char *s, size_t n) {
    static int16_t slots[256];
    static uint8_t lengths[R6_OP_COUNT];
    static bool ready;
    uint32_t h;
    if (!ready) {
        int i;
        for (i = 0; i < 256; ++i) slots[i] = -1;
        for (i = 0; i < R6_OP_COUNT; ++i) {
            size_t len = strlen(opcode_names[i]);
            lengths[i] = (uint8_t)len;
            h = opcode_hash(opcode_names[i], len) & 255u;
            while (slots[h] >= 0) h = (h + 1u) & 255u;
            slots[h] = (int16_t)i;
        }
        ready = true;
    }
    if (n == 0 || n > 255) return -1;
    h = opcode_hash(s, n) & 255u;
    while (slots[h] >= 0) {
        int id = slots[h];
        if (lengths[id] == n && memcmp(opcode_names[id], s, n) == 0) return id;
        h = (h + 1u) & 255u;
    }
    return -1;
}

typedef enum { J_OBJ, J_ARR, J_STR, J_NUM, J_TRUE, J_FALSE, J_NULL } JKind;
typedef struct JNode { JKind kind; size_t line,col,slen; char *s; struct JNode **v; size_t n,cap; } JNode;
/* D-M1-64: the JSON tree is a few million small nodes, strings and arrays.
 * They come from 1 MiB chunks and go back together when the parse ends, so
 * neither the parse nor the teardown pays one malloc/free per node. */
typedef struct Chunk { struct Chunk *next; size_t used, cap; unsigned char data[]; } Chunk;
typedef struct { const char *p; size_t n,i,line,col; R6Diagnostic *d; Chunk *chunks; } Parser;
static void *arena_alloc(Parser *p,size_t n){Chunk*c=p->chunks;n=(n+15)&~(size_t)15;if(!c||c->cap-c->used<n){size_t cap=n>((size_t)1<<20)?n:((size_t)1<<20);c=malloc(sizeof*c+cap);if(!c)return NULL;c->next=p->chunks;c->used=0;c->cap=cap;p->chunks=c;}void*r=c->data+c->used;c->used+=n;return r;}
static void *arena_grow(Parser *p,const void *old,size_t used,size_t cap){void*r=arena_alloc(p,cap);if(r&&used)memcpy(r,old,used);return r;}
static void arena_free(Parser *p){while(p->chunks){Chunk*c=p->chunks;p->chunks=c->next;free(c);}}
static void fail(Parser *p,const char *code,const char *msg) { if (p->d && !p->d->code[0]) { p->d->line=p->line; p->d->column=p->col; snprintf(p->d->code,sizeof p->d->code,"%s",code); snprintf(p->d->message,sizeof p->d->message,"%s",msg); } }
static char peek(Parser *p){return p->i<p->n?p->p[p->i]:0;}
static char take(Parser *p){char c=peek(p);if(c){p->i++;if(c=='\n'){p->line++;p->col=1;}else p->col++;}return c;}
static void ws(Parser *p){while(peek(p)==' '||peek(p)=='\t'||peek(p)=='\r'||peek(p)=='\n')take(p);}
static void jfree(JNode *x){(void)x;}
static JNode *node(Parser*p,JKind k){JNode*x=arena_alloc(p,sizeof*x);if(!x){fail(p,"E_MEMORY","out of memory");return NULL;}memset(x,0,sizeof*x);x->kind=k;x->line=p->line;x->col=p->col;return x;}
static bool push(Parser*p,JNode*x,JNode*y){if(x->n==x->cap){size_t c=x->cap?x->cap*2:4;JNode**v=arena_alloc(p,c*sizeof*v);if(v&&x->n)memcpy(v,x->v,x->n*sizeof*v);if(!v){fail(p,"E_MEMORY","out of memory");return false;}x->v=v;x->cap=c;}x->v[x->n++]=y;return true;}
static int hexval(char c){if(c>='0'&&c<='9')return c-'0';if(c>='a'&&c<='f')return c-'a'+10;if(c>='A'&&c<='F')return c-'A'+10;return -1;}
static bool utf8_valid(const unsigned char*s,size_t n){for(size_t i=0;i<n;){unsigned c=s[i++];if(c<0x80)continue;unsigned need=c>=0xC2&&c<=0xDF?1:c>=0xE0&&c<=0xEF?2:c>=0xF0&&c<=0xF4?3:99;if(need==99||i+need>n)return false;unsigned first=s[i];if((c==0xE0&&first<0xA0)||(c==0xED&&first>=0xA0)||(c==0xF0&&first<0x90)||(c==0xF4&&first>=0x90))return false;for(unsigned j=0;j<need;j++)if((s[i++]&0xC0)!=0x80)return false;}return true;}
static bool append_utf8(char*out,size_t*o,unsigned cp){if(cp<=0x7f)out[(*o)++]=(char)cp;else if(cp<=0x7ff){out[(*o)++]=(char)(0xc0|(cp>>6));out[(*o)++]=(char)(0x80|(cp&63));}else if(cp<=0xffff){out[(*o)++]=(char)(0xe0|(cp>>12));out[(*o)++]=(char)(0x80|((cp>>6)&63));out[(*o)++]=(char)(0x80|(cp&63));}else if(cp<=0x10ffff){out[(*o)++]=(char)(0xf0|(cp>>18));out[(*o)++]=(char)(0x80|((cp>>12)&63));out[(*o)++]=(char)(0x80|((cp>>6)&63));out[(*o)++]=(char)(0x80|(cp&63));}else return false;return true;}
static JNode *string_node(Parser*p){JNode*x=node(p,J_STR);if(!x)return NULL;take(p);size_t cap=32,o=0;x->s=arena_alloc(p,cap);if(!x->s){jfree(x);fail(p,"E_MEMORY","out of memory");return NULL;}for(;;){{size_t k=p->i;while(k<p->n&&(unsigned char)p->p[k]>=0x20&&p->p[k]!='"'&&p->p[k]!='\\')k++;size_t run=k-p->i;if(run){if(o+run+5>=cap){while(o+run+5>=cap)cap*=2;char*q=arena_grow(p,x->s,o,cap);if(!q){fail(p,"E_MEMORY","out of memory");goto bad;}x->s=q;}memcpy(x->s+o,p->p+p->i,run);o+=run;p->i+=run;p->col+=run;}}if(!peek(p)||peek(p)=='"')break;unsigned char c=(unsigned char)take(p);if(c<0x20){fail(p,"E_JSON","control character in string");goto bad;}if(c=='\\'){char e=take(p);switch(e){case '"':case '\\':case '/':c=(unsigned char)e;break;case 'b':c='\b';break;case 'f':c='\f';break;case 'n':c='\n';break;case 'r':c='\r';break;case 't':c='\t';break;case 'u':{unsigned cp=0;for(int k=0;k<4;k++){int h=hexval(take(p));if(h<0){fail(p,"E_JSON","invalid unicode escape");goto bad;}cp=(cp<<4)|(unsigned)h;}if(cp>=0xd800&&cp<=0xdbff){if(take(p)!='\\'||take(p)!='u'){fail(p,"E_JSON","unpaired high surrogate");goto bad;}unsigned lo=0;for(int k=0;k<4;k++){int h=hexval(take(p));if(h<0){fail(p,"E_JSON","invalid low surrogate");goto bad;}lo=(lo<<4)|(unsigned)h;}if(lo<0xdc00||lo>0xdfff){fail(p,"E_JSON","invalid low surrogate");goto bad;}cp=0x10000+((cp-0xd800)<<10)+(lo-0xdc00);}else if(cp>=0xdc00&&cp<=0xdfff){fail(p,"E_JSON","unpaired low surrogate");goto bad;}if(o+4>=cap){cap*=2;char*q=arena_grow(p,x->s,o,cap);if(!q){fail(p,"E_MEMORY","out of memory");goto bad;}x->s=q;}append_utf8(x->s,&o,cp);continue;}default:fail(p,"E_JSON","invalid string escape");goto bad;}}
if(o+5>=cap){cap*=2;char*q=arena_grow(p,x->s,o,cap);if(!q){fail(p,"E_MEMORY","out of memory");goto bad;}x->s=q;}x->s[o++]=(char)c;}if(take(p)!='"'){fail(p,"E_JSON","unterminated string");goto bad;}x->s[o]=0;x->slen=o;if(!utf8_valid((unsigned char*)x->s,o)){fail(p,"E_UTF8","invalid UTF-8 string");goto bad;}return x;bad:jfree(x);return NULL;}
static JNode *value(Parser*p);
static JNode *compound(Parser*p,JKind k){char end=k==J_OBJ?'}':']';take(p);JNode*x=node(p,k);if(!x)return NULL;ws(p);if(peek(p)==end){take(p);return x;}for(;;){if(k==J_OBJ){if(peek(p)!='"'){fail(p,"E_JSON","object key must be a string");goto bad;}JNode*key=string_node(p);if(!key)goto bad;ws(p);if(take(p)!=':'){jfree(key);fail(p,"E_JSON","expected ':'");goto bad;}ws(p);JNode*v=value(p);if(!v||!push(p,x,key)||!push(p,x,v)){jfree(key);jfree(v);goto bad;}}else{JNode*v=value(p);if(!v||!push(p,x,v)){jfree(v);goto bad;}}ws(p);char c=take(p);if(c==end)return x;if(c!=','){fail(p,"E_JSON","expected ',' or closing delimiter");goto bad;}ws(p);}bad:jfree(x);return NULL;}
static JNode *value(Parser*p){ws(p);char c=peek(p);if(c=='{')return compound(p,J_OBJ);if(c=='[')return compound(p,J_ARR);if(c=='"')return string_node(p);JKind k;const char*lit;if(c=='t'){k=J_TRUE;lit="true";}else if(c=='f'){k=J_FALSE;lit="false";}else if(c=='n'){k=J_NULL;lit="null";}else if(c=='-'||(c>='0'&&c<='9')){JNode*x=node(p,J_NUM);size_t st=p->i;if(c=='-')take(p);if(peek(p)=='0'){take(p);if(peek(p)>='0'&&peek(p)<='9'){jfree(x);fail(p,"E_JSON","leading zero in number");return NULL;}}else{if(peek(p)<'1'||peek(p)>'9'){jfree(x);fail(p,"E_JSON","invalid number");return NULL;}while(peek(p)>='0'&&peek(p)<='9')take(p);}if(peek(p)=='.'){take(p);if(peek(p)<'0'||peek(p)>'9'){jfree(x);fail(p,"E_JSON","fraction requires digits");return NULL;}while(peek(p)>='0'&&peek(p)<='9')take(p);}if(peek(p)=='e'||peek(p)=='E'){take(p);if(peek(p)=='+'||peek(p)=='-')take(p);if(peek(p)<'0'||peek(p)>'9'){jfree(x);fail(p,"E_JSON","exponent requires digits");return NULL;}while(peek(p)>='0'&&peek(p)<='9')take(p);}size_t n=p->i-st;x->s=arena_alloc(p,n+1);if(!x->s){jfree(x);fail(p,"E_MEMORY","out of memory");return NULL;}memcpy(x->s,p->p+st,n);x->s[n]=0;return x;}else{fail(p,"E_JSON","unexpected token");return NULL;}size_t n=strlen(lit);for(size_t i=0;i<n;i++)if(take(p)!=lit[i]){fail(p,"E_JSON","invalid literal");return NULL;}return node(p,k);}
static bool eq(const JNode*x,const char*s){return x&&x->kind==J_STR&&x->slen==strlen(s)&&!memcmp(x->s,s,x->slen);}
static JNode *field(Parser*p,JNode*x,const char*k){if(!x||x->kind!=J_OBJ){fail(p,"E_SCHEMA","expected object");return NULL;}JNode*r=NULL;for(size_t i=0;i<x->n;i+=2)if(eq(x->v[i],k)){if(r){fail(p,"E_DUPLICATE","duplicate object key");return NULL;}r=x->v[i+1];}if(!r){char b[160];snprintf(b,sizeof b,"missing field '%s'",k);fail(p,"E_SCHEMA",b);}return r;}
/* D-M1-126: instruction and value objects were walked once for the schema and
 * again per field. One pass records each value by index. */
typedef struct {
    const char *name;
    unsigned char len;
} Key;

#define KEY(s) { s, (unsigned char)(sizeof(s) - 1) }

#define OBJ_KEYS_MAX 20

typedef struct {
    JNode *v[OBJ_KEYS_MAX];
    uint32_t present;
} ObjView;

static int key_index(const char *s, size_t n, const Key *keys, size_t count) {
    size_t i;
    for (i = 0; i < count; ++i)
        if (keys[i].len == n && keys[i].name[0] == s[0] && memcmp(keys[i].name, s, n) == 0)
            return (int)i;
    return -1;
}

static bool obj_view(Parser *p, JNode *x, const Key *keys, size_t count,
                     size_t required, ObjView *out) {
    size_t i, j;
    if (!x || x->kind != J_OBJ) {
        fail(p, "E_SCHEMA", "expected object");
        return false;
    }
    memset(out, 0, sizeof *out);
    for (i = 0; i < x->n; i += 2) {
        JNode *k = x->v[i], *v = x->v[i + 1];
        int idx = k && k->kind == J_STR ? key_index(k->s, k->slen, keys, count) : -1;
        if (idx < 0) {
            fail(p, "E_SCHEMA", "unexpected object key");
            return false;
        }
        if (out->present & (1u << idx)) {
            fail(p, "E_DUPLICATE", "duplicate object key");
            return false;
        }
        out->present |= 1u << idx;
        out->v[idx] = v;
    }
    for (j = 0; j < required; ++j) {
        if (!(out->present & (1u << j))) {
            fail(p, "E_SCHEMA", "required object key missing");
            return false;
        }
    }
    return true;
}

/* D-M1-127: the root object's view checks the schema and its two required
 * keys; the reads stay on `field`, which no other parser calls. */
enum { ROOT_IRVERSION, ROOT_MODULE, ROOT_KEY_COUNT };
static const Key root_keys[ROOT_KEY_COUNT] = { KEY("irVersion"), KEY("module") };
_Static_assert(ROOT_KEY_COUNT <= OBJ_KEYS_MAX, "root schema exceeds the view");

static bool arr(Parser*p,JNode*x){if(!x||x->kind!=J_ARR){fail(p,"E_SCHEMA","expected array");return false;}return true;}
static bool str(Parser*p,JNode*x,char**out){if(!x||x->kind!=J_STR){fail(p,"E_SCHEMA","expected string");return false;}*out=dupstr(x->s);if(!*out){fail(p,"E_MEMORY","out of memory");return false;}return true;}
/* D-M1-132: the JSON parser has already validated the number syntax, so after
 * the fraction scan the digits convert with a checked accumulate and no
 * strtoll, which rescanned the text for a general base. */
static bool number(Parser *p, JNode *x, int64_t lo, int64_t hi, int64_t *out) {
    const char *q, *s;
    uint64_t v = 0;
    bool neg = false;
    if (!x || x->kind != J_NUM) {
        fail(p, "E_SCHEMA", "expected integer");
        return false;
    }
    for (q = x->s; *q; ++q)
        if (*q == '.' || *q == 'e' || *q == 'E') {
            fail(p, "E_SCHEMA", "integer value has a fraction or exponent");
            return false;
        }
    s = x->s;
    if (*s == '-') {
        neg = true;
        ++s;
    }
    if (!*s) {
        fail(p, "E_RANGE", "integer outside allowed range");
        return false;
    }
    for (; *s; ++s) {
        unsigned d;
        if (*s < '0' || *s > '9') {
            fail(p, "E_RANGE", "integer outside allowed range");
            return false;
        }
        d = (unsigned)(*s - '0');
        if (v > (UINT64_MAX - d) / 10u) {
            fail(p, "E_RANGE", "integer outside allowed range");
            return false;
        }
        v = v * 10u + d;
    }
    if (neg) {
        if (v > (uint64_t)INT64_MAX + 1u) {
            fail(p, "E_RANGE", "integer outside allowed range");
            return false;
        }
        *out = v == (uint64_t)INT64_MAX + 1u ? INT64_MIN : -(int64_t)v;
    } else {
        if (v > (uint64_t)INT64_MAX) {
            fail(p, "E_RANGE", "integer outside allowed range");
            return false;
        }
        *out = (int64_t)v;
    }
    if (*out < lo || *out > hi) {
        fail(p, "E_RANGE", "integer outside allowed range");
        return false;
    }
    return true;
}
static bool boolean(Parser*p,JNode*x,bool*out){if(x&&x->kind==J_TRUE){*out=true;return true;}if(x&&x->kind==J_FALSE){*out=false;return true;}fail(p,"E_SCHEMA","expected boolean");return false;}
static bool float_bits(Parser*p,JNode*x,uint64_t*out){if(!x||x->kind!=J_NUM){fail(p,"E_SCHEMA","expected float value");return false;}char*end;errno=0;double v=strtod(x->s,&end);if(*end||!isfinite(v)){fail(p,"E_RANGE","float value must be finite");return false;}memcpy(out,&v,sizeof v);return true;}
enum { V_KIND, V_VALUE, V_KEY_COUNT };
static const Key value_keys[V_KEY_COUNT] = { KEY("kind"), KEY("value") };
_Static_assert(V_KEY_COUNT <= OBJ_KEYS_MAX, "value schema exceeds the view");

static bool parse_value(Parser*p,JNode*x,R6Value*out){
    static const char*const kinds[]={"Int","Float","String","Sym","Bool","Register","Label","None"};
    ObjView ov;
    JNode*k,*v;
    int found=-1;
    if(!obj_view(p,x,value_keys,V_KEY_COUNT,0,&ov))return false;
    if(!(ov.present&(1u<<V_KIND))){fail(p,"E_SCHEMA","value object is missing its kind");return false;}
    k=ov.v[V_KIND];
    v=(ov.present&(1u<<V_VALUE))?ov.v[V_VALUE]:NULL;
    for(int i=0;i<8;i++)if(eq(k,kinds[i]))found=i;
    if(found<0){fail(p,"E_SCHEMA","unknown value kind");return false;}
    if(found==7){if(v){fail(p,"E_SCHEMA","None value must not carry a payload");return false;}out->kind=R6_VAL_NONE;return true;}if(!v){fail(p,"E_SCHEMA","value object is missing its value");return false;}int64_t z;switch(found){case 0:if(!number(p,v,INT64_MIN,INT64_MAX,&z))return false;out->as.i64=z;out->kind=R6_VAL_INT;break;case 1:if(!float_bits(p,v,&out->as.f64_bits))return false;out->kind=R6_VAL_FLOAT64;break;case 2:case 3:if(v->kind!=J_STR){fail(p,"E_SCHEMA","expected string value");return false;}out->as.string=malloc(v->slen+1);if(!out->as.string){fail(p,"E_MEMORY","out of memory");return false;}memcpy(out->as.string,v->s,v->slen+1);out->string_len=v->slen;out->kind=found==2?R6_VAL_STRING:R6_VAL_SYMBOL;break;case 4:if(!boolean(p,v,&out->as.boolean))return false;out->kind=R6_VAL_BOOL;break;case 5:case 6:if(!number(p,v,0,INT32_MAX,&z))return false;out->as.i64=z;out->kind=found==5?R6_VAL_REG:R6_VAL_LABEL;break;}return true;}

static bool strings(Parser*p,JNode*x,char***out,size_t*count){if(!arr(p,x))return false;*count=x->n;*out=calloc(x->n?x->n:1,sizeof(char*));if(!*out){fail(p,"E_MEMORY","out of memory");return false;}for(size_t i=0;i<x->n;i++)if(!str(p,x->v[i],&(*out)[i]))return false;return true;}
enum {
    I_OPCODE, I_DEST, I_OPERAND1, I_OPERAND2, I_OPERAND3, I_ELEMKIND, I_LINE,
    I_KEY_COUNT
};

static const Key instruction_keys[I_KEY_COUNT] = {
    KEY("opcode"), KEY("dest"), KEY("operand1"), KEY("operand2"),
    KEY("operand3"), KEY("elemKind"), KEY("line")
};
_Static_assert(I_KEY_COUNT <= OBJ_KEYS_MAX, "instruction schema exceeds the view");

static bool parse_instruction(Parser *p, JNode *x, R6Instruction *i) {
    ObjView ov;
    int64_t z;
    int found;
    if (!obj_view(p, x, instruction_keys, I_KEY_COUNT, 6, &ov)) return false;
    if (ov.v[I_OPCODE]->kind != J_STR) {
        fail(p, "E_SCHEMA", "expected string");
        return false;
    }
    found = opcode_lookup(ov.v[I_OPCODE]->s, ov.v[I_OPCODE]->slen);
    if (found < 0) {
        fail(p, "E_OPCODE", "opcode is not in IRv1");
        return false;
    }
    i->opcode = (R6Opcode)found;
    if (ov.present & (1u << I_LINE)) {
        JNode *ln = ov.v[I_LINE];
        if (i->opcode != R6_OP_DIV && i->opcode != R6_OP_MOD) {
            fail(p, "E_SCHEMA", "line is only allowed on div and mod");
            return false;
        }
        if (!number(p, ln, 1, INT64_MAX, &z)) return false;
        i->source_line = z;
    }
    if (!number(p, ov.v[I_DEST], -1, INT32_MAX, &z)) return false;
    i->dest = (int32_t)z;
    i->has_dest = z >= 0;
    if (!parse_value(p, ov.v[I_OPERAND1], &i->operands[0]) ||
        !parse_value(p, ov.v[I_OPERAND2], &i->operands[1]) ||
        !parse_value(p, ov.v[I_OPERAND3], &i->operands[2]))
        return false;
    if (!number(p, ov.v[I_ELEMKIND], 0,
                (i->opcode == R6_OP_MEM_LOAD || i->opcode == R6_OP_MEM_STORE) ? 8 : 5, &z))
        return false;
    i->elem_kind = (int32_t)z;
    i->line = x->line;
    i->column = x->col;
    return true;
}
enum {
    F_NAME, F_PARAMS, F_PARAMTYPES, F_INSTRUCTIONS, F_REGISTERCOUNT,
    F_REGISTERTYPES, F_RETURNTYPE, F_ISEXTERN, F_ROUTEMETHOD, F_ROUTEPATH,
    F_ROUTEHASLIMIT, F_ROUTELIMITRATE, F_ROUTELIMITWINDOWMS,
    F_ROUTELIMITBURST, F_EXPORT, F_ROUTEHASBUDGET, F_ROUTEBUDGETTIMEUS,
    F_ROUTEBUDGETMEMBYTES, F_ROUTEBUDGETDBOPS, F_KEY_COUNT
};
static const Key function_keys[F_KEY_COUNT] = {
    KEY("name"), KEY("params"), KEY("paramTypes"), KEY("instructions"),
    KEY("registerCount"), KEY("registerTypes"), KEY("returnType"),
    KEY("isExtern"), KEY("routeMethod"), KEY("routePath"), KEY("routeHasLimit"),
    KEY("routeLimitRate"), KEY("routeLimitWindowMs"), KEY("routeLimitBurst"),
    KEY("export"), KEY("routeHasBudget"), KEY("routeBudgetTimeUs"),
    KEY("routeBudgetMemBytes"), KEY("routeBudgetDbOps")
};
_Static_assert(F_KEY_COUNT <= OBJ_KEYS_MAX, "function schema exceeds the view");

enum { M_NAME, M_FIELDS, M_TYPEPARAMS, M_KEY_COUNT };
static const Key model_keys[M_KEY_COUNT] = {
    KEY("name"), KEY("fields"), KEY("typeParams")
};
_Static_assert(M_KEY_COUNT <= OBJ_KEYS_MAX, "model schema exceeds the view");
enum { MF_NAME, MF_TYPENAME, MF_KEY_COUNT };
static const Key model_field_keys[MF_KEY_COUNT] = {
    KEY("name"), KEY("typeName")
};
_Static_assert(MF_KEY_COUNT <= OBJ_KEYS_MAX, "model field schema exceeds the view");

enum {
    T_NAME, T_KIND, T_VARIANTS, T_RICHVARIANTS, T_METHODS, T_KEY_COUNT
};
static const Key type_keys[T_KEY_COUNT] = {
    KEY("name"), KEY("kind"), KEY("variants"), KEY("richVariants"), KEY("methods")
};
_Static_assert(T_KEY_COUNT <= OBJ_KEYS_MAX, "type schema exceeds the view");

enum { G_NAME, G_VALUE, G_TYPENAME, G_KEY_COUNT };
static const Key global_keys[G_KEY_COUNT] = {
    KEY("name"), KEY("value"), KEY("typeName")
};
_Static_assert(G_KEY_COUNT <= OBJ_KEYS_MAX, "global schema exceeds the view");

enum {
    MOD_FUNCTIONS, MOD_GLOBALS, MOD_MODELS, MOD_TYPES, MOD_MIGRATIONS,
    MOD_SOURCENAME, MOD_RUNTIMEMODULE, MOD_ROUTEPORT, MOD_KEY_COUNT
};
static const Key module_keys[MOD_KEY_COUNT] = {
    KEY("functions"), KEY("globals"), KEY("models"), KEY("types"),
    KEY("migrations"), KEY("sourceName"), KEY("runtimeModule"), KEY("routePort")
};
_Static_assert(MOD_KEY_COUNT <= OBJ_KEYS_MAX, "module schema exceeds the view");

static bool parse_function(Parser*p,JNode*x,R6Function*f){
    ObjView ov;
    size_t pt_len=0;
    int64_t z;
    JNode*ins;
    if(!obj_view(p,x,function_keys,F_KEY_COUNT,14,&ov))return false;
    if(!str(p,ov.v[F_NAME],&f->name)||!strings(p,ov.v[F_PARAMS],&f->params,&f->param_count)||!strings(p,ov.v[F_PARAMTYPES],&f->param_types,&pt_len))return false;
    if(pt_len!=f->param_count){fail(p,"E_SCHEMA","params and paramTypes length mismatch");return false;}
    ins=ov.v[F_INSTRUCTIONS];
    if(!arr(p,ins))return false;
    f->instruction_count=ins->n;
    f->instructions=calloc(ins->n?ins->n:1,sizeof*f->instructions);
    if(!f->instructions){fail(p,"E_MEMORY","out of memory");return false;}
    for(size_t k=0;k<ins->n;k++)if(!parse_instruction(p,ins->v[k],&f->instructions[k]))return false;
    if(!number(p,ov.v[F_REGISTERCOUNT],0,INT32_MAX,&z))return false;
    f->register_count=(int32_t)z;
    if(!strings(p,ov.v[F_REGISTERTYPES],&f->register_types,&f->register_type_count))return false;
    if(f->register_type_count!=(size_t)f->register_count){fail(p,"E_SCHEMA","registerCount and registerTypes length mismatch");return false;}
    if(!str(p,ov.v[F_RETURNTYPE],&f->return_type)||!boolean(p,ov.v[F_ISEXTERN],&f->is_extern))return false;
    if((ov.present&(1u<<F_EXPORT))&&!boolean(p,ov.v[F_EXPORT],&f->is_export))return false;
    if(!str(p,ov.v[F_ROUTEMETHOD],&f->route.method)||!str(p,ov.v[F_ROUTEPATH],&f->route.path)||!boolean(p,ov.v[F_ROUTEHASLIMIT],&f->route.has_limit))return false;
    if (memchr(ov.v[F_ROUTEMETHOD]->s, 0, ov.v[F_ROUTEMETHOD]->slen) ||
        memchr(ov.v[F_ROUTEPATH]->s, 0, ov.v[F_ROUTEPATH]->slen)) {
        fail(p, "E_SCHEMA", "route method and path must not contain NUL");
        return false;
    }
    if(!number(p,ov.v[F_ROUTELIMITRATE],INT32_MIN,INT32_MAX,&f->route.limit_rate)||!number(p,ov.v[F_ROUTELIMITWINDOWMS],INT32_MIN,INT32_MAX,&f->route.limit_window_ms)||!number(p,ov.v[F_ROUTELIMITBURST],INT32_MIN,INT32_MAX,&f->route.limit_burst))return false;
    /* Budget keys are optional and emitted only with a budget. When the
     * flag is present it must be true with all three values, each in
     * range (time/mem > 0, db >= 0), matching the checker's rules. */
    f->route.has_budget=false;
    f->route.budget_time_us=0;
    f->route.budget_mem_bytes=0;
    f->route.budget_db_ops=0;
    if(ov.present&(1u<<F_ROUTEHASBUDGET)){
        if(!boolean(p,ov.v[F_ROUTEHASBUDGET],&f->route.has_budget)||!f->route.has_budget){fail(p,"E_SCHEMA","routeHasBudget must be true when present");return false;}
        if(!(ov.present&(1u<<F_ROUTEBUDGETTIMEUS))||!(ov.present&(1u<<F_ROUTEBUDGETMEMBYTES))||!(ov.present&(1u<<F_ROUTEBUDGETDBOPS))){fail(p,"E_SCHEMA","route budget values are required with routeHasBudget");return false;}
        if(!number(p,ov.v[F_ROUTEBUDGETTIMEUS],1,INT64_MAX,&f->route.budget_time_us)||!number(p,ov.v[F_ROUTEBUDGETMEMBYTES],1,INT64_MAX,&f->route.budget_mem_bytes)||!number(p,ov.v[F_ROUTEBUDGETDBOPS],0,INT64_MAX,&f->route.budget_db_ops))return false;
    }else if((ov.present&(1u<<F_ROUTEBUDGETTIMEUS))||(ov.present&(1u<<F_ROUTEBUDGETMEMBYTES))||(ov.present&(1u<<F_ROUTEBUDGETDBOPS))){
        fail(p,"E_SCHEMA","route budget values require routeHasBudget");return false;
    }
    bool plain=!f->route.method[0],empty_path=!f->route.path[0];
    if(plain!=empty_path||(plain&&(f->route.has_limit||f->route.limit_rate||f->route.limit_window_ms||f->route.limit_burst||f->route.has_budget))){fail(p,"E_SCHEMA","route fields are inconsistent");return false;}
    f->has_route=!plain;
    return true;
}
static bool parse_model(Parser*p,JNode*x,R6Model*m){
    ObjView ov,fov;
    JNode*fs;
    if(!obj_view(p,x,model_keys,M_KEY_COUNT,3,&ov)||!str(p,ov.v[M_NAME],&m->name))return false;
    fs=ov.v[M_FIELDS];
    if(!arr(p,fs))return false;
    m->field_count=fs->n;
    m->fields=calloc(fs->n?fs->n:1,sizeof*m->fields);
    if(!m->fields){fail(p,"E_MEMORY","out of memory");return false;}
    for(size_t i=0;i<fs->n;i++){JNode*y=fs->v[i];if(!obj_view(p,y,model_field_keys,MF_KEY_COUNT,2,&fov)||!str(p,fov.v[MF_NAME],&m->fields[i].name)||!str(p,fov.v[MF_TYPENAME],&m->fields[i].type_name))return false;}
    if(!strings(p,ov.v[M_TYPEPARAMS],&m->type_params,&m->type_param_count))return false;
    if(m->type_param_count){fail(p,"E_UNSPECIFIED","generic model parameters are UNSPECIFIED");return false;}
    return true;
}
static bool parse_type(Parser*p,JNode*x,R6Type*t){
    ObjView ov;
    if(!obj_view(p,x,type_keys,T_KEY_COUNT,5,&ov)||!str(p,ov.v[T_NAME],&t->name)||!str(p,ov.v[T_KIND],&t->kind)||!strings(p,ov.v[T_VARIANTS],&t->variants,&t->variant_count)||!strings(p,ov.v[T_RICHVARIANTS],&t->rich_variants,&t->rich_variant_count)||!strings(p,ov.v[T_METHODS],&t->methods,&t->method_count))return false;
    if(t->method_count){fail(p,"E_UNSPECIFIED","type methods are UNSPECIFIED");return false;}
    return true;
}
static bool parse_global(Parser*p,JNode*x,R6Global*g){
    ObjView ov;
    if(!obj_view(p,x,global_keys,G_KEY_COUNT,3,&ov)||!str(p,ov.v[G_NAME],&g->name)||!parse_value(p,ov.v[G_VALUE],&g->value)||!str(p,ov.v[G_TYPENAME],&g->type_name))return false;
    return true;
}
static bool parse_module(Parser*p,JNode*x,R6Module*m){
    ObjView ov;
    JNode*a;
    if(!obj_view(p,x,module_keys,MOD_KEY_COUNT,5,&ov))return false;
    if((ov.present&(1u<<MOD_RUNTIMEMODULE))&&!boolean(p,ov.v[MOD_RUNTIMEMODULE],&m->runtime_module))return false;
    if (ov.v[MOD_ROUTEPORT] && !number(p, ov.v[MOD_ROUTEPORT], 1, 65535, &m->route_port))
        return false;
    if(ov.present&(1u<<MOD_SOURCENAME)){if(!str(p,ov.v[MOD_SOURCENAME],&m->source_name))return false;}else{m->source_name=dupstr("");if(!m->source_name){fail(p,"E_MEMORY","out of memory");return false;}}
    a=ov.v[MOD_FUNCTIONS];
    if(!arr(p,a))return false;
    m->function_count=a->n;
    m->functions=calloc(a->n?a->n:1,sizeof*m->functions);
    if(!m->functions){fail(p,"E_MEMORY","out of memory");return false;}
    for (size_t i = 0; i < a->n; i++) {
        R6Function *function = &m->functions[i];
        if (!parse_function(p, a->v[i], function)) return false;
        if (!function->has_route) continue;
        if (m->runtime_module || function->is_extern || function->param_count ||
            !strcmp(function->name, "main") ||
            strcmp(function->return_type, "OrbitResponse*") ||
            function->route.path[0] != '/') {
            fail(p, "E_SCHEMA", "invalid executable route handler");
            return false;
        }
        R6Route *route = &function->route;
        if (route->has_limit ? (route->limit_rate <= 0 || route->limit_window_ms <= 0 ||
                               route->limit_burst < 0) :
                              (route->limit_rate || route->limit_window_ms || route->limit_burst)) {
            fail(p, "E_SCHEMA", "inconsistent route limit");
            return false;
        }
        for (size_t j = 0; j < i; j++) {
            R6Route *other = &m->functions[j].route;
            if (m->functions[j].has_route && !strcmp(route->method, other->method) &&
                !strcmp(route->path, other->path)) {
                fail(p, "E_DUPLICATE", "duplicate route method and path");
                return false;
            }
        }
        m->route_count++;
    }
    if (m->route_port && !m->route_count) {
        fail(p, "E_SCHEMA", "routePort requires an executable module with a route");
        return false;
    }
    a=ov.v[MOD_GLOBALS];
    if(!arr(p,a))return false;
    m->global_count=a->n;
    m->globals=calloc(a->n?a->n:1,sizeof*m->globals);
    if(!m->globals){fail(p,"E_MEMORY","out of memory");return false;}
    for(size_t i=0;i<a->n;i++)if(!parse_global(p,a->v[i],&m->globals[i]))return false;
    a=ov.v[MOD_MODELS];
    if(!arr(p,a))return false;
    m->model_count=a->n;
    m->models=calloc(a->n?a->n:1,sizeof*m->models);
    if(!m->models){fail(p,"E_MEMORY","out of memory");return false;}
    for(size_t i=0;i<a->n;i++)if(!parse_model(p,a->v[i],&m->models[i]))return false;
    a=ov.v[MOD_TYPES];
    if(!arr(p,a))return false;
    m->type_count=a->n;
    m->types=calloc(a->n?a->n:1,sizeof*m->types);
    if(!m->types){fail(p,"E_MEMORY","out of memory");return false;}
    for(size_t i=0;i<a->n;i++)if(!parse_type(p,a->v[i],&m->types[i]))return false;
    if(!strings(p,ov.v[MOD_MIGRATIONS],&m->migrations,&m->migration_count))return false;
    return true;
}

/* D-M1-64: validation finds functions by name and labels by number through
 * hash tables built once, instead of scanning the module for every call and
 * the function for every jump. */
static uint64_t name_hash(const char*s){uint64_t h=1469598103934665603ull;while(*s){h^=(unsigned char)*s++;h*=1099511628211ull;}return h;}
typedef struct{int32_t*slots;size_t n;}FnIndex;
static void fn_index_free(FnIndex*x){free(x->slots);x->slots=NULL;x->n=0;}
static int32_t fn_index_find(const FnIndex*x,const R6Module*m,const char*name){size_t h=(size_t)(name_hash(name)&(x->n-1));while(x->slots[h]>=0){if(!strcmp(m->functions[x->slots[h]].name,name))return x->slots[h];h=(h+1)&(x->n-1);}return -1;}
static bool fn_index_build(FnIndex*x,const R6Module*m,bool*duplicate){size_t i;x->n=16;while(x->n<m->function_count*2+2)x->n*=2;x->slots=malloc(x->n*sizeof*x->slots);if(!x->slots)return false;for(i=0;i<x->n;i++)x->slots[i]=-1;*duplicate=false;for(i=0;i<m->function_count;i++){size_t h;if(fn_index_find(x,m,m->functions[i].name)>=0){*duplicate=true;return true;}h=(size_t)(name_hash(m->functions[i].name)&(x->n-1));while(x->slots[h]>=0)h=(h+1)&(x->n-1);x->slots[h]=(int32_t)i;}return true;}
static const R6Function *module_function(const FnIndex*x,const R6Module*m,const char*name){int32_t k=fn_index_find(x,m,name);return k<0?NULL:&m->functions[k];}
typedef struct{int32_t*key;unsigned char*seen;size_t n,cap;}LabelSet;
static void label_set_free(LabelSet*x){free(x->key);free(x->seen);x->key=NULL;x->seen=NULL;x->n=x->cap=0;}
static size_t label_slot(const LabelSet*x,int32_t label){size_t h=(size_t)(((uint32_t)label*2654435761u)&(x->n-1));while(x->key[h]>=0&&x->key[h]!=label)h=(h+1)&(x->n-1);return h;}
static bool label_set_reset(LabelSet*x,const R6Function*f){size_t n=16,i;while(n<f->instruction_count*2+2)n*=2;if(n>x->cap){int32_t*k=realloc(x->key,n*sizeof*k);unsigned char*sn;if(!k)return false;x->key=k;sn=realloc(x->seen,n);if(!sn)return false;x->seen=sn;x->cap=n;}x->n=n;for(i=0;i<n;i++){x->key[i]=-1;x->seen[i]=0;}for(i=0;i<f->instruction_count;i++){const R6Instruction*y=&f->instructions[i];if(y->opcode==R6_OP_LABEL&&y->operands[0].kind==R6_VAL_LABEL)x->key[label_slot(x,y->operands[0].as.i32)]=y->operands[0].as.i32;}return true;}
static bool label_set_first(LabelSet*x,int32_t label){size_t h=label_slot(x,label);if(x->seen[h])return false;x->seen[h]=1;return true;}
static bool label_set_has(const LabelSet*x,int32_t label){return x->key[label_slot(x,label)]==label;}
static bool opcode_needs_dest(R6Opcode op){switch(op){case R6_OP_LOAD_CONST:case R6_OP_LOAD_VAR:case R6_OP_COPY:case R6_OP_ADD:case R6_OP_SUB:case R6_OP_MUL:case R6_OP_DIV:case R6_OP_MOD:case R6_OP_EQ:case R6_OP_NE:case R6_OP_LT:case R6_OP_LE:case R6_OP_GT:case R6_OP_GE:case R6_OP_AND_OP:case R6_OP_OR_OP:case R6_OP_NOT_OP:case R6_OP_NEG:case R6_OP_LIST_CREATE:case R6_OP_LIST_LEN:case R6_OP_LIST_GET:case R6_OP_LIST_POP:case R6_OP_LOAD_FIELD:case R6_OP_RESULT_OK:case R6_OP_RESULT_ERR:case R6_OP_RESULT_IS_OK:case R6_OP_RESULT_UNWRAP:case R6_OP_RESULT_UNWRAP_ERR:case R6_OP_UNION_GET_TAG:case R6_OP_UNION_GET_DATA:case R6_OP_BIT_AND:case R6_OP_BIT_OR:case R6_OP_BIT_XOR:case R6_OP_SHL:case R6_OP_SHR:case R6_OP_BIT_NOT:case R6_OP_STR_LEN:case R6_OP_BYTE_LOAD:case R6_OP_BYTES_ALLOC:case R6_OP_STR_OFFSET:case R6_OP_REINTERPRET:case R6_OP_MEM_LOAD:case R6_OP_FLOAT_BITS:case R6_OP_BITS_FLOAT:return true;default:return false;}}
static bool runtime_only_opcode(R6Opcode op){return op==R6_OP_STR_LEN||op==R6_OP_BYTE_LOAD||op==R6_OP_BYTE_STORE||op==R6_OP_BYTES_ALLOC||op==R6_OP_STR_OFFSET||op==R6_OP_BYTES_COPY||op==R6_OP_REINTERPRET||op==R6_OP_MEM_LOAD||op==R6_OP_MEM_STORE||op==R6_OP_FLOAT_BITS||op==R6_OP_BITS_FLOAT;}
static bool c_identifier(const char*s){if(!s||!(s[0]=='_'||(s[0]>='A'&&s[0]<='Z')||(s[0]>='a'&&s[0]<='z')))return false;for(size_t i=1;s[i];i++)if(!(s[i]=='_'||(s[i]>='A'&&s[i]<='Z')||(s[i]>='a'&&s[i]<='z')||(s[i]>='0'&&s[i]<='9')))return false;return true;}
static bool rtonly_type(const char*t){return !strcmp(t,"RtArena")||!strcmp(t,"RtPtr");}
static void tag_join(char*b,const char*name,const char*variant){size_t n=strlen(name),v=strlen(variant);memcpy(b,name,n);memcpy(b+n,"_TAG_",5);memcpy(b+n+5,variant,v+1);}
static bool validate_module(Parser*p,R6Module*m,const FnIndex*fx,LabelSet*ls){for(size_t i=0;i<m->global_count;i++)for(size_t j=0;j<i;j++)if(!strcmp(m->globals[i].name,m->globals[j].name)){fail(p,"E_DUPLICATE","duplicate global name");return false;}for(size_t i=0;i<m->model_count;i++)for(size_t j=0;j<i;j++)if(!strcmp(m->models[i].name,m->models[j].name)){fail(p,"E_DUPLICATE","duplicate model name");return false;}for(size_t i=0;i<m->model_count;i++)for(size_t j=0;j<m->function_count;j++)if(!strcmp(m->models[i].name,m->functions[j].name)){fail(p,"E_DUPLICATE","model name collides with a function name");return false;}for(size_t i=0;i<m->type_count;i++)for(size_t j=0;j<i;j++)if(!strcmp(m->types[i].name,m->types[j].name)){fail(p,"E_DUPLICATE","duplicate type name");return false;}for(size_t i=0;i<m->type_count;i++)for(size_t j=0;j<m->function_count;j++)if(!strcmp(m->types[i].name,m->functions[j].name)){fail(p,"E_DUPLICATE","type name collides with a function name");return false;}for(size_t i=0;i<m->type_count;i++)for(size_t j=0;j<m->model_count;j++)if(!strcmp(m->types[i].name,m->models[j].name)){fail(p,"E_DUPLICATE","type name collides with a model name");return false;}for(size_t i=0;i<m->type_count;i++){R6Type*t=&m->types[i];if(t->variant_count!=t->rich_variant_count){fail(p,"E_SCHEMA","type variants and richVariants have mismatched lengths");return false;}for(size_t v=0;v<t->variant_count;v++){char b[240];if(!t->variants[v][0]){fail(p,"E_SCHEMA","type variant name is empty");return false;}if(strlen(t->name)+strlen(t->variants[v])+6>=sizeof b){fail(p,"E_SCHEMA","type or variant name is too long for a tag constant");return false;}for(size_t u=0;u<v;u++)if(!strcmp(t->variants[v],t->variants[u])){fail(p,"E_DUPLICATE","duplicate variant name in type");return false;}for(size_t j=0;j<m->function_count;j++)if(!strcmp(t->variants[v],m->functions[j].name)){fail(p,"E_DUPLICATE","variant name collides with a function name");return false;}for(size_t j=0;j<m->model_count;j++)if(!strcmp(t->variants[v],m->models[j].name)){fail(p,"E_DUPLICATE","variant name collides with a model name");return false;}tag_join(b,t->name,t->variants[v]);for(size_t j=0;j<m->global_count;j++)if(!strcmp(b,m->globals[j].name)){fail(p,"E_DUPLICATE","variant tag constant collides with a global name");return false;}for(size_t j=0;j<m->function_count;j++)if(!strcmp(b,m->functions[j].name)){fail(p,"E_DUPLICATE","variant tag constant collides with a function name");return false;}for(size_t j=0;j<m->model_count;j++)if(!strcmp(b,m->models[j].name)){fail(p,"E_DUPLICATE","variant tag constant collides with a model name");return false;}}}for(size_t f=0;f<m->function_count;f++){R6Function*x=&m->functions[f];if(x->is_export){if(!m->runtime_module){fail(p,"E_SCHEMA","export is only allowed in a runtime module");return false;}if(x->is_extern){fail(p,"E_SCHEMA","an extern function cannot be exported");return false;}if(!c_identifier(x->name)){fail(p,"E_SCHEMA","exported function name is not a C identifier");return false;}}if(m->runtime_module&&!x->is_extern&&!strcmp(x->name,"main")){fail(p,"E_SCHEMA","a runtime module defines no main");return false;}if(!m->runtime_module){const char*rt=NULL;if(rtonly_type(x->return_type))rt=x->return_type;for(size_t k=0;k<x->param_count&&!rt;k++)if(rtonly_type(x->param_types[k]))rt=x->param_types[k];for(size_t k=0;k<x->register_type_count&&!rt;k++)if(rtonly_type(x->register_types[k]))rt=x->register_types[k];if(rt){char b[96];snprintf(b,sizeof b,"type %s is admitted only in a runtime module",rt);fail(p,"E_SCHEMA",b);return false;}}if(x->is_extern)continue;if(!label_set_reset(ls,x)){fail(p,"E_MEMORY","out of memory");return false;}size_t pending=0;for(size_t i=0;i<x->instruction_count;i++){R6Instruction*y=&x->instructions[i];if(!(y->opcode==R6_OP_NOP||y->opcode==R6_OP_BEGIN_BLOCK||y->opcode==R6_OP_END_BLOCK||y->opcode==R6_OP_LOAD_CONST||y->opcode==R6_OP_LOAD_VAR||y->opcode==R6_OP_DECL_VAR||y->opcode==R6_OP_STORE_VAR||y->opcode==R6_OP_ADD||y->opcode==R6_OP_SUB||y->opcode==R6_OP_MUL||y->opcode==R6_OP_DIV||y->opcode==R6_OP_MOD||y->opcode==R6_OP_EQ||y->opcode==R6_OP_NE||y->opcode==R6_OP_LT||y->opcode==R6_OP_LE||y->opcode==R6_OP_GT||y->opcode==R6_OP_GE||y->opcode==R6_OP_AND_OP||y->opcode==R6_OP_OR_OP||y->opcode==R6_OP_NOT_OP||y->opcode==R6_OP_NEG||y->opcode==R6_OP_COPY||y->opcode==R6_OP_JUMP||y->opcode==R6_OP_JUMP_IF_FALSE||y->opcode==R6_OP_LABEL||y->opcode==R6_OP_ARG||y->opcode==R6_OP_CALL||y->opcode==R6_OP_RET||y->opcode==R6_OP_LIST_CREATE||y->opcode==R6_OP_LIST_PUSH||y->opcode==R6_OP_LIST_LEN||y->opcode==R6_OP_LIST_GET||y->opcode==R6_OP_LIST_SET||y->opcode==R6_OP_LIST_POP||y->opcode==R6_OP_LOAD_FIELD||y->opcode==R6_OP_STORE_FIELD||y->opcode==R6_OP_RESULT_OK||y->opcode==R6_OP_RESULT_ERR||y->opcode==R6_OP_RESULT_IS_OK||y->opcode==R6_OP_RESULT_UNWRAP||y->opcode==R6_OP_RESULT_UNWRAP_ERR||y->opcode==R6_OP_UNION_GET_TAG||y->opcode==R6_OP_UNION_GET_DATA||y->opcode==R6_OP_BIT_AND||y->opcode==R6_OP_BIT_OR||y->opcode==R6_OP_BIT_XOR||y->opcode==R6_OP_SHL||y->opcode==R6_OP_SHR||y->opcode==R6_OP_BIT_NOT||(runtime_only_opcode(y->opcode)&&m->runtime_module))){if(runtime_only_opcode(y->opcode)){fail(p,"E_UNSUPPORTED","opcode is admitted only in a runtime module");return false;}if(y->opcode>=R6_OP_DB_GET&&y->opcode<=R6_OP_DB_WHERE){fail(p,"E_UNSUPPORTED","db_* opcodes are excluded: the pinned net runtime has no DB symbols");return false;}fail(p,"E_UNSUPPORTED","opcode is outside the current supported range");return false;}if(y->elem_kind&&!(y->opcode>=R6_OP_LIST_CREATE&&y->opcode<=R6_OP_LIST_POP)&&y->opcode!=R6_OP_MEM_LOAD&&y->opcode!=R6_OP_MEM_STORE){fail(p,"E_SCHEMA","elem_kind only allowed on list opcodes");return false;}if((y->opcode==R6_OP_LOAD_FIELD||y->opcode==R6_OP_STORE_FIELD)&&!(y->operands[1].kind==R6_VAL_SYMBOL||y->operands[1].kind==R6_VAL_STRING)){fail(p,"E_SCHEMA","field reference must be a Symbol or String");return false;}if((y->opcode==R6_OP_BYTE_STORE||y->opcode==R6_OP_BYTES_COPY||y->opcode==R6_OP_MEM_STORE)&&y->has_dest){fail(p,"E_SCHEMA","byte_store, bytes_copy and mem_store have no destination (dest must be -1)");return false;}if(opcode_needs_dest(y->opcode)&&!y->has_dest){char b[96];snprintf(b,sizeof b,"%s requires a destination (dest >= 0)",opcode_names[y->opcode]);fail(p,"E_SCHEMA",b);return false;}if(y->opcode==R6_OP_CALL){const R6Function*callee=(y->operands[0].kind==R6_VAL_SYMBOL||y->operands[0].kind==R6_VAL_STRING)?module_function(fx,m,y->operands[0].as.string):NULL;if(callee&&strcmp(callee->return_type,"void")!=0&&!y->has_dest){char b[128];snprintf(b,sizeof b,"call to non-void %s requires a destination",callee->name);fail(p,"E_SCHEMA",b);return false;}}if(y->has_dest&&y->dest>=x->register_count){fail(p,"E_RANGE","instruction destination register out of range");return false;}for(int a=0;a<3;a++)if(y->operands[a].kind==R6_VAL_REG&&y->operands[a].as.i32>=x->register_count){fail(p,"E_RANGE","operand register out of range");return false;}if(y->opcode==R6_OP_ARG&&y->has_dest){int64_t ix;if(y->operands[0].kind!=R6_VAL_INT){fail(p,"E_SCHEMA","arg parameter index must be an Int");return false;}ix=y->operands[0].as.i64;if(ix<0||(size_t)ix>=x->param_count){fail(p,"E_RANGE","arg parameter index out of range");return false;}}if(y->opcode==R6_OP_LABEL){if(y->operands[0].kind!=R6_VAL_LABEL){fail(p,"E_SCHEMA","label requires a Label operand");return false;}if(!label_set_first(ls,y->operands[0].as.i32)){fail(p,"E_DUPLICATE","duplicate label in function");return false;}}if(y->opcode==R6_OP_JUMP||y->opcode==R6_OP_JUMP_IF_FALSE){unsigned li=y->opcode==R6_OP_JUMP?0u:1u;if(y->operands[li].kind!=R6_VAL_LABEL){fail(p,"E_SCHEMA","jump target must be a Label operand");return false;}if(!label_set_has(ls,y->operands[li].as.i32)){fail(p,"E_SCHEMA","jump target label is not defined in the function");return false;}}if(y->opcode==R6_OP_CALL){if(y->operands[1].kind!=R6_VAL_INT){fail(p,"E_SCHEMA","call arity (operand2) must be an Int");return false;}int64_t arity=y->operands[1].as.i64;if(arity<0){fail(p,"E_RANGE","call arity must be non-negative");return false;}if((size_t)arity>pending){fail(p,"E_SCHEMA","call arity exceeds the pending argument count");return false;}pending-=(size_t)arity;}else if(y->opcode==R6_OP_ARG&&!y->has_dest)pending++;}}return true;}
static bool validate(Parser*p,R6Module*m){FnIndex fx={NULL,0};LabelSet ls={NULL,NULL,0,0};bool dup=false,ok;if(!fn_index_build(&fx,m,&dup)){fail(p,"E_MEMORY","out of memory");fn_index_free(&fx);return false;}if(dup){fail(p,"E_DUPLICATE","duplicate function name");fn_index_free(&fx);return false;}ok=validate_module(p,m,&fx,&ls);fn_index_free(&fx);label_set_free(&ls);return ok;}
void r6_module_free(R6Module*m){if(!m)return;free(m->source_name);for(size_t f=0;f<m->function_count;f++){R6Function*x=&m->functions[f];free(x->name);for(size_t i=0;i<x->param_count;i++){free(x->params[i]);free(x->param_types[i]);}free(x->params);free(x->param_types);for(size_t i=0;i<x->instruction_count;i++)for(int a=0;a<3;a++)if(x->instructions[i].operands[a].kind==R6_VAL_STRING||x->instructions[i].operands[a].kind==R6_VAL_SYMBOL)free(x->instructions[i].operands[a].as.string);free(x->instructions);for(size_t i=0;i<x->register_type_count;i++)free(x->register_types[i]);free(x->register_types);free(x->return_type);free(x->route.method);free(x->route.path);}free(m->functions);for(size_t i=0;i<m->global_count;i++){free(m->globals[i].name);free(m->globals[i].type_name);if(m->globals[i].value.kind==R6_VAL_STRING||m->globals[i].value.kind==R6_VAL_SYMBOL)free(m->globals[i].value.as.string);}free(m->globals);for(size_t i=0;i<m->model_count;i++){free(m->models[i].name);for(size_t j=0;j<m->models[i].field_count;j++){free(m->models[i].fields[j].name);free(m->models[i].fields[j].type_name);}free(m->models[i].fields);for(size_t j=0;j<m->models[i].type_param_count;j++)free(m->models[i].type_params[j]);free(m->models[i].type_params);}free(m->models);for(size_t i=0;i<m->type_count;i++){R6Type*t=&m->types[i];free(t->name);free(t->kind);for(size_t j=0;j<t->variant_count;j++)free(t->variants[j]);for(size_t j=0;j<t->rich_variant_count;j++)free(t->rich_variants[j]);for(size_t j=0;j<t->method_count;j++)free(t->methods[j]);free(t->variants);free(t->rich_variants);free(t->methods);}free(m->types);for(size_t i=0;i<m->migration_count;i++)free(m->migrations[i]);free(m->migrations);memset(m,0,sizeof*m);}
static bool elision_marker(const char*data,size_t n){for(size_t i=0;i+4<n;i++)if((unsigned char)data[i]==0xe2&&(unsigned char)data[i+1]==0x80&&(unsigned char)data[i+2]==0xa6&&data[i+3]=='['){size_t j=i+4;while(j<n&&data[j]>='0'&&data[j]<='9')j++;if(j>i+4&&j+7<=n&&!memcmp(data+j," chars]",7))return true;}return false;}
bool r6_ir_parse(const char*data,size_t length,R6Module*out,R6Diagnostic*d){if(!out||(!data&&length))return false;memset(out,0,sizeof*out);if(d)memset(d,0,sizeof*d);Parser p={data,length,0,1,1,d,NULL};if(!length||data[length-1]!='\n'){fail(&p,"E_JSON","document must end with LF");return false;}if(length>=3&&(unsigned char)data[0]==0xef&&(unsigned char)data[1]==0xbb&&(unsigned char)data[2]==0xbf){fail(&p,"E_JSON","UTF-8 BOM is not allowed");return false;}if(elision_marker(data,length)){fail(&p,"E_JSON","document contains an authoring-tool elision marker");return false;}JNode*root=value(&p);if(root){ws(&p);if(p.i!=p.n){fail(&p,"E_JSON","trailing bytes after root value");root=NULL;}}if(!root){arena_free(&p);return false;}bool ok=true;if(root->kind==J_OBJ)for(size_t i=0;i<root->n;i+=2)if(eq(root->v[i],"format")){fail(&p,"E_FORMAT","superseded R6 draft format; expected irVersion + module");ok=false;}if(ok){ObjView rov;ok=obj_view(&p,root,root_keys,ROOT_KEY_COUNT,2,&rov);if(ok&&!eq(field(&p,root,"irVersion"),"1")){fail(&p,"E_VERSION","unsupported IR version (R6 supports the string \"1\")");ok=false;}if(ok)ok=parse_module(&p,field(&p,root,"module"),out);}if(ok)ok=validate(&p,out);arena_free(&p);if(!ok)r6_module_free(out);return ok;}
