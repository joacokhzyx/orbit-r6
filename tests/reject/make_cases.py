#!/usr/bin/env python3
"""Deterministic builder for the tests/reject loader suite (fase B).

Every rejection case is a one-field delta from a valid IRv1 document, so each
one fails on exactly the rule it cites. Byte-level cases (BOM, missing
trailing LF, invalid UTF-8, elision marker, exponent forms, duplicate keys) do
not survive an editor round-trip, so they are assembled here; the committed
files under cases/ and manifest.json are the artifacts the runner consumes.
`--check` re-renders everything in memory and compares it with the tree.

Run from anywhere: python tests/reject/make_cases.py [--check]
"""

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"

NONE = {"kind": "None"}


def Int(n):
    return {"kind": "Int", "value": n}


def Flt(v):
    return {"kind": "Float", "value": v}


def Reg(n):
    return {"kind": "Register", "value": n}


def Lab(n):
    return {"kind": "Label", "value": n}


def Sym(s):
    return {"kind": "Sym", "value": s}


def Str(s):
    return {"kind": "String", "value": s}


def Bool(b):
    return {"kind": "Bool", "value": b}


def Types(n):
    return ["int"] * n


def I(op, dest=-1, o1=None, o2=None, o3=None, ek=0, line=None):
    ins = {"opcode": op, "dest": dest,
           "operand1": NONE if o1 is None else o1,
           "operand2": NONE if o2 is None else o2,
           "operand3": NONE if o3 is None else o3,
           "elemKind": ek}
    if line is not None:
        ins["line"] = line
    return ins


def FN(name, instrs, types, rtype="int", extern=False, params=None, ptypes=None, route=None,
       export=False):
    r = route or {}
    fn = {"name": name, "params": params or [], "paramTypes": ptypes or [],
            "instructions": instrs,
            "registerCount": len(types), "registerTypes": list(types),
            "returnType": rtype, "isExtern": extern,
            "routeMethod": r.get("method", ""), "routePath": r.get("path", ""),
            "routeHasLimit": r.get("has_limit", False),
            "routeLimitRate": r.get("limit_rate", 0),
            "routeLimitWindowMs": r.get("limit_window_ms", 0),
            "routeLimitBurst": r.get("limit_burst", 0)}
    if export:
        fn["export"] = True
    return fn


def MAIN(instrs=None, types=None, route=None, **kw):
    if instrs is None:
        instrs = [I("load_const", 0, Int(0)), I("ret", -1, Reg(0))]
    return FN("main", instrs, ["int"] if types is None else types, route=route, **kw)


def MOD(fns, runtime=False):
    mod = {"functions": fns, "globals": [], "models": [], "types": [], "migrations": []}
    if runtime:
        mod["runtimeModule"] = True
    return mod


def RTDOC(fns):
    return {"irVersion": "1", "module": MOD(fns, runtime=True)}


def RT_ADD(export=True):
    return FN("rtmod_probe_add",
              [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
               I("add", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
              Types(3), params=["a", "b"], ptypes=["int", "int"], export=export)


def G(name, type_name, value):
    return {"name": name, "typeName": type_name, "value": value}


def DOC(fns=None, globals_=None):
    doc = {"irVersion": "1", "module": MOD(fns if fns is not None else [MAIN()])}
    if globals_ is not None:
        doc["module"]["globals"] = globals_
    return doc


def ZERO():
    return FN("zero", [I("ret")], [], rtype="void")


def jd(obj):
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def base_instrs():
    return [I("load_const", 0, Int(0)), I("ret", -1, Reg(0))]


def trunc_div(a, b):
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def build_const_div_stdout():
    ns = [9223372036854775807, -9223372036854775808, -1, 1, 12345678901234567, -4294967297]
    ds = [3, 7, -7, 10, 1000000007, 4294967297, -4294967296, 4611686018427387904,
          9223372036854775807, -9223372036854775807, 2, -2, 641]
    out = ""
    for n in ns:
        for d in ds:
            q = trunc_div(n, d)
            out += "%d\r\n%d\r\n" % (q, n - q * d)
    return out


CONST_DIV_STDOUT = build_const_div_stdout()


def wrap64(v):
    v &= (1 << 64) - 1
    return v - (1 << 64) if v >> 63 else v


def build_int64_wrap_stdout():
    mx, mn = 9223372036854775807, -9223372036854775808
    lines = [wrap64(mx + 1), wrap64(mn - 1), wrap64(mx * 2), wrap64(4294967296 * 4294967296),
             wrap64(3037000500 * 3037000500), wrap64(-mn),
             wrap64(1 << 62), wrap64(1 << 63), wrap64(1 << (64 & 63)), wrap64(1 << (65 & 63)),
             wrap64(3 << 63), wrap64(1 << (-1 & 63)), mn >> 63, mx >> 62, -1 >> (64 & 63),
             mn >> 1, mn & mx, wrap64(mn | mx), wrap64(mx ^ -1), wrap64(~mx), wrap64(~mn),
             9007199254740993, 9007199254740994]
    acc = 1
    for _ in range(40):
        acc = wrap64(acc * 3)
    lines.append(acc)
    return "".join("%d\r\n" % v for v in lines)


INT64_WRAP_STDOUT = build_int64_wrap_stdout()


LONG_STRING = "".join(chr(97 + (i * 7) % 26) for i in range(300))


def build_reject():
    cases = []

    def add(stem, data, rule, code, note, args=None, env=None):
        case = {"stem": stem, "data": data, "rule": rule, "code": code, "note": note}
        if args:
            case["args"] = args
        if env:
            case["env"] = env
        cases.append(case)

    # ---- D-M1-98: where the link finds the runtime archives -----------------
    # {empty} is a directory without archives and {runtime} the repo's own
    # archives; run_reject.py substitutes both.
    link_doc = jd(DOC([MAIN([I("ret", -1, Int(0))], ["int"])]))
    add("link-runtime-dir-empty", link_doc, "D-M1-98", "LINK",
        "--runtime-dir at a directory without the archive fails the link",
        args=["--runtime-dir", "{empty}"])
    add("link-runtime-env-empty", link_doc, "D-M1-98", "LINK",
        "R6_RUNTIME_DIR at a directory without the archive fails the link",
        env={"R6_RUNTIME_DIR": "{empty}"})

    # ---- D-M1-99: user symbols are emitted as o_<name> -----------------------
    long_name = DOC([MAIN([I("ret", -1, Int(0))], ["int"]),
                     FN("f" * 141, [I("ret", -1, Int(0))], ["int"])])
    add("cgen-user-name-too-long", jd(long_name), "D-M1-99", "CGEN",
        "a function name over 140 bytes does not fit the prefixed assembler label")

    # ---- V-01: JSON envelope -------------------------------------------------
    add("v01-no-trailing-lf", jd(DOC())[:-1], "V-01", "E_JSON",
        "document must end with LF")
    add("v01-bom", b"\xef\xbb\xbf" + jd(DOC()), "V-01", "E_JSON",
        "UTF-8 BOM is not allowed")
    elision = DOC()
    elision["module"]["migrations"] = ["…[42 chars]"]
    add("v01-elision-marker", jd(elision), "V-01", "E_JSON",
        "authoring-tool elision marker")
    bad_utf8 = DOC()
    bad_utf8["module"]["migrations"] = ["é"]
    add("v01-invalid-utf8", jd(bad_utf8).replace(b"\xc3\xa9", b"\xff"),
        "V-01", "E_UTF8", "string must be valid UTF-8")
    add("v01-malformed-json", b'{"irVersion":"1",}\n', "V-01", "E_JSON",
        "JSON syntax error")

    # ---- V-02: root object ---------------------------------------------------
    add("v02-missing-module", jd({"irVersion": "1"}), "V-02", "E_SCHEMA",
        "root has exactly irVersion + module")
    extra = DOC()
    extra["extra"] = 1
    add("v02-extra-root-key", jd(extra), "V-02", "E_SCHEMA", "unknown root key")
    num = DOC()
    num["irVersion"] = 1
    add("v02-irversion-number", jd(num), "V-02", "E_VERSION",
        "irVersion must be the string \"1\"")
    two = DOC()
    two["irVersion"] = "2"
    add("v02-irversion-2", jd(two), "V-02", "E_VERSION", "unsupported version")
    draft = {"format": "orbit-ir", "version": 1, "module": MOD([MAIN()])}
    add("v02-draft-format", jd(draft), "V-02", "E_FORMAT",
        "superseded R6 draft serialization")

    # ---- V-03: opcode names --------------------------------------------------
    add("v03-unknown-opcode",
        jd(DOC([MAIN([I("load_constant", 0, Int(0)), I("ret", -1, Reg(0))])])),
        "V-03", "E_OPCODE", "opcode must be one of the 60 names")
    add("v03-case-folded-opcode",
        jd(DOC([MAIN([I("LOAD_CONST", 0, Int(0)), I("ret", -1, Reg(0))])])),
        "V-03", "E_OPCODE", "no case folding or aliases")

    # ---- V-04: elemKind ------------------------------------------------------
    add("v04-elemkind-on-add",
        jd(DOC([MAIN([I("load_const", 0, Int(1)), I("load_const", 1, Int(2)),
                      I("add", 2, Reg(0), Reg(1), ek=1), I("ret", -1, Reg(2))], Types(3))])),
        "V-04", "E_SCHEMA", "elemKind nonzero outside collection opcodes")
    add("v04-elemkind-out-of-range",
        jd(DOC([MAIN([I("list_create", 0, ek=6), I("ret", -1, Reg(0))])])),
        "V-04", "E_RANGE", "elemKind is an integer in 0..5")

    # ---- V-20: line and sourceName (D-M1-97) ---------------------------------
    def line_doc(op, line):
        return jd(DOC([MAIN([I("load_const", 0, Int(7)), I("load_const", 1, Int(0)),
                             I(op, 2, Reg(0), Reg(1), line=line),
                             I("ret", -1, Int(1))], Types(3))]))
    add("v20-line-on-add", line_doc("add", 3), "V-20", "E_SCHEMA",
        "line is allowed on div and mod only")
    add("v20-line-zero", line_doc("div", 0), "V-20", "E_RANGE",
        "line is a positive integer")
    add("v20-line-negative", line_doc("mod", -4), "V-20", "E_RANGE",
        "line is a positive integer")
    add("v20-line-string", line_doc("div", "3"), "V-20", "E_SCHEMA",
        "line is a number, not a string")
    add("v20-line-fraction", line_doc("div", 3.5), "V-20", "E_SCHEMA",
        "line is an integer")
    src_doc = DOC()
    src_doc["module"]["sourceName"] = 7
    add("v20-sourcename-number", jd(src_doc), "V-20", "E_SCHEMA",
        "sourceName is a string")

    # ---- V-21: service port --------------------------------------------------
    def route_port_doc(port, *, route=True, runtime=False):
        fn = MAIN()
        if route:
            fn = FN("route_GET__2f", [], [], rtype="OrbitResponse*",
                    route={"method": "GET", "path": "/"})
        doc = DOC([fn])
        doc["module"]["routePort"] = port
        if runtime:
            doc["module"]["runtimeModule"] = True
        return jd(doc)

    for name, bad, code in (("zero", 0, "E_RANGE"),
                            ("too-large", 65536, "E_RANGE"),
                            ("string", "3000", "E_SCHEMA"),
                            ("fraction", 3000.5, "E_SCHEMA")):
        add(f"v21-route-port-{name}", route_port_doc(bad), "V-21", code,
            "the declared route port is an integer in 1..65535")
    add("v21-route-port-plain-module", route_port_doc(8080, route=False),
        "V-21", "E_SCHEMA", "a route port requires an executable service")
    add("v21-route-port-runtime-module", route_port_doc(8080, runtime=True),
        "V-21", "E_SCHEMA", "a runtime archive member cannot declare a route port")

    # ---- V-05: operand values ------------------------------------------------
    def with_operand2(op):
        ins = base_instrs()
        ins[0]["operand2"] = op
        return jd(DOC([MAIN(ins)]))

    add("v05-missing-kind", with_operand2({"value": 0}), "V-05", "E_SCHEMA",
        "kind is required")
    add("v05-unknown-kind", with_operand2({"kind": "Floating", "value": 1}),
        "V-05", "E_SCHEMA", "kind must be one of the 8")
    add("v05-none-with-payload", with_operand2({"kind": "None", "value": 0}),
        "V-05", "E_SCHEMA", "None carries no value")
    add("v05-extra-key", with_operand2({"kind": "Int", "value": 0, "extra": 1}),
        "V-05", "E_SCHEMA", "value objects have kind/value only")
    add("v05-string-wrong-type", with_operand2({"kind": "String", "value": 5}),
        "V-05", "E_SCHEMA", "value must match the kind")
    add("v05-missing-value", with_operand2({"kind": "Int"}), "V-05", "E_SCHEMA",
        "value is required for non-None kinds")

    # ---- V-06: integer values ------------------------------------------------
    ins = base_instrs()
    ins[0]["operand1"] = {"kind": "Int", "value": 1.5}
    add("v06-int-fraction", jd(DOC([MAIN(ins)])), "V-06", "E_SCHEMA",
        "no fraction in integer values")
    ins = base_instrs()
    ins[0]["operand1"] = Int(424242)
    add("v06-int-exponent", jd(DOC([MAIN(ins)])).replace(b"424242", b"1e3"),
        "V-06", "E_SCHEMA", "no exponent in integer values")
    ins = base_instrs()
    ins[0]["operand1"] = Int(424242)
    add("v06-int-overflow", jd(DOC([MAIN(ins)])).replace(b"424242", b"9223372036854775808"),
        "V-06", "E_RANGE", "signed 64-bit limit (D-M1-94)")
    add("v06-int-underflow", jd(DOC([MAIN(ins)])).replace(b"424242", b"-9223372036854775809"),
        "V-06", "E_RANGE", "signed 64-bit lower limit (D-M1-94)")

    # ---- V-07/V-09: destinations and register ids ----------------------------
    add("v07-dest-below-minus-one",
        jd(DOC([MAIN([I("load_const", -2, Int(0)), I("ret", -1, Reg(0))])])),
        "V-07", "E_RANGE", "dest is -1 or a non-negative integer")
    ins = base_instrs()
    ins[0]["operand2"] = Reg(-1)
    add("v07-register-negative", jd(DOC([MAIN(ins)])), "V-07/V-09 (E-02)", "E_RANGE",
        "no negative register ids")

    # ---- V-08: floats --------------------------------------------------------
    ins = base_instrs()
    ins[0]["operand1"] = Flt(7.5625)
    add("v08-float-overflow", jd(DOC([MAIN(ins)])).replace(b"7.5625", b"1e999"),
        "V-08", "E_RANGE", "floats must be finite")

    # ---- V-10: required destinations -----------------------------------------
    add("v10-dest-minus-one-load-const",
        jd(DOC([MAIN([I("load_const", -1, Int(0)), I("ret", -1, Reg(0))])])),
        "V-10 (E-01)", "E_SCHEMA", "value-producing opcodes need dest")
    m_ins = [I("load_const", 0, Int(1)), I("load_const", 1, Int(2)),
             I("arg", -1, Reg(0)), I("arg", -1, Reg(1)),
             I("call", -1, Sym("add2"), Int(2)), I("ret", -1, Int(0))]
    add("v10-call-nonvoid-no-dest",
        jd(DOC([MAIN(m_ins, Types(3)),
                FN("add2", [], [], rtype="int", extern=True,
                   params=["a", "b"], ptypes=["int", "int"])])),
        "V-10", "E_SCHEMA", "non-void call needs dest")

    # ---- V-11: registerCount and registerTypes -------------------------------
    add("v11-dest-out-of-range",
        jd(DOC([MAIN([I("load_const", 1, Int(0)), I("ret", -1, Reg(0))])])),
        "V-11", "E_RANGE", "dest < registerCount")
    add("v11-register-out-of-range",
        jd(DOC([MAIN([I("load_const", 0, Int(0)), I("ret", -1, Reg(5))])])),
        "V-11", "E_RANGE", "Register(n) < registerCount")
    fn = MAIN()
    fn["registerCount"] = 2
    add("v11-registertypes-length", jd(DOC([fn])), "V-11", "E_SCHEMA",
        "registerCount == len(registerTypes)")

    # ---- V-12: params and arg bindings ---------------------------------------
    fn = MAIN()
    fn["params"] = ["a"]
    add("v12-paramtypes-length", jd(DOC([fn])), "V-12", "E_SCHEMA",
        "params and paramTypes have equal length")
    add("v12-arg-index-out-of-range",
        jd(DOC([FN("main", [I("arg", 0, Int(7)), I("ret", -1, Int(0))], ["int"],
                   params=["a"], ptypes=["int"])])),
        "V-12", "E_RANGE", "arg-with-dest index < param count")

    # ---- V-13: call arity ----------------------------------------------------
    add("v13-arity-exceeds-pending",
        jd(DOC([MAIN([I("call", -1, Sym("zero"), Int(1)), I("ret", -1, Int(0))]), ZERO()])),
        "V-13", "E_SCHEMA", "arity <= pending args")
    add("v13-arity-negative",
        jd(DOC([MAIN([I("call", -1, Sym("zero"), Int(-1)), I("ret", -1, Int(0))]), ZERO()])),
        "V-13", "E_RANGE", "arity >= 0")
    add("v13-arity-not-int",
        jd(DOC([MAIN([I("call", -1, Sym("zero")), I("ret", -1, Int(0))]), ZERO()])),
        "V-13", "E_SCHEMA", "arity is an Int")

    # ---- V-14: labels --------------------------------------------------------
    add("v14-jump-undefined-label", jd(DOC([MAIN([I("jump", -1, Lab(3))])])),
        "V-14 (E-08)", "E_SCHEMA", "jump target must exist")
    add("v14-jump-target-not-label", jd(DOC([MAIN([I("jump", -1, Reg(0))])])),
        "V-14", "E_SCHEMA", "jump target must be a Label operand")

    # ---- V-15/V-16/V-17/V-19: declaration surface ----------------------------
    mod = MOD([MAIN()])
    mod["models"] = [{"name": "Box", "fields": [], "typeParams": ["T"]}]
    add("v15-model-typeparams", jd({"irVersion": "1", "module": mod}),
        "V-15", "E_UNSPECIFIED", "typeParams must be []")
    add("v16-route-path-without-method", jd(DOC([MAIN(route={"path": "/x"})])),
        "V-16 (E-10)", "E_SCHEMA", "plain vs route decided by routeMethod")
    add("v16-route-limits-without-method", jd(DOC([MAIN(route={"has_limit": True})])),
        "V-16", "E_SCHEMA", "plain functions have zero limits")
    mod = MOD([MAIN()])
    mod["types"] = [{"name": "Color", "kind": "enum", "variants": [],
                     "richVariants": [], "methods": ["m"]}]
    add("v17-type-methods", jd({"irVersion": "1", "module": mod}),
        "V-17 (E-11)", "E_UNSPECIFIED", "methods must be []")
    add("v19-db-get", jd(DOC([MAIN([I("db_get", 0), I("ret", -1, Reg(0))])])),
        "V-19 (E-12)", "E_UNSUPPORTED", "db_* opcodes excluded")

    # ---- R6 fail-closed extensions beyond the numbered rules -----------------
    add("x-unsupported-opcode", jd(DOC([MAIN([I("alloc", 0), I("ret", -1, Reg(0))])])),
        "R6 subset", "E_UNSUPPORTED", "opcode outside the native subset")
    add("x-route-function", jd(DOC([MAIN(route={"method": "GET", "path": "/"})])),
        "V-16", "E_SCHEMA", "main is not a route handler")
    duplicate_route = {"method": "GET", "path": "/"}
    add("x-route-duplicate", jd(DOC([
        FN("route_one", [], [], rtype="OrbitResponse*", route=duplicate_route),
        FN("route_two", [], [], rtype="OrbitResponse*", route=duplicate_route),
    ])), "V-16", "E_DUPLICATE", "each method and path has one handler")
    add("x-route-limit", jd(DOC([FN("route_one", [], [], rtype="OrbitResponse*",
        route={"method": "GET", "path": "/", "has_limit": True})])),
        "V-16", "E_SCHEMA", "a limit must declare a positive rate and window")
    add("x-route-nul", jd(DOC([FN("route_one", [], [], rtype="OrbitResponse*",
        route={"method": "GET", "path": "/a\0b"})])),
        "V-16", "E_SCHEMA", "a route path cannot contain a NUL byte")
    # D-M1-146: a route service with migrations links the DB archive and
    # builds (ok-route-database in the accept set), so this section has no
    # database-service refusal left.
    add("x-duplicate-key",
        jd(DOC()).replace(b'{"irVersion":"1",', b'{"irVersion":"1","irVersion":"1",', 1),
        "R6 strictness", "E_DUPLICATE", "duplicate object keys are rejected")
    add("x-duplicate-label",
        jd(DOC([MAIN([I("label", -1, Lab(1)), I("label", -1, Lab(1)), I("jump", -1, Lab(1))])])),
        "R6 strictness", "E_DUPLICATE", "one label number per function")

    # ---- D-M1-10: the map family stays closed (docs/DECISIONS.md) ------------
    add("x-map-create",
        jd(DOC([MAIN([I("map_create", 0, Int(8)), I("ret", -1, Int(0))], ["map"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_create: no producer; 1-arg lowering vs arena+value_size")
    add("x-map-set",
        jd(DOC([MAIN([I("map_set", 3, Reg(0), Reg(1), Reg(2)), I("ret", -1, Int(0))],
                     ["map", "string", "string", "result"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_set: no producer; a live map value needs U-04 (arena prepend)")
    add("x-map-get",
        jd(DOC([MAIN([I("map_get", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                     ["map", "string", "result"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_get: no producer; a live map value needs U-04 (arena prepend)")
    add("x-map-has",
        jd(DOC([MAIN([I("map_has", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                     ["map", "string", "bool"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_has: needs a map; creation depends on U-04 (arena prepend)")
    add("x-map-delete",
        jd(DOC([MAIN([I("map_delete", 3, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                     ["map", "string", "void"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_delete: producer dest register is never declared")
    add("x-map-keys",
        jd(DOC([MAIN([I("map_keys", 1, Reg(0)), I("ret", -1, Int(0))],
                     ["map", "list"])])),
        "D-M1-10", "E_UNSUPPORTED",
        "map_keys: 1-arg lowering vs (map, arena)")

    # ---- D-M1-11: model constructors + field access stay inside the ----------
    # ---- measured int/bool/float/string field subset (docs/DECISIONS.md) -----
    box = {"name": "Box", "fields": [{"name": "n", "typeName": "int"}],
           "typeParams": []}
    pair = [{"name": "A", "fields": [{"name": "f", "typeName": "int"}],
             "typeParams": []},
            {"name": "B", "fields": [{"name": "g", "typeName": "int"}],
             "typeParams": []}]

    mod = MOD([MAIN([I("load_const", 0, Int(1)),
                     I("load_field", 1, Reg(0), Sym("Box.n")),
                     I("ret", -1, Int(0))], ["int", "int"])])
    mod["models"] = [box]
    add("x-load-field-nonmodel-base", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "load_field receiver must be a model register")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Box"), Int(1)),
                     I("load_field", 1, Reg(0), Sym("Box.missing")),
                     I("ret", -1, Int(0))], ["Box", "int"])])
    mod["models"] = [box]
    add("x-field-missing-field", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "field reference must exist in the owner model")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("A"), Int(1)),
                     I("load_field", 1, Reg(0), Sym("B.g")),
                     I("ret", -1, Int(0))], ["A", "int"])])
    mod["models"] = list(pair)
    add("x-field-owner-mismatch", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "field reference owner must match the receiver type")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Box"), Int(1)),
                     I("load_field", 1, Reg(0), Sym("Box.n")),
                     I("ret", -1, Int(0))], ["Box", "string"])])
    mod["models"] = [box]
    add("x-load-field-dest-mismatch", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "load_field destination type must equal the field type")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Box"), Int(1)),
                     I("store_field", 1, Reg(0), Sym("Box.n"), Int(5)),
                     I("ret", -1, Int(0))], ["Box", "int"])])
    mod["models"] = [box]
    add("x-store-field-with-dest", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "store_field does not write a destination")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("arg", -1, Int(2)),
                     I("call", 0, Str("Box"), Int(2)),
                     I("ret", -1, Int(0))], ["Box"])])
    mod["models"] = [box]
    add("x-ctor-arity-mismatch", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "constructor arity equals the model field count")

    mod = MOD([MAIN()])
    mod["models"] = [{"name": "Box",
                      "fields": [{"name": "p", "typeName": "Ghost"}],
                      "typeParams": []}]
    add("x-model-field-unsupported-type", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN",
        "a field naming no declared type stays refused (list fields since D-M1-39, "
        "model and union fields since D-M1-56)")

    mod = MOD([MAIN()])
    mod["models"] = [box, dict(box)]
    add("x-duplicate-model-name", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "E_DUPLICATE", "duplicate model name")

    mod = MOD([MAIN(), ZERO()])
    mod["models"] = [{"name": "zero", "fields": [], "typeParams": []}]
    add("x-model-function-collision", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "E_DUPLICATE", "model name collides with a function name")

    mod = MOD([MAIN([I("load_field", 0, Reg(0), Int(0)),
                     I("ret", -1, Reg(0))], ["int"])])
    mod["models"] = [box]
    add("x-field-ref-kind", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "E_SCHEMA", "field reference is a Symbol or String")

    mod = MOD([MAIN([I("call", 0, Str("Nope"), Int(0)),
                     I("ret", -1, Reg(0))], ["int"])])
    add("x-ctor-unknown-model", jd({"irVersion": "1", "module": mod}),
        "D-M1-11", "CGEN", "constructor target must be a declared model")

    # ---- D-M1-12: union tag dispatch + payload binding stay inside the ------
    # ---- measured ctor/tag/data subset (docs/DECISIONS.md) -------------------
    def utype(name, variants, rich):
        return {"name": name, "kind": "union_type", "variants": list(variants),
                "richVariants": list(rich), "methods": []}

    add("x-union-create-opcode",
        jd(DOC([MAIN([I("union_create", 0, Int(0)), I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-12", "E_UNSUPPORTED",
        "union_create: no producer; construction stays on the call lowering")
    add("x-union-switch-op",
        jd(DOC([MAIN([I("switch_op", -1, Reg(0)), I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-12", "E_UNSUPPORTED",
        "switch_op: no producer; the lowering is an empty switch skeleton")
    add("x-union-type-info",
        jd(DOC([MAIN([I("type_info", 0, Reg(0)), I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-12", "E_UNSUPPORTED",
        "type_info: no producer; the lowering is a comment only (U-12)")

    mod = MOD([MAIN()])
    mod["types"] = [utype("Shape", ["Dot"], ["float"])]
    add("x-union-payload-float", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN",
        "single float payloads truncate in the pin and stay fail-closed")

    mod = MOD([MAIN()])
    mod["types"] = [utype("Shape", ["Many"], ["int\tint\tint\tint\tint"])]
    add("x-union-payload-arity", jd({"irVersion": "1", "module": mod}),
        "D-M1-74", "CGEN", "five payloads are beyond the measured pack subset")

    mod = MOD([MAIN()])
    mod["types"] = [{"name": "Color", "kind": "sum",
                     "variants": ["Red", "Green"], "richVariants": ["", ""],
                     "methods": []}]
    add("x-union-kind-sum", jd({"irVersion": "1", "module": mod}),
        "D-M1-35", "CGEN",
        "kind sum is not lowered; enumeration and union_type are the named kinds")

    mod = MOD([MAIN([I("arg", -1, Int(1)),
                     I("call", 0, Str("Dot"), Int(1)),
                     I("decl_var", -1, Str("d"), Reg(0)),
                     I("load_var", 1, Str("d")),
                     I("union_get_tag", 2, Reg(1)),
                     I("ret", -1, Reg(2))], ["void*", "void*", "bool"])])
    mod["types"] = [utype("Shape", ["Dot"], ["int"])]
    add("x-union-get-tag-dest-bool", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN", "union_get_tag destination must be int")

    add("x-union-get-tag-src-int",
        jd(DOC([MAIN([I("load_const", 0, Int(3)),
                      I("union_get_tag", 1, Reg(0)),
                      I("ret", -1, Reg(1))], ["int", "int"])])),
        "D-M1-12", "CGEN",
        "union_get_tag source must be a void* cell pointer")

    mod = MOD([MAIN([I("load_var", 0, Sym("Shape_TAG_Nope")),
                     I("ret", -1, Reg(0))], ["int"])])
    mod["types"] = [utype("Shape", ["Dot"], ["int"])]
    add("x-union-tag-unknown", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN", "tag constant must name a declared variant")

    mod = MOD([MAIN([I("arg", -1, Int(1)), I("arg", -1, Str("s")),
                     I("call", 0, Str("Pair"), Int(2)),
                     I("union_get_data", 1, Reg(0)),
                     I("load_field", 2, Reg(1), Sym("Shape_Pair._9")),
                     I("ret", -1, Reg(2))], ["void*", "void*", "int"])])
    mod["types"] = [utype("Shape", ["Pair"], ["int\tstring"])]
    add("x-union-pack-missing-field", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN", "pack field index must exist in the variant")

    mod = MOD([MAIN([I("arg", -1, Int(1)),
                     I("call", 0, Str("Dot"), Int(1)),
                     I("union_get_data", 1, Reg(0)),
                     I("load_field", 2, Reg(1), Sym("Shape_Dot._0")),
                     I("ret", -1, Reg(2))], ["void*", "void*", "int"])])
    mod["types"] = [utype("Shape", ["Dot"], ["int"])]
    add("x-union-pack-single", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN",
        "single payloads are the data word, not a pack struct")

    mod = MOD([MAIN([I("arg", -1, Int(1)),
                     I("call", 0, Str("Pair"), Int(1)),
                     I("ret", -1, Reg(0))], ["void*"])])
    mod["types"] = [utype("Shape", ["Pair"], ["int\tstring"])]
    add("x-union-ctor-arity", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "CGEN",
        "constructor arity must equal the variant payload count")

    mod = MOD([MAIN()])
    mod["types"] = [utype("Shape", ["Dup", "Dup"], ["int", "int"])]
    add("x-union-duplicate-variant", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "E_DUPLICATE", "duplicate variant name in one type")

    # D-M1-12 gave a variant name one owner. D-M1-136 admits two, because the
    # language mints an instance per argument list and both `Option_int` and
    # `Option_string` declare `Some`. What stays refused is the resolution that
    # no longer exists: a bare call target naming a variant two unions declare.
    mod = MOD([MAIN([I("arg", -1, Int(1)),
                     I("call", 0, Str("Same"), Int(1)),
                     I("ret", -1, Reg(0))], ["void*"])])
    mod["types"] = [utype("A", ["Same"], ["int"]), utype("B", ["Same"], ["int"])]
    add("x-union-variant-two-types-bare-call", jd({"irVersion": "1", "module": mod}),
        "D-M1-136", "CGEN",
        "a bare variant name declared by two unions resolves to neither")

    mod = MOD([MAIN(), FN("Shape_TAG_Dot", [], [], rtype="void", extern=True)])
    mod["types"] = [utype("Shape", ["Dot"], ["int"])]
    add("x-union-tag-collision", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "E_DUPLICATE", "tag constant collides with a function name")

    mod = MOD([MAIN()])
    mod["types"] = [utype("Shape", ["A", "B"], ["int"])]
    add("x-union-rich-lengths", jd({"irVersion": "1", "module": mod}),
        "D-M1-12", "E_SCHEMA",
        "variants and richVariants must have equal lengths")

    # ---- D-M1-13: alloc/free stay outside the native subset ------------------
    add("x-alloc-opcode",
        jd(DOC([MAIN([I("alloc", 0, Int(8)), I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-13", "E_UNSUPPORTED",
        "alloc: no producer; the raw pointer result has no consumer in the subset")
    add("x-free-opcode",
        jd(DOC([MAIN([I("free", -1), I("ret", -1, Int(0))])])),
        "D-M1-13", "E_UNSUPPORTED",
        "free: no producer; the lowering is a comment only, not semantics (U-09)")

    # ---- D-M1-14: function values and indirect calls -------------------------
    def inc_fn():
        return FN("inc", [I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
                          I("add", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
                  ["int", "int", "int"], params=["x"], ptypes=["int"])

    add("x-fn-value-unknown",
        jd(DOC([MAIN([I("decl_var", -1, Sym("f"), Sym("nosuch"))] + base_instrs())])),
        "D-M1-14", "CGEN", "symbol initializer must name a module function")
    add("x-fn-value-main",
        jd(DOC([MAIN([I("decl_var", -1, Sym("f"), Sym("main"))] + base_instrs())])),
        "D-M1-14", "CGEN", "main is an entry point, never a function value (n77)")
    add("x-fn-value-void-signature",
        jd(DOC([MAIN([I("decl_var", -1, Sym("g"), Sym("sink"))] + base_instrs()),
                FN("sink", [], [], rtype="void", extern=True)])),
        "D-M1-14", "CGEN", "only the scalar signature spellings are admitted")
    add("x-fn-value-dest-type",
        jd(DOC([inc_fn(), MAIN([I("load_const", 0, Sym("inc")),
                                I("ret", -1, Reg(0))])])),
        "D-M1-14", "CGEN", "the spelling must equal the destination register type")
    add("x-fn-callee-not-fn",
        jd(DOC([MAIN([I("load_const", 0, Int(5)),
                      I("call", 1, Reg(0), Int(0)),
                      I("ret", -1, Reg(1))], Types(3))])),
        "D-M1-14", "CGEN", "an indirect callee register must carry a fn(...) spelling")
    add("x-fn-arity-pending",
        jd(DOC([inc_fn(), MAIN([I("decl_var", -1, Sym("f"), Sym("inc")),
                                I("call", 1, Reg(0), Int(2)),
                                I("load_var", 0, Sym("f")),
                                I("load_const", 2, Int(0)),
                                I("ret", -1, Reg(2))],
                               ["fn(int)->int", "int", "int"])])),
        "V-13", "E_SCHEMA", "call consumes at most the pending argument count")
    add("x-fn-arity-signature",
        jd(DOC([inc_fn(), MAIN([I("decl_var", -1, Sym("f"), Sym("inc")),
                                I("arg", -1, Int(2)), I("arg", -1, Int(3)),
                                I("load_var", 0, Sym("f")),
                                I("call", 1, Reg(0), Int(2)),
                                I("load_const", 2, Int(0)),
                                I("ret", -1, Reg(2))],
                               ["fn(int)->int", "int", "int"])])),
        "D-M1-14", "CGEN", "arity must equal the spelling's parameter count")
    add("x-fn-arg-type",
        jd(DOC([inc_fn(), MAIN([I("decl_var", -1, Sym("f"), Sym("inc")),
                                I("arg", -1, Flt(1.5)),
                                I("load_var", 0, Sym("f")),
                                I("call", 1, Reg(0), Int(1)),
                                I("load_const", 2, Int(0)),
                                I("ret", -1, Reg(2))],
                               ["fn(int)->int", "int", "int"])])),
        "D-M1-14", "CGEN", "each pending argument must match its parameter token")
    add("x-fn-dest-mismatch",
        jd(DOC([inc_fn(), MAIN([I("decl_var", -1, Sym("f"), Sym("inc")),
                                I("arg", -1, Int(41)),
                                I("load_var", 0, Sym("f")),
                                I("call", 1, Reg(0), Int(1)),
                                I("load_const", 2, Int(0)),
                                I("ret", -1, Reg(2))],
                               ["fn(int)->int", "bool", "int"])])),
        "D-M1-14", "CGEN", "the destination must match the spelling's return token")
    add("x-fn-store-symbol",
        jd(DOC([MAIN([I("store_var", -1, Sym("h"), Sym("inc"))] + base_instrs())])),
        "D-M1-14", "CGEN",
        "only decl_var takes a Symbol initializer; a rebinding loads a register first")
    add("x-fn-return-boundary",
        jd(DOC([MAIN(), FN("badret", [I("ret")], [], rtype="fn(int)->int")])),
        "D-M1-14", "CGEN", "functions never return function values in M1")
    add("x-fn-type-spelling",
        jd(DOC([MAIN([I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                     ["fn(int->int"])])),
        "D-M1-14", "CGEN", "register fn(...) types must be well-formed spellings")
    add("x-fn-type-nonscalar",
        jd(DOC([MAIN([I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                     ["fn(list)->int"])])),
        "D-M1-14", "CGEN", "only scalar parameter and return tokens are admitted")

    # ---- D-M1-18: the builder's direct-call form (O1 String = named call) ----
    # The pinned builder writes the callee name as a String target (spec 3.1
    # step 2) and always allocates a `void`-typed destination for a void callee
    # (step 7 says the destination is optional, not forbidden). Both facts come
    # from the language-emitted corpus; the rejections below keep every other
    # shape fail-closed.
    def one_arg_fn():
        return FN("one", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))],
                  ["int"], params=["a"], ptypes=["int"])

    add("x-call-string-target-arity",
        jd(DOC([one_arg_fn(), MAIN([I("arg", -1, Int(1)), I("arg", -1, Int(2)),
                                    I("call", 0, Str("one"), Int(2)),
                                    I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-18", "CGEN",
        "a String target naming a function is a named call: arity must match")
    add("x-call-string-target-arg-type",
        jd(DOC([one_arg_fn(), MAIN([I("arg", -1, Str("x")),
                                    I("call", 0, Str("one"), Int(1)),
                                    I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-18", "CGEN",
        "each pending argument must match the declared parameter type")
    add("x-call-string-target-dest",
        jd(DOC([one_arg_fn(), MAIN([I("arg", -1, Int(1)),
                                    I("call", 1, Str("one"), Int(1)),
                                    I("load_const", 0, Int(0)),
                                    I("ret", -1, Reg(0))], ["int", "bool"])])),
        "D-M1-18", "CGEN",
        "the destination must match the return type of the String-named callee")
    add("x-call-string-target-main",
        jd(DOC([MAIN([I("call", 0, Str("main"), Int(0)),
                      I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-18", "CGEN",
        "main is an entry point, never a String call target either")
    add("x-call-void-dest-type",
        jd(DOC([ZERO(), MAIN([I("call", 0, Str("zero"), Int(0)),
                              I("ret", -1, Int(0))], ["int"])])),
        "D-M1-18", "CGEN",
        "a void call may only carry a void-typed destination, never a value")

    # ---- D-M1-19: the literal forms the builder writes -----------------------
    # Spec 2.1 has no dedicated constructor for bool and float literals: the
    # pinned builder renders them as raw `Sym` text ("true", "2.5e3"), and it
    # inlines a literal initializer in decl_var (buildVarDecl). The text
    # grammar decides (a fraction or an exponent is required), the literal
    # still has to match the destination type, and every other shape keeps
    # failing closed.
    add("x-sym-literal-float-dest-type",
        jd(DOC([MAIN([I("load_const", 0, Sym("1.5")),
                      I("ret", -1, Int(0))], ["int"])])),
        "D-M1-19", "CGEN",
        "a float literal in Sym text must still match the register type")
    add("x-sym-literal-bool-dest-type",
        jd(DOC([MAIN([I("load_const", 0, Sym("true")),
                      I("ret", -1, Int(0))], ["float"])])),
        "D-M1-19", "CGEN",
        "a bool literal in Sym text must still match the register type")
    add("x-sym-literal-not-finite",
        jd(DOC([MAIN([I("load_const", 0, Sym("1e999")),
                      I("ret", -1, Int(0))], ["float"])])),
        "D-M1-19", "CGEN",
        "numeric Sym text whose value is not finite is rejected (spec V-08)")
    add("x-sym-integer-text-is-a-symbol",
        jd(DOC([MAIN([I("load_const", 0, Sym("7")),
                      I("ret", -1, Int(0))], ["int"])])),
        "D-M1-19", "CGEN",
        "a bare integer is not a float literal: it stays a function value")
    add("x-decl-var-literal-type",
        jd(DOC([MAIN([I("decl_var", -1, Sym("a"), Int(1)),
                      I("decl_var", -1, Sym("a"), Str("x")),
                      I("ret", -1, Int(0))])])),
        "D-M1-19", "CGEN",
        "a local keeps the type of its first decl_var initializer")

    # ---- D-M1-20: the slots the builder serialized before it could type them -
    # Spec 2.3 makes registerTypes advisory: the pinned builder writes
    # `unknown` for a slot it has not typed yet (it serializes before
    # inferRegisterTypes), and the language backend recovers the slot from
    # the defining instruction. R6 mirrors those rules for the opcodes in the
    # native subset and keeps failing closed wherever a rule cannot decide.
    add("x-infer-arith-unknown-operand",
        jd(DOC([MAIN([I("load_const", 0, Int(1)),
                      I("add", 2, Reg(1), Reg(0)),
                      I("ret", -1, Int(0))],
                     ["int", "unknown", "unknown"])])),
        "D-M1-20", "CGEN",
        "an arithmetic slot with an untyped operand is never guessed")
    add("x-infer-unresolved-call",
        jd(DOC([MAIN([I("call", 0, Sym("nosuchfn"), Int(0)),
                      I("ret", -1, Int(0))], ["unknown"])])),
        "D-M1-20", "CGEN",
        "a call whose target is not declared in the module stays unknown")
    add("x-infer-unknown-load-var",
        jd(DOC([MAIN([I("load_var", 0, Sym("nosuchlocal")),
                      I("ret", -1, Int(0))], ["unknown"])])),
        "D-M1-20", "CGEN",
        "a load_var of an undeclared name stays unknown")
    add("x-infer-result-unwrap",
        jd(DOC([MAIN([I("result_unwrap", 0, Reg(1)),
                      I("ret", -1, Reg(0))], ["unknown", "result"])])),
        "D-M1-20", "CGEN",
        "an unwrap read by anything but a local's decl_var stays unknown (D-M1-43)")

    # ---- D-M1-84: a `void*` slot is recovered like an `unknown` one ----------
    # Since D-F0-18 the emitter writes `void*` where it wrote `unknown`, and
    # the C backend converts at the use with casts through uintptr_t. A word
    # moves between an int and a pointer; a bool, float or result does not.
    def ID_PTR():
        return FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["void*"],
                  rtype="void*", params=["x"], ptypes=["void*"])

    def TAKES(name, ptype, rtype, reg_type):
        return FN(name, [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], [reg_type],
                  rtype=rtype, params=["x"], ptypes=[ptype])

    add("x-voidptr-retype-unresolved",
        jd(DOC([MAIN([I("load_var", 0, Sym("nosuchlocal")),
                      I("ret", -1, Int(0))], ["void*"])])),
        "D-M1-84", "CGEN",
        "a void* load_var of an undeclared name has no type to take and stays refused")
    add("x-voidptr-arg-bool-param",
        jd(DOC([ID_PTR(), TAKES("takes_bool", "bool", "bool", "bool"),
                MAIN([I("arg", -1, Int(1)),
                      I("call", 0, Str("id"), Int(1)),
                      I("arg", -1, Reg(0)),
                      I("call", 1, Str("takes_bool"), Int(1)),
                      I("ret", -1, Int(0))], ["void*", "bool"])])),
        "D-M1-84", "CGEN",
        "a void* word is not converted to a bool parameter")
    add("x-bool-arg-voidptr-param",
        jd(DOC([ID_PTR(),
                MAIN([I("load_const", 0, Bool(True)),
                      I("arg", -1, Reg(0)),
                      I("call", 1, Str("id"), Int(1)),
                      I("ret", -1, Int(0))], ["bool", "void*"])])),
        "D-M1-84", "CGEN",
        "a bool register is not converted to a void* parameter")

    # ---- D-M1-85: the six bitwise opcodes (IR_SPEC 1.3) ----------------------
    # Operands and destination are int. Anything else is a type the C casts
    # through uintptr_t would accept and R6 has no measured lowering for.
    add("x-bitwise-float-operand",
        jd(DOC([MAIN([I("load_const", 0, Sym("1.5")),
                      I("load_const", 1, Sym("2.5")),
                      I("bit_and", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))], ["float", "float", "int"])])),
        "D-M1-85", "CGEN",
        "bit_and takes int operands; a float is refused")
    add("x-shift-bool-destination",
        jd(DOC([MAIN([I("shl", 0, Int(1), Int(2)),
                      I("ret", -1, Int(0))], ["bool"])])),
        "D-M1-85", "CGEN",
        "a shift writes an int; a bool destination is refused")
    add("x-bit-not-string-operand",
        jd(DOC([MAIN([I("load_const", 0, Str("a")),
                      I("bit_not", 1, Reg(0)),
                      I("ret", -1, Int(0))], ["string", "int"])])),
        "D-M1-85", "CGEN",
        "bit_not takes an int operand; a string is refused")

    # ---- D-M1-86: object literals and keyed reads (IR_SPEC 1.4, 3.3) ---------
    def OBJ_EXTERNS():
        return [FN("orbit_object_create", [], [], rtype="object", extern=True),
                FN("orbit_object_set_int", [], [], rtype="void", extern=True,
                   params=["o", "key", "v"], ptypes=["object", "string", "int"])]

    def OBJ_MAIN(read, types):
        return MAIN([I("call", 0, Str("orbit_object_create"), Int(0)),
                     I("arg", -1, Reg(0)), I("arg", -1, Str("n")), I("arg", -1, Int(5)),
                     I("call", -1, Str("orbit_object_set_int"), Int(3)),
                     read, I("ret", -1, Int(0))], types)

    add("x-object-read-result-destination",
        jd(DOC(OBJ_EXTERNS() + [OBJ_MAIN(I("load_field", 1, Reg(0), Str("n")),
                                         ["object", "result"])])),
        "D-M1-86", "CGEN",
        "no getter returns a result; the destination type names the getter")
    add("x-object-read-empty-key",
        jd(DOC(OBJ_EXTERNS() + [OBJ_MAIN(I("load_field", 1, Reg(0), Str("")),
                                         ["object", "int"])])),
        "D-M1-86", "CGEN",
        "a key without text has no spelling the getter can take")
    add("x-object-extern-other-symbol",
        jd(DOC([FN("orbit_object_other", [], [], rtype="void", extern=True,
                   params=["o"], ptypes=["object"]),
                MAIN()])),
        "D-M1-86", "CGEN",
        "an object-typed extern parameter is admitted for the creator and setters only")

    # ---- D-M1-87: the database variant of the runtime ------------------------
    # A module that declares an orbit_db_* extern links the DB archive and opens
    # the database in main. D-M1-92: its migrations run after the model tables.
    # D-M1-137 moved a module whose only database use is its migrations from a
    # refusal to `ok-db-migrations-only`, so this section has no rejection left.

    # ---- D-M1-88: a result unwrapped into a list -----------------------------
    add("x-result-unwrap-bool-destination",
        jd(DOC([MAIN([I("result_ok", 0, Int(1)),
                      I("result_unwrap", 1, Reg(0)),
                      I("ret", -1, Int(0))], ["result", "bool"])])),
        "D-M1-88", "CGEN",
        "an unwrap writes int, float, string or list; a bool destination is refused")

    # ---- D-M1-89: an untyped element bound to a local ------------------------
    add("x-opaque-local-disagreeing-loads",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=0),
                      I("load_const", 1, Int(0)),
                      I("list_get", 2, Reg(0), Reg(1), ek=0),
                      I("decl_var", -1, Sym("b"), Reg(2)),
                      I("load_var", 3, Sym("b")),
                      I("load_var", 4, Sym("b")),
                      I("ret", -1, Int(0))],
                     ["list", "int", "void*", "int", "string"])])),
        "D-M1-89", "CGEN",
        "loads of the bound local that disagree leave the word untyped and refused")

    # ---- D-M1-90: an untyped element used as a list or in int arithmetic -----
    add("x-opaque-word-add-string-destination",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=0),
                      I("load_const", 1, Int(0)),
                      I("list_get", 2, Reg(0), Reg(1), ek=0),
                      I("add", 3, Reg(2), Str("x")),
                      I("ret", -1, Int(0))],
                     ["list", "int", "void*", "string"])])),
        "D-M1-90", "CGEN",
        "a word added into a string is not int arithmetic and keeps its void* type")

    # ---- D-M1-91: word arithmetic and a printed word -------------------------
    def ID_VOIDPTR():
        return FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["void*"],
                  rtype="void*", params=["x"], ptypes=["void*"])

    add("x-word-arith-bool-operand",
        jd(DOC([ID_VOIDPTR(),
                MAIN([I("arg", -1, Int(1)),
                      I("call", 0, Str("id"), Int(1)),
                      I("load_const", 1, Bool(True)),
                      I("add", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["void*", "bool", "void*"])])),
        "D-M1-91", "CGEN",
        "a bool is neither an int nor a word: the sum keeps no measured conversion")
    add("x-word-div-word-destination",
        jd(DOC([ID_VOIDPTR(),
                MAIN([I("arg", -1, Int(8)),
                      I("call", 0, Str("id"), Int(1)),
                      I("arg", -1, Int(2)),
                      I("call", 1, Str("id"), Int(1)),
                      I("div", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["void*", "void*", "void*"])])),
        "D-M1-91", "CGEN",
        "div and mod over words are not admitted: the pin divides signed ints, not words")

    # ---- D-M1-93: an int register copied into a float register -------------
    add("x-copy-bool-into-float",
        jd(DOC([MAIN([I("load_const", 0, Bool(True)),
                      I("copy", 1, Reg(0)),
                      I("ret", -1, Int(0))],
                     ["bool", "float"])])),
        "D-M1-93", "CGEN",
        "only an int widens into a float: a bool has no measured conversion")

    # ---- D-M1-15: globals hold literals, never register words ----------------
    mod = MOD([MAIN()])
    mod["globals"] = [{"name": "G", "value": Reg(0), "typeName": "int"}]
    add("x-global-register", jd({"irVersion": "1", "module": mod}),
        "D-M1-15", "CGEN",
        "a global with an ir_register value has no producer; literals only")

    # ---- D-M1-16: spec edge cases E-03/E-04/E-06 stay fail-closed ------------
    # The spec edge table says "accept" for all three; R6 keeps its native
    # subset and pins the rejections (see DECISIONS.md D-M1-16 and D-M1-09).
    # D-M1-30 supersedes D-M1-16/E-04 for the create: elemKind 0 is the
    # runtime's own OPAQUE state (collections.c:170), the first typed write
    # adopts the kind (:102-116) and a read accepts an opaque list (:118-128).
    # What stays out is kind 5 (ref), which has no native slot decoder, and the
    # opaque accessor: kind 0 is admitted at the create only.
    add("x-list-create-kind-ref",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=5),
                      I("load_const", 1, Int(7)),
                      I("list_push", 2, Reg(0), Reg(1), ek=5),
                      I("ret", -1, Int(0))], ["list", "int", "void"])])),
        "D-M1-57", "CGEN",
        "a ref list (elemKind 5, D-M1-57) takes pointer words; an int push is refused")
    add("x-list-get-ref-into-int",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=5),
                      I("load_const", 1, Int(0)),
                      I("list_get", 2, Reg(0), Reg(1), ek=5),
                      I("ret", -1, Reg(2))], ["list", "int", "int"])])),
        "D-M1-57", "CGEN", "a ref read into an int destination is refused")
    # D-M1-58 admits untyped reads and writes of int, string and pointer
    # words; a bool or float through the bare word stays refused.
    add("x-list-get-kind-opaque",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1)),
                      I("load_const", 1, Int(0)),
                      I("list_get", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["list", "int", "bool"])])),
        "D-M1-58", "CGEN",
        "an untyped read into a bool has no measured conversion")
    add("x-list-set-kind-opaque",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1)),
                      I("load_const", 1, Int(0)),
                      I("load_const", 2, Sym("true")),
                      I("list_set", -1, Reg(0), Reg(1), Reg(2)),
                      I("ret", -1, Int(0))],
                     ["list", "int", "bool"])])),
        "D-M1-58", "CGEN",
        "an untyped write of a bool has no measured conversion")
    add("x-list-push-kind-opaque",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1)),
                      I("load_const", 1, Flt(1.5)),
                      I("list_push", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["list", "float", "void"])])),
        "D-M1-58", "CGEN",
        "an untyped push of a float has no measured conversion")
    # D-M1-31 pins the comparison arms (c_backend.orb:2747-2812): a string
    # against a number is the pin's word fallthrough, a bool is a number, but
    # a float still needs both sides typed float and a string has no
    # relational arm. These two cases are the boundaries, not the rule.
    add("x-compare-float-int",
        jd(DOC([MAIN([I("load_const", 0, Flt(1.5)),
                      I("load_const", 1, Int(2)),
                      I("eq", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["float", "int", "bool"])])),
        "D-M1-31", "CGEN",
        "a float compared with an int stays out: the emitter has no conversion")
    add("x-relational-string",
        jd(DOC([MAIN([I("load_const", 0, Str("a")),
                      I("load_const", 1, Str("b")),
                      I("lt", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))],
                     ["string", "string", "bool"])])),
        "D-M1-31", "CGEN",
        "the relational ops have no string arm; only eq/ne compare words")
    add("x-list-get-kind-ref",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=1),
                      I("load_const", 1, Int(0)),
                      I("list_get", 2, Reg(0), Reg(1), ek=5),
                      I("ret", -1, Int(0))],
                     ["list", "int", "unknown"])])),
        "D-M1-16", "CGEN",
        "E-03: elemKind 5 keeps ref types unknown/void*, outside the subset")
    add("x-print-two-args",
        jd(DOC([MAIN([I("arg", -1, Str("a")), I("arg", -1, Str("b")),
                      I("call", -1, Sym("orbit_print"), Int(2)),
                      I("load_const", 0, Int(0)),
                      I("ret", -1, Reg(0))]),
                FN("orbit_print", [], [], rtype="void", extern=True,
                   params=["s"], ptypes=["string"])])),
        "D-M1-16", "CGEN",
        "E-06: multi-argument print has no producer (sema E1003) and no lowering")

    # ---- D-M1-21: the inline literal operand form of the operations ---------
    # The pinned builder writes a literal straight into the operand of
    # add/sub/mul/div/mod/eq/ne/lt/le/gt/ge instead of loading it into a
    # register (2661 operands across 79/94 documents, kinds Int/String/Bool).
    # R6 materializes each admitted one into a reserved scratch slot. Nothing
    # outside that measured set is admitted, and admitting the form never
    # admits a mismatched type.
    add("x-lit-float-operand",
        jd(DOC([MAIN([I("load_const", 0, Int(1)),
                      I("add", 1, Reg(0), Flt(1.5)),
                      I("ret", -1, Reg(1))], ["int", "int"])])),
        "D-M1-21", "CGEN",
        "a float literal operand has no producer in the pinned builder")
    add("x-lit-and-op-operand",
        jd(DOC([MAIN([I("load_const", 0, Sym("true")),
                      I("and_op", 1, Reg(0), Bool(False)),
                      I("ret", -1, Reg(1))], ["bool", "bool"])])),
        "D-M1-21", "CGEN",
        "an inline literal outside the measured operation set still fails closed")
    add("x-lit-type-mismatch",
        jd(DOC([MAIN([I("load_const", 0, Int(1)),
                      I("add", 1, Reg(0), Str("x")),
                      I("ret", -1, Reg(1))], ["int", "int"])])),
        "D-M1-21", "CGEN",
        "admitting the operand form does not admit a mismatched literal type")

    # ---- D-M1-22: a parameter read by name is function-scoped ---------------
    # The pinned builder binds every parameter with `arg` and reads it in the
    # body with `load_var <name>`: the backend types that read from paramTypes
    # (c_backend.orb:777-802) and its `arg` emits the parameter itself
    # (:2860-2873). Admitting the read makes no name global, guesses no type,
    # and rescues no undeclared name.
    add("x-load-var-foreign-param",
        jd(DOC([FN("other", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))],
                   ["int"], params=["x"], ptypes=["int"]),
                FN("takes", [I("arg", 0, Int(0)),
                             I("load_var", 1, Sym("x")),
                             I("ret", -1, Reg(1))],
                   ["int", "int"], params=["y"], ptypes=["int"]),
                MAIN([I("load_const", 0, Int(7)), I("ret", -1, Reg(0))],
                     ["int"])])),
        "D-M1-22", "CGEN",
        "a parameter name is scoped to its own function; another's is not guessed")
    add("x-load-var-param-mismatch",
        jd(DOC([FN("takes", [I("arg", 0, Int(0)),
                             I("load_var", 1, Sym("y")),
                             I("ret", -1, Reg(1))],
                   ["int", "float"], params=["y"], ptypes=["int"]),
                MAIN([I("load_const", 0, Int(7)), I("ret", -1, Reg(0))],
                     ["int"])])),
        "D-M1-22", "CGEN",
        "loading a parameter into a differently typed register is refused")

    # ---- D-M1-32: a list spelling is the list pointer ----------------------
    # Every list spelling maps to one C type (c_backend.orb:471-497), so a
    # parameter may say `list<int>`. The rule is about the base: `map<...>` is a
    # different base and a different C type, and R6 has none.
    add("x-param-map-spelling",
        jd(DOC([FN("count", [I("arg", 0, Int(0)),
                             I("load_const", 1, Int(0)),
                             I("ret", -1, Reg(1))],
                   ["list", "int"], params=["m"], ptypes=["map<string, int>"]),
                MAIN([I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                     ["int"])])),
        "D-M1-32", "CGEN",
        "only a list spelling is the list type; a map parameter stays unsupported")
    # An extern prototype is a C declaration: R6 types it from the scalar
    # subset and does not lower a list there (no corpus extern takes one).
    add("x-extern-list-param",
        jd(DOC([FN("peek", [I("ret")], [], rtype="void", extern=True,
                   params=["xs"], ptypes=["list<int>"]),
                MAIN([I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                     ["int"])])),
        "D-M1-32", "CGEN",
        "an extern parameter stays scalar; a list is not lowered there")

    # ---- D-M1-33: a top-level constant is a #define ------------------------
    # c_backend.orb:398-401 writes `#define NAME <text>` for every global and
    # :1647-1651 renders the value's String payload verbatim, so the text is the
    # type. The builder writes "unknown" for a type it cannot tell; a decimal
    # integer text is an int. Any other text stays outside the subset.
    add("x-global-unknown-text",
        jd(DOC([MAIN()], globals_=[G("TEXT", "unknown", Str("hide"))])),
        "D-M1-33", "CGEN",
        "an unknown-typed global is an int only when its text is a decimal integer")
    add("x-global-declared-string",
        jd(DOC([MAIN()], globals_=[G("GREETING", "string", Str("hi"))])),
        "D-M1-33", "CGEN",
        "a declared non-scalar global type is still refused, whatever the text")
    add("x-global-int-overflow",
        jd(DOC([MAIN()], globals_=[G("BIG", "unknown", Str("9223372036854775808"))])),
        "D-M1-33", "CGEN",
        "a decimal text outside int64 is refused, never clamped")
    add("x-global-int-underflow",
        jd(DOC([MAIN()], globals_=[G("SMALL", "unknown", Str("-9223372036854775809"))])),
        "D-M1-33", "CGEN",
        "a negative decimal text outside int64 is refused on the same parse")

    # ---- D-M1-23: a string `add` concatenates and spreads -------------------
    # The pinned backend turns `add` into orbit_string_concat whenever either
    # operand is a string operand (c_backend.orb:2664-2670) and stringifies each
    # side on its own (:4341-4378, :3881-3908). The spread side must therefore
    # be a scalar a converter covers, the result is always a string, and the
    # Float literal of D-M1-21 is still not something the builder emits into an
    # operand. Each delta below breaks exactly one of those.
    add("x-add-spread-dest",
        jd(DOC([MAIN([I("load_const", 0, Str("n=")),
                      I("load_const", 1, Int(7)),
                      I("add", 2, Reg(0), Reg(1)),
                      I("load_const", 3, Int(0)),
                      I("ret", -1, Reg(3))],
                     ["string", "int", "int", "int"])])),
        "D-M1-23", "CGEN",
        "spreading a scalar into a string add requires a string destination")
    add("x-add-spread-pointer",
        jd(DOC([MAIN([I("load_const", 0, Str("v=")),
                      I("add", 1, Reg(0), Reg(2)),
                      I("ret", -1, Int(0))],
                     ["string", "string", "void*"])])),
        "D-M1-23", "CGEN",
        "a pointer operand has no measured converter and is never spread: the destination is a string, so the scalar guard is the only clause that can refuse")
    add("x-add-spread-float-literal",
        jd(DOC([MAIN([I("load_const", 0, Str("f=")),
                      I("add", 1, Reg(0), Flt(1.5)),
                      I("ret", -1, Int(0))], ["string", "unknown"])])),
        "D-M1-23", "CGEN",
        "a float literal spread operand stays outside the measured builder output")
    add("x-add-string-dest",
        jd(DOC([MAIN([I("load_const", 0, Str("a")),
                      I("load_const", 1, Str("b")),
                      I("add", 2, Reg(0), Reg(1)),
                      I("load_const", 3, Int(0)),
                      I("ret", -1, Reg(3))],
                     ["string", "string", "int", "int"])])),
        "D-M1-23", "CGEN",
        "a string add must produce a string")

    # ---- D-M1-26: the builtin `print` ---------------------------------------
    # feBuildTimeCallType types `print` void (c_backend.orb:3917) and its
    # lowering (c_backend.orb:2977-3005) intercepts the NAME before any
    # declaration, then dispatches on the one argument it consumes. The
    # destination is never stored, so it is admitted as any valid register.
    # The arity rules are the loader's (V-13/E-05) and already have their own
    # cases; what these two pin is that the admission is exactly one name in
    # exactly the String form the builder emits.
    add("x-builtin-name-outside-print",
        jd(DOC([MAIN([I("arg", -1, Int(1)),
                      I("call", -1, Str("println"), Int(1)),
                      I("load_const", 0, Int(0)),
                      I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-26", "CGEN",
        "admitting `print` by name admits no other undeclared builtin")
    add("x-print-symbol-target",
        jd(DOC([MAIN([I("arg", -1, Int(1)),
                      I("call", -1, Sym("print"), Int(1)),
                      I("load_const", 0, Int(0)),
                      I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-26", "CGEN",
        "only the String call target the builder emits is the builtin")

    # ---- D-M1-27: an enumerated runtime extern takes the arena first --------
    # The IR declaration repeats only the program-visible parameters; the
    # arena is injected for a name that is both declared and extern, never for
    # a spelling alone. An undeclared name is still an unknown target.
    add("x-arena-extern-undeclared",
        jd(DOC([MAIN([I("arg", -1, Int(1)),
                      I("call", 0, Str("orbit_int_to_string"), Int(1)),
                      I("arg", -1, Reg(0)),
                      I("call", -1, Str("print"), Int(1)),
                      I("load_const", 1, Int(0)),
                      I("ret", -1, Reg(1))], ["string", "int"])])),
        "D-M1-27", "CGEN",
        "the arena is injected only into a declared extern, not into a bare name")

    # ---- D-M1-28: a void function returns without reading its operand -------
    # Both pinned ret arms emit a bare `return;` once the return type is void
    # (c_backend.orb:3435-3445, :3466-3471), so a carried value is admitted and
    # ignored. The non-void direction is unchanged: the value must still match
    # the declared return type, and its register must still exist.
    add("x-ret-type-mismatch",
        jd(DOC([MAIN(),
                FN("f", [I("load_const", 0, Str("s")),
                         I("ret", -1, Reg(0))],
                   ["string", "int"], rtype="int")])),
        "D-M1-28", "CGEN",
        "a non-void ret still requires a value of the declared return type")

    # ---- D-M1-29: the undeclared runtime string intrinsics ------------------
    # len/at/slice are calls the builder emits as String targets without a
    # declaration; the pinned C backend resolves them through the runtime
    # headers (orbit_api.h:385-386, :411-413). The admission is that table in
    # that form, with the header's arity: a Symbol target stays a declaration
    # lookup and a wrong arity is still refused.
    add("x-intrinsic-symbol-target",
        jd(DOC([MAIN([I("load_const", 0, Str("abcdef")),
                      I("arg", -1, Reg(0)),
                      I("call", 1, Sym("orbit_string_len"), Int(1)),
                      I("load_const", 2, Int(0)),
                      I("ret", -1, Reg(2))],
                     ["string", "int", "int"])])),
        "D-M1-29", "CGEN",
        "the intrinsic table is the builder's String form, not a Symbol alias")
    add("x-intrinsic-arity",
        jd(DOC([MAIN([I("load_const", 0, Str("abc")),
                      I("load_const", 1, Int(1)),
                      I("arg", -1, Reg(0)),
                      I("arg", -1, Reg(1)),
                      I("call", 2, Str("orbit_string_len"), Int(2)),
                      I("load_const", 3, Int(0)),
                      I("ret", -1, Reg(3))],
                     ["string", "int", "int", "int"])])),
        "D-M1-29", "CGEN",
        "an intrinsic call is checked against the runtime header's arity")
    add("x-list-len-bool",
        jd(DOC([MAIN([I("load_const", 0, Bool(True)),
                      I("list_len", 1, Reg(0)),
                      I("load_const", 2, Int(0)),
                      I("ret", -1, Reg(2))],
                     ["bool", "int", "int"])])),
        "D-M1-29", "CGEN",
        "list_len still refuses a receiver that is neither a list nor a string")

    # ---- D-M1-35: an enumeration is a tag type, not a payload type ----------
    # The pinned backend emits `typedef enum { Name_TAG_Vi = i }` for an
    # `enumeration` (c_backend.orb:1692-1706) and reads no richVariants entry,
    # so a payload on an enum variant would be dropped in silence. The subset
    # refuses it, and a tag constant that names no declared variant stays an
    # undeclared symbol.
    enum_payload = DOC([MAIN([I("load_var", 0, Str("Color_TAG_Red")),
                              I("ret", -1, Reg(0))], ["int"])])
    enum_payload["module"]["types"] = [
        {"name": "Color", "kind": "enumeration",
         "variants": ["Red"], "richVariants": ["int"], "methods": []}]
    add("x-enum-payload", jd(enum_payload), "D-M1-35", "CGEN",
        "an enumeration variant carries no payload in the pinned backend")
    enum_undeclared = DOC([MAIN([I("load_var", 0, Str("Color_TAG_Purple")),
                                 I("ret", -1, Reg(0))], ["int"])])
    enum_undeclared["module"]["types"] = [
        {"name": "Color", "kind": "enumeration",
         "variants": ["Red"], "richVariants": [""], "methods": []}]
    add("x-enum-undeclared-tag", jd(enum_undeclared), "D-M1-35", "CGEN",
        "a tag constant that names no declared variant stays undeclared")

    # ---- D-M1-38: an opaque list read takes the type of its one use --------
    # elemKind 0 is orbit_list_read_word: the pinned backend keeps the word in
    # a uintptr_t register and converts it where it is used. R6 types the read
    # only when that use is the argument of a direct call to a declared
    # function whose parameter is string or int; every other use stays
    # unknown, and a declared destination must agree with the use.
    def opaque_doc(ptype, use, read_type="unknown"):
        sink = FN("sink", [I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                  ["int"], params=["v"], ptypes=[ptype])
        return DOC([sink, MAIN([I("list_create", 0, Int(8), Int(1), ek=2),
                                I("load_const", 1, Int(3)),
                                I("list_push", -1, Reg(0), Reg(1), ek=2),
                                I("load_const", 2, Int(0)),
                                I("list_get", 3, Reg(0), Reg(2), ek=0)] + use,
                               ["list", "int", "int", read_type, "int", "bool"])])
    call_sink = [I("arg", -1, Reg(3)), I("call", 4, Str("sink"), Int(1)),
                 I("ret", -1, Reg(4))]
    add("x-opaque-read-float-param", jd(opaque_doc("float", call_sink)),
        "D-M1-38", "CGEN",
        "an opaque read passed as a float is a numeric conversion the subset does not measure")
    add("x-opaque-read-compare",
        jd(opaque_doc("int", [I("ne", 5, Reg(3), Str("x")),
                              I("ret", -1, Int(0))])),
        "D-M1-38", "CGEN",
        "an opaque read compared with a string stays unknown (D-M1-51 admits an int)")
    add("x-opaque-read-two-uses",
        jd(opaque_doc("int", [I("arg", -1, Reg(3)), I("call", 4, Str("sink"), Int(1)),
                              I("arg", -1, Reg(3)), I("call", 4, Str("sink"), Int(1)),
                              I("ret", -1, Reg(4))])),
        "D-M1-38", "CGEN",
        "an opaque read with two uses has no single type to take")
    add("x-opaque-read-declared-mismatch",
        jd(opaque_doc("int", call_sink, read_type="string")),
        "D-M1-38", "CGEN",
        "a declared opaque read destination must agree with the parameter it feeds")

    # ---- D-M1-39: a list field is an OrbitList* member ----------------------
    # Every list spelling is the same C pointer (c_backend.orb:478), so a model
    # field of a list type is an 8-byte pointer member. A map field keeps its
    # spelling and stays refused, and a list field takes only a list value.
    def bag_doc(field_type, instrs, types):
        mod = MOD([MAIN(instrs, types)])
        mod["models"] = [{"name": "Bag", "fields": [{"name": "items", "typeName": field_type}],
                          "typeParams": []}]
        return {"irVersion": "1", "module": mod}
    add("x-model-map-field",
        jd(bag_doc("map<string,int>", [I("load_const", 0, Int(0)), I("ret", -1, Reg(0))],
                   ["int"])),
        "D-M1-39", "CGEN", "a map field has no native storage in the subset")
    add("x-model-list-field-store-string",
        jd(bag_doc("list<int>", [I("list_create", 0, Int(8), Int(0), ek=2),
                                 I("arg", -1, Reg(0)),
                                 I("call", 1, Str("Bag"), Int(1)),
                                 I("load_const", 2, Str("x")),
                                 I("store_field", -1, Reg(1), Sym("Bag.items"), Reg(2)),
                                 I("ret", -1, Int(0))],
                   ["list", "Bag", "string"])),
        "D-M1-39", "CGEN", "a list field takes a list value, not a string")

    # ---- D-M1-40: a model parameter is the model pointer --------------------
    # The pin passes a model as `Name*` (mapTypeToC). R6 admits a model in a
    # declared function's parameter and in an `arg`; an extern parameter and a
    # model of another name stay refused.
    def two_models(fns):
        mod = MOD(fns)
        mod["models"] = [{"name": "A", "fields": [{"name": "f", "typeName": "int"}],
                          "typeParams": []},
                         {"name": "B", "fields": [{"name": "g", "typeName": "int"}],
                          "typeParams": []}]
        return {"irVersion": "1", "module": mod}
    make_a = [I("arg", -1, Int(1)), I("call", 0, Str("A"), Int(1)), I("arg", -1, Reg(0))]
    add("x-model-param-extern",
        jd(two_models([FN("take", [], [], rtype="int", extern=True, params=["p"], ptypes=["A"]),
                       MAIN(make_a + [I("call", 1, Str("take"), Int(1)), I("ret", -1, Reg(1))],
                            ["A", "int"])])),
        "D-M1-40", "CGEN", "a model crossing into an extern is not measured")
    add("x-model-param-other-model",
        jd(two_models([FN("take", [I("load_const", 0, Int(0)), I("ret", -1, Reg(0))], ["int"],
                          params=["p"], ptypes=["B"]),
                       MAIN(make_a + [I("call", 1, Str("take"), Int(1)), I("ret", -1, Reg(1))],
                            ["A", "int"])])),
        "D-M1-40", "CGEN", "a model argument must be the parameter's model")

    # ---- D-M1-43: a result crosses a call; `try` types its unwrap -----------
    # A result-returning callee receives the caller's cell as a hidden first
    # argument. The unwrap a `try` emits takes the type of the local it
    # initializes, read off that local's load_var destinations; loads that
    # disagree leave it unknown.
    ok_fn = FN("seven", [I("result_ok", 0, Int(7)), I("ret", -1, Reg(0))], ["result"],
               rtype="result")
    add("x-unwrap-local-loads-disagree",
        jd(DOC([ok_fn, MAIN([I("call", 0, Str("seven"), Int(0)),
                             I("result_unwrap", 1, Reg(0)),
                             I("decl_var", -1, Sym("x"), Reg(1)),
                             I("load_var", 2, Sym("x")),
                             I("load_var", 3, Sym("x")),
                             I("ret", -1, Int(0))],
                            ["result", "unknown", "int", "string"])])),
        "D-M1-43", "CGEN", "an unwrap whose local is loaded as two types stays unknown")

    # ---- D-M1-55: a union return is its cell word ----------------------------
    # The pin returns a union as its cell pointer (D-M1-44 refused it). The
    # returned value must still be a void* word: an int stays refused.
    mod = MOD([FN("mk", [I("load_const", 0, Int(1)), I("ret", -1, Reg(0))], ["int"],
                  rtype="void*"),
               MAIN()])
    mod["types"] = [{"name": "Shape", "kind": "union_type", "variants": ["Dot"],
                     "richVariants": [""], "methods": []}]
    add("x-return-union-cell", jd({"irVersion": "1", "module": mod}),
        "D-M1-55", "CGEN", "a union function returning an int register is refused")

    # ---- D-M1-45: a result local is a 24-byte cell ---------------------------
    # decl_var, store_var and load_var copy the whole OrbitResult; a value of
    # another type stored into the local stays refused.
    add("x-result-local-store-int",
        jd(DOC([MAIN([I("result_ok", 0, Int(1)),
                      I("decl_var", -1, Sym("r"), Reg(0)),
                      I("load_const", 1, Int(2)),
                      I("store_var", -1, Sym("r"), Reg(1)),
                      I("ret", -1, Int(0))], ["result", "int"])])),
        "D-M1-45", "CGEN", "an int stored into a result local is refused")

    # ---- D-M1-46: a slot no instruction touches is a word -------------------
    # The builder reserves registers it never uses. One that is read but never
    # written is not dead and stays unknown.
    add("x-unknown-slot-read-unwritten",
        jd(DOC([MAIN([I("ret", -1, Reg(1))], ["int", "unknown"])])),
        "D-M1-46", "CGEN", "an unknown slot that is read is not a dead slot")

    # ---- D-M1-47: a union type is its cell pointer --------------------------
    # A declared union name in a signature or register is the D-M1-12 void*
    # cell. An extern still takes scalars only, and a payload read nobody
    # binds keeps no type.
    def shape_mod(fns):
        mod = MOD(fns)
        mod["types"] = [{"name": "Shape", "kind": "union_type", "variants": ["Dot"],
                         "richVariants": ["int"], "methods": []}]
        return {"irVersion": "1", "module": mod}
    add("x-union-param-extern",
        jd(shape_mod([FN("take", [], [], rtype="int", extern=True, params=["s"],
                         ptypes=["Shape"]), MAIN()])),
        "D-M1-47", "CGEN", "a union crossing into an extern is not measured")
    add("x-union-payload-unread",
        jd(shape_mod([MAIN([I("arg", -1, Int(4)), I("call", 0, Str("Dot"), Int(1)),
                            I("union_get_data", 1, Reg(0)),
                            I("ret", -1, Int(0))], ["Shape", "unknown"])])),
        "D-M1-47", "CGEN", "a payload read no local binds keeps no type")

    # ---- D-M1-48: a runtime extern returns a result or a list ----------------
    # A result comes back through the sret pointer ahead of the arena, so only
    # an arena-taking runtime extern is admitted; an object return stays out.
    add("x-extern-result-no-arena",
        jd(DOC([FN("my_result", [], [], rtype="result", extern=True),
                MAIN([I("call", 0, Str("my_result"), Int(0)),
                      I("ret", -1, Int(0))], ["result"])])),
        "D-M1-48", "CGEN", "a result extern outside the arena-taking runtime family is refused")
    add("x-extern-return-object",
        jd(DOC([FN("orbit_json_parse", [], [], rtype="object", extern=True, params=["t"],
                   ptypes=["string"]), MAIN()])),
        "D-M1-48", "CGEN", "an object return stays outside the subset")

    # ---- D-M1-49: a bare ret returns the zero of the type -------------------
    # The pin writes `return NULL;` for a result, which is not an OrbitResult,
    # so a bare ret in a result function stays refused.
    add("x-bare-ret-result",
        jd(DOC([FN("r", [I("ret", -1)], [], rtype="result"), MAIN()])),
        "D-M1-49", "CGEN", "a result function has no zero for a bare ret")

    # ---- D-M1-50: `Result` and `OrbitResult` are `result` --------------------
    add("x-result-spelling-other",
        jd(DOC([MAIN([I("result_ok", 0, Int(1)), I("ret", -1, Int(0))], ["RESULT"])])),
        "D-M1-50", "CGEN", "only the spellings mapTypeToC names are the result type")

    # ---- D-M1-53: a multi-payload arm reads its pack -------------------------
    # The data word is the pack pointer only when every reader is a pack
    # field reference; a part reads as its declared payload type.
    def pair_mod(fns):
        mod = MOD(fns)
        mod["types"] = [{"name": "Pair", "kind": "union_type", "variants": ["Two"],
                         "richVariants": ["int" + "\t" + "int"], "methods": []}]
        return {"irVersion": "1", "module": mod}
    add("x-pack-word-other-reader",
        jd(pair_mod([MAIN([I("arg", -1, Int(1)), I("arg", -1, Int(2)),
                           I("call", 0, Str("Two"), Int(2)),
                           I("union_get_data", 1, Reg(0)),
                           I("load_field", 2, Reg(1), Sym("Pair_Two._0")),
                           I("arg", -1, Reg(1)),
                           I("call", 3, Str("print"), Int(1)),
                           I("ret", -1, Reg(2))], ["Pair", "unknown", "unknown", "void"])])),
        "D-M1-53", "CGEN", "a data word with a reader other than a pack field keeps no type")
    add("x-pack-word-model-reader",
        jd(pair_mod([MAIN([I("arg", -1, Int(1)), I("arg", -1, Int(2)),
                           I("call", 0, Str("Two"), Int(2)),
                           I("union_get_data", 1, Reg(0)),
                           I("load_field", 2, Reg(1), Sym("x")),
                           I("ret", -1, Int(0))], ["Pair", "unknown", "int"])])),
        "D-M1-53", "CGEN", "a field reference that names no pack does not type the word")

    # ---- D-M1-54: a model or union payload is a pointer word -----------------
    # A payload naming no declared model or union stays refused, and a
    # constructor argument must still have the payload's type.
    def acct_mod(fns, rich):
        mod = MOD(fns)
        mod["models"] = [{"name": "Acct", "fields": [{"name": "n", "typeName": "int"}],
                          "typeParams": []}]
        mod["types"] = [{"name": "Ev", "kind": "union_type", "variants": ["Open"],
                         "richVariants": [rich], "methods": []}]
        return {"irVersion": "1", "module": mod}
    add("x-union-payload-undeclared",
        jd(acct_mod([MAIN()], "Ghost")),
        "D-M1-54", "CGEN", "a payload naming no declared model or union stays refused")
    add("x-union-payload-model-mismatch",
        jd(acct_mod([MAIN([I("arg", -1, Int(4)), I("call", 0, Str("Open"), Int(1)),
                           I("ret", -1, Int(0))], ["void*"])], "Acct")),
        "D-M1-54", "CGEN", "an int passed for a model payload is refused")

    # ---- D-M1-56: a model or union field is a pointer word -------------------
    # The value written into such a field must still have the field's type.
    def node_mod(fns):
        mod = MOD(fns)
        mod["models"] = [{"name": "Leaf", "fields": [{"name": "n", "typeName": "int"}],
                          "typeParams": []},
                         {"name": "Node", "fields": [{"name": "leaf", "typeName": "Leaf"},
                                                     {"name": "tag", "typeName": "Ev"}],
                          "typeParams": []}]
        mod["types"] = [{"name": "Ev", "kind": "union_type", "variants": ["Hit"],
                         "richVariants": [""], "methods": []}]
        return {"irVersion": "1", "module": mod}
    add("x-model-field-model-store-int",
        jd(node_mod([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Leaf"), Int(1)),
                           I("call", 1, Str("Hit"), Int(0)),
                           I("arg", -1, Reg(0)), I("arg", -1, Reg(1)),
                           I("call", 2, Str("Node"), Int(2)),
                           I("store_field", -1, Reg(2), Sym("Node.leaf"), Int(3)),
                           I("ret", -1, Int(0))], ["Leaf", "void*", "Node"])])),
        "D-M1-56", "CGEN", "an int stored into a model field is refused")
    add("x-model-field-union-ctor-int",
        jd(node_mod([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Leaf"), Int(1)),
                           I("arg", -1, Reg(0)), I("arg", -1, Int(7)),
                           I("call", 1, Str("Node"), Int(2)),
                           I("ret", -1, Int(0))], ["Leaf", "Node"])])),
        "D-M1-56", "CGEN", "an int passed for a union field is refused")

    # ---- D-M1-59: NULL is the zero word; pointer words compare ---------------
    # NULL only fills a void* register, a word compares only with a word, and
    # a model function returns only NULL or a value of its type.
    add("x-null-into-int",
        jd(DOC([MAIN([I("load_const", 0, Sym("NULL")), I("ret", -1, Int(0))], ["int"])])),
        "D-M1-59", "CGEN", "the NULL literal requires a void* destination")
    add("x-eq-word-int",
        jd(node_mod([MAIN([I("arg", -1, Int(1)), I("call", 0, Str("Leaf"), Int(1)),
                           I("load_const", 1, Int(0)),
                           I("eq", 2, Reg(0), Reg(1)),
                           I("ret", -1, Int(0))], ["Leaf", "int", "bool"])])),
        "D-M1-59", "CGEN", "a model compared with an int is refused")
    add("x-ret-cell-from-model-fn",
        jd(node_mod([FN("mk", [I("call", 0, Str("Hit"), Int(0)), I("ret", -1, Reg(0))],
                        ["void*"], rtype="Leaf"),
                     MAIN()])),
        "D-M1-59", "CGEN", "a model function returns NULL, not any void* word")

    # ---- D-M1-60: indexOf and its aliases take two strings -------------------
    add("x-index-of-int-arg",
        jd(DOC([MAIN([I("load_const", 0, Str("ab")), I("load_const", 1, Int(1)),
                      I("arg", -1, Reg(0)), I("arg", -1, Reg(1)),
                      I("call", 2, Str("orbit_string_indexOf"), Int(2)),
                      I("ret", -1, Int(0))], ["string", "int", "int"])])),
        "D-M1-60", "CGEN", "indexOf takes two strings; an int argument is refused")
    add("x-find-arity",
        jd(DOC([MAIN([I("load_const", 0, Str("ab")), I("arg", -1, Reg(0)),
                      I("call", 1, Str("find"), Int(1)),
                      I("ret", -1, Int(0))], ["string", "int"])])),
        "D-M1-60", "CGEN", "find with one argument is not the indexOf alias")

    # ---- D-M1-61: main returns int or void, and takes nothing ----------------
    add("x-main-returns-string",
        jd(DOC([FN("main", [I("ret", -1, Str("x"))], [], rtype="string")])),
        "D-M1-61", "CGEN", "main returns int or void; a string main is refused")
    add("x-main-with-param",
        jd(DOC([FN("main", [I("arg", 0, Int(0)), I("ret", -1)], ["int"], rtype="void",
                   params=["n"], ptypes=["int"])])),
        "D-M1-61", "CGEN", "main takes no parameters")

    # ---- D-M1-62: s.length / s.len on a string --------------------------------
    add("x-string-length-into-string",
        jd(DOC([MAIN([I("load_const", 0, Str("ab")),
                      I("load_field", 1, Reg(0), Sym("length")),
                      I("ret", -1, Int(0))], ["string", "string"])])),
        "D-M1-62", "CGEN", "a string length read requires an int destination")
    add("x-string-field-size",
        jd(DOC([MAIN([I("load_const", 0, Str("ab")),
                      I("load_field", 1, Reg(0), Sym("size")),
                      I("ret", -1, Int(0))], ["string", "int"])])),
        "D-M1-62", "CGEN", "only length and len read a string; other fields are refused")

    # ---- D-M1-65: functions main does not reach are validated, not emitted ----
    add("x-dead-function-validated",
        jd(DOC([MAIN(),
                FN("unused", [I("load_const", 0, Str("ab")),
                              I("load_field", 1, Reg(0), Sym("size")),
                              I("ret", -1, Reg(1))], ["string", "int"])])),
        "D-M1-65", "CGEN", "a function main never reaches is still validated")

    # ---- D-M1-73: an int argument widens to a float parameter, nothing else --
    def float_param_fn():
        return FN("takes", [I("arg", 0, Int(0)), I("ret", -1, Int(0))],
                  ["float"], params=["a"], ptypes=["float"])

    add("x-call-bool-arg-to-float-param",
        jd(DOC([float_param_fn(), MAIN([I("arg", -1, Bool(True)),
                                        I("call", 0, Str("takes"), Int(1)),
                                        I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-73", "CGEN", "a bool argument does not widen to a float parameter")
    add("x-call-string-arg-to-float-param",
        jd(DOC([float_param_fn(), MAIN([I("arg", -1, Str("x")),
                                        I("call", 0, Str("takes"), Int(1)),
                                        I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-73", "CGEN", "a string argument does not widen to a float parameter")
    add("x-call-float-arg-to-int-param",
        jd(DOC([one_arg_fn(), MAIN([I("arg", -1, Flt(1.5)),
                                    I("call", 0, Str("one"), Int(1)),
                                    I("ret", -1, Reg(0))], ["int"])])),
        "D-M1-73", "CGEN", "a float argument does not narrow to an int parameter")

    # ---- D-M1-75: a result parameter of a declared Orbit function ------------
    def result_param_fn():
        return FN("take", [I("arg", 0, Int(0)), I("ret", -1, Int(0))],
                  ["result"], params=["r"], ptypes=["result"])

    add("x-main-result-param",
        jd(DOC([FN("main", [I("arg", 0, Int(0)), I("ret", -1, Int(0))],
                   ["result"], params=["r"], ptypes=["result"])])),
        "D-M1-75", "CGEN", "main takes no parameters, a result one included")
    add("x-call-result-arg-to-int-param",
        jd(DOC([one_arg_fn(), MAIN([I("load_const", 0, Int(1)), I("result_ok", 1, Reg(0)),
                                    I("arg", -1, Reg(1)),
                                    I("call", 2, Str("one"), Int(1)),
                                    I("ret", -1, Reg(2))], ["int", "result", "int"])])),
        "D-M1-75", "CGEN", "a result argument does not match an int parameter")
    add("x-call-int-arg-to-result-param",
        jd(DOC([result_param_fn(), MAIN([I("load_const", 0, Int(1)),
                                         I("arg", -1, Reg(0)),
                                         I("call", 1, Str("take"), Int(1)),
                                         I("ret", -1, Reg(1))], ["int", "int"])])),
        "D-M1-75", "CGEN", "an int argument does not match a result parameter")

    # ---- D-M1-76: copy moves a result register into a result register --------
    add("x-copy-int-into-result",
        jd(DOC([MAIN([I("load_const", 0, Int(1)), I("copy", 1, Reg(0)),
                      I("ret", -1, Int(0))], ["int", "result"])])),
        "D-M1-76", "CGEN", "a copy into a result register reads a result register")
    add("x-copy-result-into-int",
        jd(DOC([MAIN([I("load_const", 0, Int(1)), I("result_ok", 1, Reg(0)),
                      I("copy", 2, Reg(1)), I("ret", -1, Int(0))],
                     ["int", "result", "int"])])),
        "D-M1-76", "CGEN", "a result register does not copy into an int register")

    # ---- D-M1-77: an int widens into a float list, nothing else --------------
    add("x-list-push-bool-into-float",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=3),
                      I("load_const", 1, Bool(True)),
                      I("list_push", -1, Reg(0), Reg(1), ek=3),
                      I("ret", -1, Int(0))], ["list", "bool"])])),
        "D-M1-77", "CGEN", "a bool does not widen into a float list")
    add("x-list-push-float-into-int",
        jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=2),
                      I("load_const", 1, Flt(1.5)),
                      I("list_push", -1, Reg(0), Reg(1), ek=2),
                      I("ret", -1, Int(0))], ["list", "float"])])),
        "D-M1-77", "CGEN", "a float does not narrow into an int list")

    # ---- D-M1-78: object is a pointer word for the JSON getters only ---------
    add("x-extern-object-param-unlisted",
        jd(DOC([FN("orbit_unlisted", [], [], rtype="int", extern=True,
                   params=["o"], ptypes=["object"]), MAIN()])),
        "D-M1-78", "CGEN", "an extern outside the JSON getters takes no object")
    add("x-extern-object-return-unlisted",
        jd(DOC([FN("orbit_unlisted", [], [], rtype="object", extern=True), MAIN()])),
        "D-M1-78", "CGEN", "an extern outside the JSON getters returns no object")

    # ---- D-M1-105: runtime modules and exported functions ---------------------
    add("rt-export-outside-runtime-module",
        jd(DOC([MAIN(), RT_ADD()])), "D-M1-105", "E_SCHEMA",
        "export on a function of an ordinary module")
    add("rt-main-in-runtime-module",
        jd(RTDOC([MAIN(), RT_ADD()])), "D-M1-105", "E_SCHEMA",
        "a runtime module defines no main", args=["--object"])
    add("rt-export-name-not-identifier",
        jd(RTDOC([FN("rtmod-probe", [I("ret", -1, Int(0))], ["int"], export=True)])),
        "D-M1-105", "E_SCHEMA", "an exported name is a C identifier", args=["--object"])
    add("rt-export-name-digit-first",
        jd(RTDOC([FN("1probe", [I("ret", -1, Int(0))], ["int"], export=True)])),
        "D-M1-105", "E_SCHEMA", "an exported name does not start with a digit",
        args=["--object"])
    add("rt-export-extern",
        jd(RTDOC([FN("rtmod_ext", [], [], rtype="int", extern=True, export=True)])),
        "D-M1-105", "E_SCHEMA", "an extern declaration is not exported", args=["--object"])
    export_flag = RTDOC([RT_ADD()])
    export_flag["module"]["functions"][0]["export"] = 1
    add("rt-export-not-boolean", jd(export_flag), "D-M1-105", "E_SCHEMA",
        "export is a JSON boolean", args=["--object"])
    flag = RTDOC([RT_ADD()])
    flag["module"]["runtimeModule"] = "yes"
    add("rt-runtime-module-not-boolean", jd(flag), "D-M1-105", "E_SCHEMA",
        "runtimeModule is a JSON boolean", args=["--object"])
    add("rt-runtime-module-without-object",
        jd(RTDOC([RT_ADD()])), "D-M1-105", "CLI",
        "a runtime module has no main and builds only with --object")
    add("rt-object-of-ordinary-module",
        jd(DOC()), "D-M1-105", "CLI",
        "--object builds runtime modules only", args=["--object"])
    add("rt-runtime-module-arena",
        jd(RTDOC([FN("rtmod_list",
                     [I("load_const", 1, Int(4)),
                      I("list_create", 0, Int(8), Reg(1), ek=1),
                      I("ret", -1, Int(0))],
                     ["list", "int"], export=True)])),
        "D-M1-105", "CGEN",
        "the executable arena is not available to an archive member", args=["--object"])

    # ---- D-M1-106: the byte opcodes exist in runtime modules only -------------
    def ordinary(instrs, types):
        return jd(DOC([MAIN(instrs + [I("ret", -1, Int(0))], types)]))

    def rt_fn(instrs, types, params=None, ptypes=None):
        return jd(RTDOC([FN("rtmod_bytes", instrs, types, params=params, ptypes=ptypes,
                            export=True)]))

    add("rt-str-len-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("str_len", 1, Reg(0))],
                 ["string", "int"]),
        "D-M1-106", "E_UNSUPPORTED", "str_len outside a runtime module")
    add("rt-byte-load-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("byte_load", 2, Reg(0), Reg(1))], ["string", "int", "int"]),
        "D-M1-106", "E_UNSUPPORTED", "byte_load outside a runtime module")
    add("rt-byte-store-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("byte_store", -1, Reg(0), Reg(1), Reg(1))], ["string", "int"]),
        "D-M1-106", "E_UNSUPPORTED", "byte_store outside a runtime module")
    add("rt-bytes-alloc-ordinary-module",
        ordinary([I("load_const", 0, Int(4)), I("bytes_alloc", 1, Reg(0))],
                 ["int", "string"]),
        "D-M1-106", "E_UNSUPPORTED", "bytes_alloc outside a runtime module")
    add("rt-byte-store-with-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(0)),
               I("byte_store", 2, Reg(0), Reg(1), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int", "int"], params=["s"], ptypes=["string"]),
        "D-M1-106", "E_SCHEMA", "byte_store has no destination", args=["--object"])
    add("rt-byte-load-missing-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(0)),
               I("byte_load", -1, Reg(0), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-106", "E_SCHEMA", "byte_load requires a destination", args=["--object"])
    add("rt-str-len-int-operand",
        rt_fn([I("load_const", 0, Int(1)), I("str_len", 1, Reg(0)), I("ret", -1, Reg(1))],
              ["int", "int"]),
        "D-M1-106", "CGEN", "str_len reads a string register", args=["--object"])
    add("rt-byte-load-string-index",
        rt_fn([I("arg", 0, Int(0)), I("byte_load", 1, Reg(0), Reg(0)),
               I("ret", -1, Reg(1))], ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-106", "CGEN", "byte_load indexes with an int register", args=["--object"])
    add("rt-byte-load-literal-index",
        rt_fn([I("arg", 0, Int(0)), I("byte_load", 1, Reg(0), Int(0)),
               I("ret", -1, Reg(1))], ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-106", "CGEN", "an inline literal is not an operand of byte_load",
        args=["--object"])
    add("rt-byte-store-string-value",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(0)),
               I("byte_store", -1, Reg(0), Reg(1), Reg(0)), I("ret", -1, Int(0))],
              ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-106", "CGEN", "byte_store writes an int register", args=["--object"])
    add("rt-bytes-alloc-int-dest",
        rt_fn([I("load_const", 0, Int(4)), I("bytes_alloc", 1, Reg(0)), I("ret", -1, Reg(1))],
              ["int", "int"]),
        "D-M1-106", "CGEN", "bytes_alloc produces a string register", args=["--object"])

    # ---- D-M1-108: RtArena, the arena operand of bytes_alloc ------------------
    add("rt-rtarena-param-ordinary-module",
        jd(DOC([FN("take", [I("arg", 0, Int(0)), I("ret", -1, Int(0))], ["RtArena"],
                   params=["a"], ptypes=["RtArena"]), MAIN()])),
        "D-M1-108", "E_SCHEMA", "RtArena as a parameter type outside a runtime module")
    add("rt-rtarena-register-ordinary-module",
        jd(DOC([MAIN([I("load_const", 1, Int(0)), I("ret", -1, Reg(1))],
                     ["RtArena", "int"])])),
        "D-M1-108", "E_SCHEMA", "RtArena as a register type outside a runtime module")
    add("rt-rtarena-extern-ordinary-module",
        jd(DOC([FN("rtmod_ext", [], [], rtype="int", extern=True, params=["a"],
                   ptypes=["RtArena"]), MAIN()])),
        "D-M1-108", "E_SCHEMA", "RtArena on an extern declaration of an ordinary module")
    add("rt-bytes-alloc-arena-int",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(4)),
               I("bytes_alloc", 2, Reg(1), Reg(0)), I("ret", -1, Reg(2))],
              ["int", "int", "string"], params=["a"], ptypes=["int"]),
        "D-M1-108", "CGEN", "bytes_alloc operand2 is an int register, not an RtArena",
        args=["--object"])
    add("rt-bytes-alloc-arena-string",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(4)),
               I("bytes_alloc", 2, Reg(1), Reg(0)), I("ret", -1, Reg(2))],
              ["string", "int", "string"], params=["a"], ptypes=["string"]),
        "D-M1-108", "CGEN", "bytes_alloc operand2 is a string register, not an RtArena",
        args=["--object"])
    add("rt-bytes-alloc-arena-literal",
        rt_fn([I("load_const", 0, Int(4)), I("bytes_alloc", 1, Reg(0), Int(0)),
               I("ret", -1, Reg(1))], ["int", "string"]),
        "D-M1-108", "CGEN", "bytes_alloc operand2 is a literal, not an RtArena register",
        args=["--object"])
    add("rt-rtarena-copy-from-int",
        rt_fn([I("load_const", 0, Int(1)), I("copy", 1, Reg(0)), I("ret", -1, Int(0))],
              ["int", "RtArena"]),
        "D-M1-109", "CGEN", "an int register does not copy into an RtArena register",
        args=["--object"])
    add("rt-rtarena-decl-int-local-load-as-rtarena",
        rt_fn([I("load_const", 0, Int(1)), I("decl_var", -1, Sym("v"), Reg(0)),
               I("load_var", 1, Sym("v")), I("ret", -1, Int(0))],
              ["int", "RtArena"]),
        "D-M1-109", "CGEN", "an int local does not load into an RtArena register",
        args=["--object"])

    # ---- D-M1-110: str_offset and bytes_copy --------------------------------
    add("rt-str-offset-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("str_offset", 2, Reg(0), Reg(1))], ["string", "int", "string"]),
        "D-M1-110", "E_UNSUPPORTED", "str_offset outside a runtime module")
    add("rt-bytes-copy-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("bytes_copy", -1, Reg(0), Reg(0), Reg(1))], ["string", "int"]),
        "D-M1-110", "E_UNSUPPORTED", "bytes_copy outside a runtime module")
    add("rt-bytes-copy-with-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(0)),
               I("bytes_copy", 2, Reg(0), Reg(0), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int", "int"], params=["s"], ptypes=["string"]),
        "D-M1-110", "E_SCHEMA", "bytes_copy has no destination", args=["--object"])
    add("rt-str-offset-missing-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(0)),
               I("str_offset", -1, Reg(0), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-110", "E_SCHEMA", "str_offset requires a destination", args=["--object"])
    add("rt-str-offset-literal-offset",
        rt_fn([I("arg", 0, Int(0)), I("str_offset", 1, Reg(0), Int(1)), I("ret", -1, Reg(1))],
              ["string", "string"], params=["s"], ptypes=["string"]),
        "D-M1-110", "CGEN", "an inline literal is not an operand of str_offset",
        args=["--object"])
    add("rt-str-offset-int-source",
        rt_fn([I("load_const", 0, Int(1)), I("str_offset", 1, Reg(0), Reg(0)),
               I("ret", -1, Int(0))], ["int", "string"]),
        "D-M1-110", "CGEN", "str_offset offsets a string register", args=["--object"])
    add("rt-str-offset-int-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
               I("str_offset", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int", "int"], params=["s"], ptypes=["string"]),
        "D-M1-110", "CGEN", "str_offset produces a string register", args=["--object"])
    add("rt-bytes-copy-literal-count",
        rt_fn([I("arg", 0, Int(0)), I("bytes_copy", -1, Reg(0), Reg(0), Int(1)),
               I("ret", -1, Int(0))], ["string"], params=["s"], ptypes=["string"]),
        "D-M1-110", "CGEN", "an inline literal is not an operand of bytes_copy",
        args=["--object"])
    add("rt-bytes-copy-int-source",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
               I("bytes_copy", -1, Reg(0), Reg(1), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-110", "CGEN", "bytes_copy reads a string source register", args=["--object"])
    add("rt-bytes-copy-string-count",
        rt_fn([I("arg", 0, Int(0)), I("bytes_copy", -1, Reg(0), Reg(0), Reg(0)),
               I("ret", -1, Int(0))], ["string"], params=["s"], ptypes=["string"]),
        "D-M1-110", "CGEN", "bytes_copy counts with an int register", args=["--object"])

    # ---- D-M1-111: a string against NULL compares words ----------------------
    add("x-string-lt-null",
        jd(DOC([MAIN([I("load_const", 0, Str("a")), I("load_const", 1, Sym("NULL")),
                      I("lt", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                     ["string", "void*", "bool"])])),
        "D-M1-111", "CGEN", "NULL is a word for eq and ne; a string has no ordering against it")
    add("x-string-eq-voidptr-param",
        jd(DOC([FN("cmp", [I("arg", 0, Int(0)), I("load_const", 1, Str("a")),
                           I("eq", 2, Reg(1), Reg(0)), I("ret", -1, Int(0))],
                   ["void*", "string", "bool"], params=["p"], ptypes=["void*"]),
                MAIN()])),
        "D-M1-111", "CGEN", "a string is compared with the NULL register only, not with any void* word")
    add("x-string-eq-null-register-redefined",
        jd(DOC([MAIN([I("load_const", 0, Str("a")), I("load_const", 1, Sym("NULL")),
                      I("load_const", 1, Sym("NULL")), I("eq", 2, Reg(0), Reg(1)),
                      I("ret", -1, Int(0))], ["string", "void*", "bool"])])),
        "D-M1-111", "CGEN", "a register assigned twice is not the NULL register")

    # ---- D-M1-113: RtPtr and reinterpret --------------------------------------
    def rt_ptr_fn(instrs, types, ptypes=("RtPtr",), params=("p",)):
        return rt_fn(instrs, types, params=list(params), ptypes=list(ptypes))

    add("rt-rtptr-param-ordinary-module",
        jd(DOC([FN("take", [I("arg", 0, Int(0)), I("ret", -1, Int(0))], ["RtPtr"],
                   params=["p"], ptypes=["RtPtr"]), MAIN()])),
        "D-M1-113", "E_SCHEMA", "RtPtr as a parameter type outside a runtime module")
    add("rt-rtptr-register-ordinary-module",
        jd(DOC([MAIN([I("load_const", 1, Int(0)), I("ret", -1, Reg(1))],
                     ["RtPtr", "int"])])),
        "D-M1-113", "E_SCHEMA", "RtPtr as a register type outside a runtime module")
    add("rt-rtptr-extern-ordinary-module",
        jd(DOC([FN("rtmod_ext", [], [], rtype="int", extern=True, params=["p"],
                   ptypes=["RtPtr"]), MAIN()])),
        "D-M1-113", "E_SCHEMA", "RtPtr on an extern declaration of an ordinary module")
    add("rt-reinterpret-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("reinterpret", 1, Reg(0))],
                 ["string", "string"]),
        "D-M1-113", "E_UNSUPPORTED", "reinterpret outside a runtime module")
    add("rt-reinterpret-missing-dest",
        rt_fn([I("arg", 0, Int(0)), I("reinterpret", -1, Reg(0)), I("ret", -1, Int(0))],
              ["string"], params=["s"], ptypes=["string"]),
        "D-M1-113", "E_SCHEMA", "reinterpret requires a destination", args=["--object"])
    add("rt-reinterpret-int-source",
        rt_fn([I("load_const", 0, Int(1)), I("reinterpret", 1, Reg(0)), I("ret", -1, Int(0))],
              ["int", "RtPtr"]),
        "D-M1-113", "CGEN", "reinterpret reads a string or an RtPtr register", args=["--object"])
    add("rt-reinterpret-int-dest",
        rt_fn([I("arg", 0, Int(0)), I("reinterpret", 1, Reg(0)), I("ret", -1, Int(0))],
              ["string", "int"], params=["s"], ptypes=["string"]),
        "D-M1-113", "CGEN", "reinterpret produces a string or an RtPtr register", args=["--object"])
    add("rt-reinterpret-string-to-string",
        rt_fn([I("arg", 0, Int(0)), I("reinterpret", 1, Reg(0)), I("ret", -1, Int(0))],
              ["string", "string"], params=["s"], ptypes=["string"]),
        "D-M1-113", "CGEN", "reinterpret converts between a string and an RtPtr", args=["--object"])
    add("rt-reinterpret-rtptr-to-rtptr",
        rt_ptr_fn([I("arg", 0, Int(0)), I("reinterpret", 1, Reg(0)), I("ret", -1, Int(0))],
                  ["RtPtr", "RtPtr"]),
        "D-M1-113", "CGEN", "reinterpret converts between a string and an RtPtr", args=["--object"])
    add("rt-reinterpret-literal-operand",
        rt_fn([I("reinterpret", 0, Str("a")), I("ret", -1, Int(0))], ["RtPtr"]),
        "D-M1-113", "CGEN", "an inline literal is not an operand of reinterpret",
        args=["--object"])
    add("rt-str-offset-rtptr-string-dest",
        rt_ptr_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
                   I("str_offset", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                  ["RtPtr", "int", "string"]),
        "D-M1-113", "CGEN", "str_offset of an RtPtr produces an RtPtr", args=["--object"])
    add("rt-str-offset-string-rtptr-dest",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
               I("str_offset", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
              ["string", "int", "RtPtr"], params=["s"], ptypes=["string"]),
        "D-M1-113", "CGEN", "str_offset of a string produces a string", args=["--object"])
    add("rt-rtptr-copy-from-int",
        rt_fn([I("load_const", 0, Int(1)), I("copy", 1, Reg(0)), I("ret", -1, Int(0))],
              ["int", "RtPtr"]),
        "D-M1-113", "CGEN", "an int register does not copy into an RtPtr register",
        args=["--object"])
    add("rt-rtptr-decl-int-local-load-as-rtptr",
        rt_fn([I("load_const", 0, Int(1)), I("decl_var", -1, Sym("v"), Reg(0)),
               I("load_var", 1, Sym("v")), I("ret", -1, Int(0))],
              ["int", "RtPtr"]),
        "D-M1-113", "CGEN", "an int local does not load into an RtPtr register",
        args=["--object"])
    add("rt-rtptr-lt-null",
        rt_ptr_fn([I("arg", 0, Int(0)), I("load_const", 1, Sym("NULL")),
                   I("lt", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                  ["RtPtr", "NULL", "bool"]),
        "D-M1-113", "CGEN", "NULL is a word for eq and ne; an RtPtr has no ordering against it",
        args=["--object"])
    add("rt-rtptr-eq-voidptr-param",
        rt_ptr_fn([I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                   I("eq", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                  ["RtPtr", "void*", "bool"], ptypes=("RtPtr", "void*"), params=("p", "q")),
        "D-M1-113", "CGEN", "an RtPtr is compared with the NULL register only, not with any void* word",
        args=["--object"])
    add("rt-rtptr-eq-string",
        rt_ptr_fn([I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                   I("eq", 2, Reg(0), Reg(1)), I("ret", -1, Int(0))],
                  ["RtPtr", "string", "bool"], ptypes=("RtPtr", "string"), params=("p", "s")),
        "D-M1-113", "CGEN", "an RtPtr is not compared with a string", args=["--object"])
    add("rt-bytes-alloc-arena-rtptr",
        rt_ptr_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(4)),
                   I("bytes_alloc", 2, Reg(1), Reg(0)), I("ret", -1, Reg(2))],
                  ["RtPtr", "int", "string"]),
        "D-M1-113", "CGEN", "bytes_alloc operand2 is an RtPtr register, not an RtArena",
        args=["--object"])
    add("rt-rtptr-extern-argument-int",
        jd(RTDOC([FN("rtmod_ext", [], [], rtype="int", extern=True, params=["p"],
                     ptypes=["RtPtr"]),
                  FN("rtmod_caller", [I("load_const", 0, Int(1)), I("arg", -1, Reg(0)),
                                      I("call", 1, Str("rtmod_ext"), Int(1)),
                                      I("ret", -1, Reg(1))],
                     ["int", "int"], export=True)])),
        "D-M1-113", "CGEN", "an int register is not an RtPtr argument", args=["--object"])

    # ---- D-M1-114: mem_load and mem_store -------------------------------------
    def mem_fn(instrs, types):
        return rt_ptr_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(8))] + instrs +
                         [I("ret", -1, Int(0))], types)

    add("rt-mem-load-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("mem_load", 2, Reg(0), Reg(1), ek=8)], ["string", "int", "int"]),
        "D-M1-114", "E_UNSUPPORTED", "mem_load outside a runtime module")
    add("rt-mem-store-ordinary-module",
        ordinary([I("load_const", 0, Str("a")), I("load_const", 1, Int(0)),
                  I("mem_store", -1, Reg(0), Reg(1), Reg(1), ek=8)], ["string", "int"]),
        "D-M1-114", "E_UNSUPPORTED", "mem_store outside a runtime module")
    add("rt-mem-store-with-dest",
        mem_fn([I("mem_store", 3, Reg(0), Reg(1), Reg(1), ek=8)], ["RtPtr", "int", "int", "int"]),
        "D-M1-114", "E_SCHEMA", "mem_store has no destination", args=["--object"])
    add("rt-mem-load-missing-dest",
        mem_fn([I("mem_load", -1, Reg(0), Reg(1), ek=8)], ["RtPtr", "int"]),
        "D-M1-114", "E_SCHEMA", "mem_load requires a destination", args=["--object"])
    add("rt-mem-elemkind-out-of-range",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1), ek=9)], ["RtPtr", "int", "int"]),
        "D-M1-114", "E_RANGE", "elemKind of a memory opcode is an integer in 0..8",
        args=["--object"])
    add("rt-elemkind-8-on-list-create",
        jd(DOC([MAIN([I("list_create", 0, ek=8), I("ret", -1, Reg(0))])])),
        "D-M1-114", "E_RANGE", "elemKind 8 belongs to the memory opcodes; a list kind stays in 0..5")
    add("rt-mem-load-elemkind-0",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1))], ["RtPtr", "int", "int"]),
        "D-M1-114", "CGEN", "mem_load moves 8 or 4 bytes: elemKind 0 is refused", args=["--object"])
    add("rt-mem-load-elemkind-5",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1), ek=5)], ["RtPtr", "int", "int"]),
        "D-M1-114", "CGEN", "mem_load moves 8 or 4 bytes: a list kind is refused", args=["--object"])
    add("rt-mem-load-string-pointer",
        rt_fn([I("arg", 0, Int(0)), I("load_const", 1, Int(8)),
               I("mem_load", 2, Reg(0), Reg(1), ek=8), I("ret", -1, Int(0))],
              ["string", "int", "int"], params=["s"], ptypes=["string"]),
        "D-M1-114", "CGEN", "mem_load reads through an RtPtr register, not a string",
        args=["--object"])
    add("rt-mem-load-string-offset",
        mem_fn([I("reinterpret", 2, Reg(0)), I("mem_load", 3, Reg(0), Reg(2), ek=8)],
               ["RtPtr", "int", "string", "int"]),
        "D-M1-114", "CGEN", "mem_load offsets with an int register", args=["--object"])
    add("rt-mem-load-literal-offset",
        mem_fn([I("mem_load", 2, Reg(0), Int(8), ek=8)], ["RtPtr", "int", "int"]),
        "D-M1-114", "CGEN", "an inline literal is not an operand of mem_load", args=["--object"])
    add("rt-mem-load-string-dest",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1), ek=8)], ["RtPtr", "int", "string"]),
        "D-M1-114", "CGEN", "mem_load produces an int or an RtPtr register", args=["--object"])
    add("rt-mem-load-bool-dest",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1), ek=4)], ["RtPtr", "int", "bool"]),
        "D-M1-114", "CGEN", "mem_load produces an int or an RtPtr register", args=["--object"])
    add("rt-mem-load-rtptr-dest-elemkind-4",
        mem_fn([I("mem_load", 2, Reg(0), Reg(1), ek=4)], ["RtPtr", "int", "RtPtr"]),
        "D-M1-114", "CGEN", "a pointer is loaded as a word: elemKind 4 produces an int",
        args=["--object"])
    add("rt-mem-store-elemkind-0",
        mem_fn([I("mem_store", -1, Reg(0), Reg(1), Reg(1))], ["RtPtr", "int"]),
        "D-M1-114", "CGEN", "mem_store moves 8 or 4 bytes: elemKind 0 is refused",
        args=["--object"])
    add("rt-mem-store-int-pointer",
        rt_fn([I("arg", 0, Int(0)), I("mem_store", -1, Reg(0), Reg(0), Reg(0), ek=8),
               I("ret", -1, Int(0))], ["int"], params=["n"], ptypes=["int"]),
        "D-M1-114", "CGEN", "mem_store writes through an RtPtr register, not an int",
        args=["--object"])
    add("rt-mem-store-literal-value",
        mem_fn([I("mem_store", -1, Reg(0), Reg(1), Int(1), ek=8)], ["RtPtr", "int"]),
        "D-M1-114", "CGEN", "an inline literal is not an operand of mem_store", args=["--object"])
    add("rt-mem-store-literal-offset",
        mem_fn([I("mem_store", -1, Reg(0), Int(8), Reg(1), ek=8)], ["RtPtr", "int"]),
        "D-M1-114", "CGEN", "an inline literal is not an operand of mem_store", args=["--object"])
    add("rt-mem-store-string-value",
        mem_fn([I("reinterpret", 2, Reg(0)), I("mem_store", -1, Reg(0), Reg(1), Reg(2), ek=8)],
               ["RtPtr", "int", "string"]),
        "D-M1-114", "CGEN", "mem_store writes an int or an RtPtr register", args=["--object"])
    add("rt-mem-store-rtptr-value-elemkind-4",
        mem_fn([I("mem_store", -1, Reg(0), Reg(1), Reg(0), ek=4)], ["RtPtr", "int"]),
        "D-M1-114", "CGEN", "a pointer is stored as a word: elemKind 4 stores an int",
        args=["--object"])

    # ---- D-M1-115: float_bits and bits_float ----------------------------------
    add("rt-float-bits-ordinary-module",
        ordinary([I("load_const", 0, Flt(1.5)), I("float_bits", 1, Reg(0))], ["float", "int"]),
        "D-M1-115", "E_UNSUPPORTED", "float_bits outside a runtime module")
    add("rt-bits-float-ordinary-module",
        ordinary([I("load_const", 0, Int(1)), I("bits_float", 1, Reg(0))], ["int", "float"]),
        "D-M1-115", "E_UNSUPPORTED", "bits_float outside a runtime module")
    add("rt-float-bits-missing-dest",
        rt_fn([I("arg", 0, Int(0)), I("float_bits", -1, Reg(0)), I("ret", -1, Int(0))],
              ["float"], params=["x"], ptypes=["float"]),
        "D-M1-115", "E_SCHEMA", "float_bits requires a destination", args=["--object"])
    add("rt-bits-float-missing-dest",
        rt_fn([I("arg", 0, Int(0)), I("bits_float", -1, Reg(0)), I("ret", -1, Int(0))],
              ["int"], params=["n"], ptypes=["int"]),
        "D-M1-115", "E_SCHEMA", "bits_float requires a destination", args=["--object"])
    add("rt-float-bits-int-source",
        rt_fn([I("arg", 0, Int(0)), I("float_bits", 1, Reg(0)), I("ret", -1, Int(0))],
              ["int", "int"], params=["n"], ptypes=["int"]),
        "D-M1-115", "CGEN", "float_bits reads a float register", args=["--object"])
    add("rt-float-bits-float-dest",
        rt_fn([I("arg", 0, Int(0)), I("float_bits", 1, Reg(0)), I("ret", -1, Int(0))],
              ["float", "float"], params=["x"], ptypes=["float"]),
        "D-M1-115", "CGEN", "float_bits produces an int register", args=["--object"])
    add("rt-float-bits-literal-operand",
        rt_fn([I("float_bits", 0, Flt(1.5)), I("ret", -1, Reg(0))], ["int"]),
        "D-M1-115", "CGEN", "an inline literal is not an operand of float_bits",
        args=["--object"])
    add("rt-bits-float-float-source",
        rt_fn([I("arg", 0, Int(0)), I("bits_float", 1, Reg(0)), I("ret", -1, Int(0))],
              ["float", "float"], params=["x"], ptypes=["float"]),
        "D-M1-115", "CGEN", "bits_float reads an int register", args=["--object"])
    add("rt-bits-float-int-dest",
        rt_fn([I("arg", 0, Int(0)), I("bits_float", 1, Reg(0)), I("ret", -1, Int(0))],
              ["int", "int"], params=["n"], ptypes=["int"]),
        "D-M1-115", "CGEN", "bits_float produces a float register", args=["--object"])
    add("rt-bits-float-literal-operand",
        rt_fn([I("bits_float", 0, Int(1)), I("ret", -1, Int(0))], ["float"]),
        "D-M1-115", "CGEN", "an inline literal is not an operand of bits_float",
        args=["--object"])

    # ---- D-M1-116: result_ok of an RtPtr, result_err with the code first -----
    add("rt-result-err-code-first-ordinary-module",
        ordinary([I("load_const", 0, Int(1)), I("load_const", 1, Str("m")),
                  I("result_err", 2, Reg(0), Reg(1))], ["int", "string", "result"]),
        "D-M1-116", "CGEN", "an ordinary module keeps the message first: (code, message) is refused")
    add("rt-result-err-code-first-literal-message",
        rt_fn([I("load_const", 0, Int(1)), I("result_err", 1, Reg(0), Str("m")),
               I("ret", -1, Int(0))], ["int", "result"]),
        "D-M1-116", "CGEN", "the message of a code-first result_err is a register", args=["--object"])
    add("rt-result-err-code-first-int-message",
        rt_fn([I("load_const", 0, Int(1)), I("result_err", 1, Reg(0), Reg(0)),
               I("ret", -1, Int(0))], ["int", "result"]),
        "D-M1-116", "CGEN", "the message of a code-first result_err is a string", args=["--object"])
    add("rt-result-ok-rtarena",
        rt_fn([I("arg", 0, Int(0)), I("result_ok", 1, Reg(0)), I("ret", -1, Int(0))],
              ["RtArena", "result"], params=["a"], ptypes=["RtArena"]),
        "D-M1-116", "CGEN", "result_ok carries an RtPtr word, not an RtArena", args=["--object"])
    add("rt-result-ok-int-dest",
        rt_ptr_fn([I("arg", 0, Int(0)), I("result_ok", 1, Reg(0)), I("ret", -1, Int(0))],
                  ["RtPtr", "int"]),
        "D-M1-116", "CGEN", "result_ok produces a result register", args=["--object"])

    return cases


def build_accept_files():
    files = []
    helper = FN("helper", [I("call", -1, Sym("nosuchfn"), Int(0)), I("ret")], [],
                rtype="void", extern=True)
    files.append(("ok-extern-body",
                  jd(DOC([MAIN([I("load_const", 0, Int(7)), I("ret", -1, Reg(0))]), helper]))))
    files.append(("ok-untargeted-label",
                  jd(DOC([MAIN([I("load_const", 0, Int(5)), I("label", -1, Lab(1)),
                                I("ret", -1, Reg(0))])]))))
    add2 = FN("add2",
              [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
               I("add", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
              Types(3), params=["a", "b"], ptypes=["int", "int"])
    main = MAIN([I("load_const", 0, Int(4)), I("load_const", 1, Int(5)),
                 I("arg", -1, Reg(0)), I("arg", -1, Reg(1)),
                 I("call", -1, Sym("zero"), Int(0)),
                 I("call", 2, Sym("add2"), Int(2)),
                 I("ret", -1, Reg(2))], Types(3))
    files.append(("ok-call-arity-suffix", jd(DOC([main, ZERO(), add2]))))
    files.append(("ok-call-void-dest",
                  jd(DOC([ZERO(), MAIN([I("call", 1, Str("zero"), Int(0)),
                                        I("load_const", 0, Int(6)),
                                        I("ret", -1, Reg(0))], ["int", "void"])]))))
    mod = MOD([MAIN([I("arg", -1, Int(11)),
                     I("call", 0, Str("Box"), Int(1)),
                     I("decl_var", -1, Str("b"), Reg(0)),
                     I("load_var", 1, Str("b")),
                     I("load_field", 2, Reg(1), Sym("Box.n")),
                     I("ret", -1, Reg(2))], ["Box", "Box", "int"])])
    mod["models"] = [{"name": "Box", "fields": [{"name": "n", "typeName": "int"}],
                      "typeParams": []}]
    files.append(("ok-model-ctor", jd({"irVersion": "1", "module": mod})))
    mod = MOD([MAIN([I("arg", -1, Int(11)),
                     I("call", 0, Str("Dot"), Int(1)),
                     I("decl_var", -1, Str("d"), Reg(0)),
                     I("load_var", 1, Str("d")),
                     I("union_get_tag", 2, Reg(1)),
                     I("union_get_data", 3, Reg(1)),
                     I("ret", -1, Reg(3))], ["void*", "void*", "int", "int"])])
    mod["types"] = [{"name": "Shape", "kind": "union_type", "variants": ["Dot"],
                     "richVariants": ["int"], "methods": []}]
    files.append(("ok-union-ctor", jd({"irVersion": "1", "module": mod})))
    # D-M1-136: the owner-qualified spelling of the same construction. The
    # builder emits `Shape.Dot` because a variant name may be shared, and the
    # payload still has to arrive.
    mod = MOD([MAIN([I("arg", -1, Int(11)),
                     I("call", 0, Str("Shape.Dot"), Int(1)),
                     I("decl_var", -1, Str("d"), Reg(0)),
                     I("load_var", 1, Str("d")),
                     I("union_get_tag", 2, Reg(1)),
                     I("union_get_data", 3, Reg(1)),
                     I("ret", -1, Reg(3))], ["void*", "void*", "int", "int"])])
    mod["types"] = [{"name": "Shape", "kind": "union_type", "variants": ["Dot"],
                     "richVariants": ["int"], "methods": []}]
    files.append(("ok-union-ctor-qualified", jd({"irVersion": "1", "module": mod})))
    # Two owners, one variant name, and an answer that tells them apart:
    # `B.Same` carries an int, so the data word is 7. Resolved to `A.Same`
    # instead, the same read returns a string pointer and the exit is not 7.
    mod = MOD([MAIN([I("arg", -1, Int(7)),
                     I("call", 0, Str("B.Same"), Int(1)),
                     I("decl_var", -1, Str("v"), Reg(0)),
                     I("load_var", 1, Str("v")),
                     I("union_get_data", 2, Reg(1)),
                     I("ret", -1, Reg(2))], ["void*", "void*", "int"])])
    mod["types"] = [{"name": "A", "kind": "union_type", "variants": ["Same"],
                     "richVariants": ["string"], "methods": []},
                    {"name": "B", "kind": "union_type", "variants": ["Same"],
                     "richVariants": ["int"], "methods": []}]
    files.append(("ok-union-two-owners", jd({"irVersion": "1", "module": mod})))
    inc = FN("inc", [I("arg", 0, Int(0)), I("load_const", 1, Int(1)),
                     I("add", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
             ["int", "int", "int"], params=["x"], ptypes=["int"])
    main = MAIN([I("decl_var", -1, Sym("f"), Sym("inc")),
                 I("arg", -1, Int(41)),
                 I("load_var", 0, Sym("f")),
                 I("call", 1, Reg(0), Int(1)),
                 I("ret", -1, Reg(1))],
                ["fn(int)->int", "int"])
    files.append(("ok-fn-value", jd(DOC([inc, main]))))
    ext = FN("orbit_string_at", [], [], rtype="int", extern=True,
             params=["s", "i"], ptypes=["string", "int"])
    main = MAIN([I("decl_var", -1, Sym("at"), Sym("orbit_string_at")),
                 I("arg", -1, Str("abc")),
                 I("arg", -1, Int(1)),
                 I("load_var", 0, Sym("at")),
                 I("call", 1, Reg(0), Int(2)),
                 I("ret", -1, Reg(1))],
                ["fn(string;int)->int", "int"])
    files.append(("ok-fn-extern", jd(DOC([ext, main]))))
    # D-M1-65: both dead functions reach a symbol no archive defines. Emitting
    # either one fails the link, so the build passing is the measurement.
    undefined = FN("no_such_runtime_symbol", [], [], rtype="int", extern=True)
    dead_inner = FN("dead_inner", [I("call", 0, Sym("no_such_runtime_symbol"), Int(0)),
                                   I("ret", -1, Reg(0))], ["int"])
    dead_outer = FN("dead_outer", [I("decl_var", -1, Sym("f"), Sym("dead_inner")),
                                   I("load_var", 0, Sym("f")),
                                   I("call", 1, Reg(0), Int(0)),
                                   I("ret", -1, Reg(1))], ["fn()->int", "int"])
    files.append(("ok-dead-undefined-call",
                  jd(DOC([undefined, dead_outer, dead_inner,
                          MAIN([I("load_const", 0, Int(7)), I("ret", -1, Reg(0))])]))))
    files.append(("ok-sym-bool-literal",
                  jd(DOC([MAIN([I("load_const", 0, Sym("true")),
                                I("jump_if_false", -1, Reg(0), Lab(1)),
                                I("load_const", 1, Int(5)),
                                I("ret", -1, Reg(1)),
                                I("label", -1, Lab(1)),
                                I("load_const", 1, Int(9)),
                                I("ret", -1, Reg(1))], ["bool", "int"])]))))
    files.append(("ok-sym-float-literal",
                  jd(DOC([MAIN([I("load_const", 0, Sym("0.5")),
                                I("load_const", 1, Sym("5e-1")),
                                I("eq", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("load_const", 3, Int(6)),
                                I("ret", -1, Reg(3)),
                                I("label", -1, Lab(1)),
                                I("load_const", 3, Int(1)),
                                I("ret", -1, Reg(3))],
                               ["float", "float", "bool", "int"])]))))
    files.append(("ok-decl-var-literal",
                  jd(DOC([MAIN([I("decl_var", -1, Sym("i"), Int(3)),
                                I("decl_var", -1, Sym("s"), Str("z")),
                                I("decl_var", -1, Sym("b"), Bool(True)),
                                I("load_var", 0, Sym("i")),
                                I("load_var", 1, Sym("s")),
                                I("load_var", 2, Sym("b")),
                                I("ret", -1, Reg(0))],
                               ["int", "string", "bool"])]))))
    files.append(("ok-infer-eq-bool",
                  jd(DOC([MAIN([I("load_const", 0, Int(7)),
                                I("load_const", 1, Int(7)),
                                I("eq", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("load_const", 3, Int(5)),
                                I("ret", -1, Reg(3)),
                                I("label", -1, Lab(1)),
                                I("load_const", 3, Int(9)),
                                I("ret", -1, Reg(3))],
                               ["int", "int", "unknown", "int"])]))))
    files.append(("ok-infer-load-var",
                  jd(DOC([MAIN([I("decl_var", -1, Sym("a"), Int(3)),
                                I("load_var", 0, Sym("a")),
                                I("ret", -1, Reg(0))], ["unknown"])]))))
    files.append(("ok-infer-neg-chain",
                  jd(DOC([MAIN([I("load_const", 0, Int(5)),
                                I("neg", 1, Reg(0)),
                                I("neg", 2, Reg(1)),
                                I("ret", -1, Reg(2))],
                               ["int", "unknown", "unknown"])]))))
    seven = FN("seven", [I("load_const", 0, Int(7)), I("ret", -1, Reg(0))], ["int"])
    files.append(("ok-infer-call-return",
                  jd(DOC([seven, MAIN([I("call", 0, Str("seven"), Int(0)),
                                       I("ret", -1, Reg(0))], ["unknown"])]))))
    files.append(("ok-infer-arg-param",
                  jd(DOC([FN("echo", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))],
                             ["unknown"], params=["x"], ptypes=["int"]),
                          MAIN([I("arg", -1, Int(33)),
                                I("call", 0, Sym("echo"), Int(1)),
                                I("ret", -1, Reg(0))], ["int"])]))))
    files.append(("ok-infer-list-create",
                  jd(DOC([MAIN([I("list_create", 0, Int(8), Int(1), ek=1),
                                I("ret", -1, Int(8))], ["unknown"])]))))
    files.append(("ok-voidptr-retype-load-var",
                  jd(DOC([MAIN([I("decl_var", -1, Sym("a"), Int(3)),
                                I("load_var", 0, Sym("a")),
                                I("ret", -1, Reg(0))], ["void*"])]))))
    files.append(("ok-voidptr-call-roundtrip",
                  jd(DOC([FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["void*"],
                             rtype="void*", params=["x"], ptypes=["void*"]),
                          FN("takes_int", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["int"],
                             params=["n"], ptypes=["int"]),
                          MAIN([I("arg", -1, Int(42)),
                                I("call", 0, Str("id"), Int(1)),
                                I("arg", -1, Reg(0)),
                                I("call", 1, Str("takes_int"), Int(1)),
                                I("ret", -1, Reg(1))], ["void*", "int"])]))))
    files.append(("ok-voidptr-call-dest-int",
                  jd(DOC([FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["void*"],
                             rtype="void*", params=["x"], ptypes=["void*"]),
                          MAIN([I("arg", -1, Int(-5)),
                                I("call", 0, Str("id"), Int(1)),
                                I("load_const", 1, Int(-5)),
                                I("eq", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("ret", -1, Int(9)),
                                I("label", -1, Lab(1)),
                                I("ret", -1, Int(1))], ["int", "int", "bool"])]))))
    files.append(("ok-bitwise-literal-operands",
                  jd(DOC([MAIN([I("bit_and", 0, Int(12), Int(10)),
                                I("bit_xor", 1, Reg(0), Int(1)),
                                I("shl", 2, Int(1), Int(33)),
                                I("shr", 3, Int(-8), Int(1)),
                                I("bit_not", 4, Reg(3)),
                                I("add", 5, Reg(1), Reg(2)),
                                I("add", 6, Reg(5), Reg(4)),
                                I("ret", -1, Reg(6))],
                               ["int", "int", "int", "int", "int", "int", "int"])]))))
    files.append(("ok-object-set-get",
                  jd(DOC([FN("orbit_object_create", [], [], rtype="object", extern=True),
                          FN("orbit_object_set_int", [], [], rtype="void", extern=True,
                             params=["o", "key", "v"], ptypes=["object", "string", "int"]),
                          MAIN([I("call", 0, Str("orbit_object_create"), Int(0)),
                                I("arg", -1, Reg(0)), I("arg", -1, Str("n")), I("arg", -1, Int(5)),
                                I("call", -1, Str("orbit_object_set_int"), Int(3)),
                                I("load_field", 1, Reg(0), Str("n")),
                                I("load_field", 2, Reg(0), Str("missing")),
                                I("add", 3, Reg(1), Reg(2)),
                                I("ret", -1, Reg(3))],
                               ["object", "int", "int", "int"])]))))
    files.append(("ok-user-name-max", jd(DOC([
        MAIN([I("call", 0, Str("g" * 140), Int(0)), I("ret", -1, Reg(0))], ["int"]),
        FN("g" * 140, [I("load_const", 0, Int(5)), I("ret", -1, Reg(0))], ["int"])]))))
    files.append(("ok-long-string", jd(DOC([
        MAIN([I("load_const", 0, Str(LONG_STRING)),
              I("arg", -1, Reg(0)),
              I("call", -1, Str("print"), Int(1)),
              I("ret", -1, Int(0))], ["string"])]))))
    files.append(("ok-link-runtime-dir", jd(DOC([MAIN([I("ret", -1, Int(0))], ["int"])]))))
    files.append(("ok-db-link",
                  jd(DOC([FN("orbit_db_count_all", [], [], rtype="int", extern=True,
                             params=["table"], ptypes=["string"]),
                          MAIN([I("arg", -1, Str("items")),
                                I("call", 0, Str("orbit_db_count_all"), Int(1)),
                                I("ret", -1, Int(0))], ["int"])]))))
    mod = MOD([FN("orbit_db_count_all", [], [], rtype="int", extern=True,
                                       params=["table"], ptypes=["string"]), MAIN([I("arg", -1, Str("items")),
                                        I("call", 0, Str("orbit_db_count_all"), Int(1)),
                                        I("ret", -1, Int(0))], ["int"])])
    mod["migrations"] = ["CREATE TABLE IF NOT EXISTS audit (id INTEGER)",
                         "ALTER TABLE audit ADD COLUMN note TEXT"]
    files.append(("ok-db-migrations", jd({"irVersion": "1", "module": mod})))
    # D-M1-137: migrations alone link the database archive, so a module whose
    # only database use is its migrations is an accepted case, not a refusal.
    mod = MOD([MAIN()])
    mod["migrations"] = ["CREATE TABLE t (id TEXT)"]
    files.append(("ok-db-migrations-only", jd({"irVersion": "1", "module": mod})))
    port_service = DOC([FN("route_GET__2f", [], [], rtype="OrbitResponse*",
                           route={"method": "GET", "path": "/"})])
    port_service["module"]["routePort"] = 8080
    files.append(("ok-route-port", jd(port_service)))
    # D-M1-146: a route service with a migration is inside the subset.
    db_service = DOC([FN("route_one", [], [], rtype="OrbitResponse*",
                         route={"method": "GET", "path": "/"})])
    db_service["module"]["migrations"] = ["CREATE TABLE test (id INTEGER)"]
    files.append(("ok-route-database", jd(db_service)))
    files.append(("ok-word-arith-print",
                  jd(DOC([FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["void*"],
                             rtype="void*", params=["x"], ptypes=["void*"]),
                          MAIN([I("arg", -1, Int(2147483647)),
                                I("call", 0, Str("id"), Int(1)),
                                I("arg", -1, Int(1)),
                                I("call", 1, Str("id"), Int(1)),
                                I("add", 2, Reg(0), Reg(1)),
                                I("arg", -1, Reg(2)),
                                I("call", 3, Str("print"), Int(1)),
                                I("sub", 4, Reg(2), Reg(1)),
                                I("mul", 5, Reg(4), Reg(1)),
                                I("add", 6, Reg(5), Reg(1)),
                                I("eq", 7, Reg(6), Int(2147483648)),
                                I("jump_if_false", -1, Reg(7), Lab(1)),
                                I("ret", -1, Int(7)),
                                I("label", -1, Lab(1)),
                                I("ret", -1, Int(1))],
                               ["void*", "void*", "void*", "void", "void*", "void*",
                                "int", "bool"])]))))
    files.append(("ok-copy-int-into-float",
                  jd(DOC([MAIN([I("load_const", 0, Int(-7)),
                                I("copy", 1, Reg(0)),
                                I("arg", -1, Reg(1)),
                                I("call", 2, Str("print"), Int(1)),
                                I("ret", -1, Int(0))],
                               ["int", "float", "void"])]))))
    # D-M1-94: an int is 64 bits.
    files.append(("ok-int64-literal-wrap",
                  jd(DOC([MAIN([I("load_const", 0, Int(9223372036854775807)),
                                I("add", 1, Reg(0), Int(1)),
                                I("arg", -1, Reg(1)),
                                I("call", 2, Str("print"), Int(1)),
                                I("ret", -1, Int(3))],
                               ["int", "int", "void"])]))))
    files.append(("ok-int64-wide-arg",
                  jd(DOC([FN("id", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["int"],
                             params=["x"], ptypes=["int"]),
                          MAIN([I("arg", -1, Int(4294967296)),
                                I("call", 0, Str("id"), Int(1)),
                                I("arg", -1, Reg(0)),
                                I("call", 1, Str("print"), Int(1)),
                                I("ret", -1, Int(4294967297))],
                               ["int", "void"])]))))
    files.append(("ok-int64-global",
                  jd(DOC([MAIN([I("load_var", 0, Sym("BIGG")),
                                I("arg", -1, Reg(0)),
                                I("call", 1, Str("print"), Int(1)),
                                I("ret", -1, Int(0))],
                               ["int", "void"])],
                          globals_=[G("BIGG", "unknown", Str("9223372036854775807"))]))))

    def div_trap(op, n, d):
        return jd(DOC([MAIN([I("load_const", 0, Int(n)),
                             I("load_const", 1, Int(d)),
                             I(op, 2, Reg(0), Reg(1)),
                             I("arg", -1, Reg(2)),
                             I("call", 3, Str("print"), Int(1)),
                             I("ret", -1, Int(1))],
                            ["int", "int", "int", "void"])]))

    # D-M1-95: a zero divisor and INT64_MIN by -1 stop the program with status 2.
    files.append(("ok-div-zero-trap", div_trap("div", 7, 0)))
    files.append(("ok-mod-zero-trap", div_trap("mod", 7, 0)))
    files.append(("ok-div-overflow-trap", div_trap("div", -9223372036854775808, -1)))
    files.append(("ok-mod-overflow-trap", div_trap("mod", -9223372036854775808, -1)))
    files.append(("ok-div-minus-one",
                  jd(DOC([MAIN([I("load_const", 0, Int(9223372036854775807)),
                                I("load_const", 1, Int(-1)),
                                I("div", 2, Reg(0), Reg(1)),
                                I("arg", -1, Reg(2)),
                                I("call", 3, Str("print"), Int(1)),
                                I("mod", 4, Reg(0), Reg(1)),
                                I("arg", -1, Reg(4)),
                                I("call", 5, Str("print"), Int(1)),
                                I("ret", -1, Int(0))],
                               ["int", "int", "int", "void", "int", "void"])]))))

    # D-M1-97: the trap names the file and the line the IR carries.
    for ln_name, ln_op in (("div", "div"), ("mod", "mod")):
        ln_doc = DOC([MAIN([I("load_const", 0, Int(7)), I("load_const", 1, Int(0)),
                            I(ln_op, 2, Reg(0), Reg(1), line=12),
                            I("ret", -1, Int(1))], ["int", "int", "int"])])
        ln_doc["module"]["sourceName"] = "trap.orb"
        files.append(("ok-%s-trap-line" % ln_name, jd(ln_doc)))
    ln_doc = DOC([MAIN([I("load_const", 0, Int(7)), I("load_const", 1, Int(0)),
                        I("div", 2, Reg(0), Reg(1)),
                        I("ret", -1, Int(1))], ["int", "int", "int"])])
    ln_doc["module"]["sourceName"] = ""
    files.append(("ok-div-trap-no-source", jd(ln_doc)))

    # D-M1-96: constant divisors over 64-bit dividends.
    cd_ns = [9223372036854775807, -9223372036854775808, -1, 1, 12345678901234567, -4294967297]
    cd_ds = [3, 7, -7, 10, 1000000007, 4294967297, -4294967296, 4611686018427387904,
             9223372036854775807, -9223372036854775807, 2, -2, 641]
    cd_ins, cd_types = [], []
    for cd_n in cd_ns:
        for cd_d in cd_ds:
            for cd_op in ("div", "mod"):
                base = len(cd_types)
                cd_ins += [I("load_const", base, Int(cd_n)),
                           I(cd_op, base + 1, Reg(base), Int(cd_d)),
                           I("arg", -1, Reg(base + 1)),
                           I("call", base + 2, Str("print"), Int(1))]
                cd_types += ["int", "int", "void"]
    cd_ins.append(I("ret", -1, Int(0)))
    files.append(("ok-div-const-64", jd(DOC([MAIN(cd_ins, cd_types)]))))
    mod = MOD([MAIN([I("load_var", 0, Sym("Shape_TAG_Dot")),
                     I("ret", -1, Reg(0))], ["unknown"])])
    mod["types"] = [{"name": "Shape", "kind": "union_type", "variants": ["Dot"],
                     "richVariants": ["int"], "methods": []}]
    files.append(("ok-infer-union-tag", jd({"irVersion": "1", "module": mod})))
    # D-M1-21: a frame that reserves the result scratch of the list calls and
    # the immediate slots of the literal operands at the same time. The list
    # round-trip is fixture 18's, so the length is the one the oracle verifies;
    # the add puts a literal into a frame whose offsets neighbour the scratch.
    files.append(("ok-lit-operands",
                  jd(DOC([MAIN([I("list_create", 0, Int(8), Int(3), ek=2),
                                I("load_const", 1, Int(10)),
                                I("list_push", 2, Reg(0), Reg(1), ek=2),
                                I("load_const", 3, Int(20)),
                                I("list_push", 4, Reg(0), Reg(3), ek=2),
                                I("load_const", 5, Int(30)),
                                I("list_push", 6, Reg(0), Reg(5), ek=2),
                                I("decl_var", -1, Sym("xs"), Reg(0)),
                                I("load_var", 7, Sym("xs")),
                                I("list_len", 8, Reg(7)),
                                I("add", 9, Reg(8), Int(2)),
                                I("ret", -1, Reg(9))],
                               ["list", "int", "void", "int", "void", "int",
                                "void", "list", "int", "int"])]))))
    # D-M1-22: reading a parameter by name is reading its `arg` binding, so a
    # body that never touches the bound register still sees the argument.
    sum2 = FN("sum2",
              [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
               I("load_var", 2, Sym("x")), I("load_var", 3, Sym("y")),
               I("add", 4, Reg(2), Reg(3)), I("ret", -1, Reg(4))],
              Types(5), params=["x", "y"], ptypes=["int", "int"])
    files.append(("ok-load-var-param",
                  jd(DOC([sum2, MAIN([I("arg", -1, Int(20)), I("arg", -1, Int(22)),
                                      I("call", 0, Sym("sum2"), Int(2)),
                                      I("ret", -1, Reg(0))], ["int"])]))))
    # D-M1-23: a string `add` concatenates, spreading a scalar side through the
    # runtime converters; outside main the arena is r6_arena. Both a non-main
    # int spread (rcx carries the value) and a non-main bool spread (rcx is the
    # arena, rdx the value) must build and run.
    ints = FN("ints",
              [I("arg", 0, Int(0)), I("load_var", 1, Sym("n")),
               I("add", 2, Str("n="), Reg(1)), I("ret", -1, Reg(2))],
              ["int", "int", "unknown"], rtype="string",
              params=["n"], ptypes=["int"])
    bools = FN("bools",
               [I("arg", 0, Int(0)), I("load_var", 1, Sym("b")),
                I("add", 2, Str("b="), Reg(1)), I("ret", -1, Reg(2))],
               ["bool", "bool", "unknown"], rtype="string",
               params=["b"], ptypes=["bool"])
    files.append(("ok-add-string-spread",
                  jd(DOC([ints, bools,
                          MAIN([I("arg", -1, Int(40)),
                                I("call", 0, Sym("ints"), Int(1)),
                                I("eq", 1, Reg(0), Str("n=40")),
                                I("jump_if_false", -1, Reg(1), Lab(1)),
                                I("arg", -1, Bool(True)),
                                I("call", 2, Sym("bools"), Int(1)),
                                I("eq", 3, Reg(2), Str("b=true")),
                                I("jump_if_false", -1, Reg(3), Lab(1)),
                                I("load_const", 4, Int(42)),
                                I("ret", -1, Reg(4)),
                                I("label", -1, Lab(1)),
                                I("load_const", 4, Int(0)),
                                I("ret", -1, Reg(4))],
                               ["string", "bool", "string", "bool", "int"])]))))
    # D-M1-26: the three measured reductions of the builtin `print`, the
    # pinned no-op for any other arity, and the interception by name that
    # shadows a declared extern of the same name (the corpus form: dest typed
    # from the extern's int return and never stored).
    files.append(("ok-print-noop",
                  jd(DOC([MAIN([I("call", -1, Str("print"), Int(0)),
                                I("arg", -1, Int(1)),
                                I("arg", -1, Int(2)),
                                I("call", -1, Str("print"), Int(2)),
                                I("load_const", 0, Int(7)),
                                I("ret", -1, Reg(0))], ["int"])]))))
    files.append(("ok-print-inline-literals",
                  jd(DOC([MAIN([I("arg", -1, Str("hi")),
                                I("call", -1, Str("print"), Int(1)),
                                I("arg", -1, Int(3)),
                                I("call", -1, Str("print"), Int(1)),
                                I("load_const", 0, Int(0)),
                                I("ret", -1, Reg(0))], ["int"])]))))
    show = FN("show", [I("arg", 0, Int(0)),
                       I("load_var", 1, Sym("x")),
                       I("arg", -1, Reg(1)),
                       I("call", -1, Str("print"), Int(1)),
                       I("ret")],
              ["float", "float"], rtype="void", params=["x"], ptypes=["float"])
    files.append(("ok-print-nonmain-float",
                  jd(DOC([show,
                          MAIN([I("load_const", 0, Flt(2.5)),
                                I("arg", -1, Reg(0)),
                                I("call", -1, Str("show"), Int(1)),
                                I("load_const", 1, Int(0)),
                                I("ret", -1, Reg(1))], ["float", "int"])]))))
    declare = FN("print", [], ["int"], rtype="int", extern=True,
                 params=["s"], ptypes=["string"])
    files.append(("ok-print-shadowed-extern",
                  jd(DOC([declare,
                          MAIN([I("arg", -1, Str("x")),
                                I("call", 0, Str("print"), Int(1)),
                                I("load_const", 1, Int(0)),
                                I("ret", -1, Reg(1))], ["int", "int"])]))))
    # D-M1-27: the arena is prepended to a declared extern in the enumerated
    # family. The float member proves the argument shift is positional for both
    # register files. A local function carrying an arena-family name cannot be
    # a control: the runtime already defines that symbol, so the link fails
    # before any injection could be observed.
    fl = FN("orbit_float_to_string", [], ["string"], rtype="string", extern=True,
            params=["v"], ptypes=["float"])
    files.append(("ok-arena-extern-float",
                  jd(DOC([fl,
                          MAIN([I("load_const", 0, Flt(2.5)),
                                I("arg", -1, Reg(0)),
                                I("call", 1, Str("orbit_float_to_string"), Int(1)),
                                I("arg", -1, Reg(1)),
                                I("call", -1, Str("print"), Int(1)),
                                I("load_const", 2, Int(0)),
                                I("ret", -1, Reg(2))], ["float", "string", "int"])]))))
    # D-M1-28: a void function returns without reading the value its ret
    # carries; both pinned arms emit a bare `return;` (c_backend.orb:3435-3445,
    # :3466-3471). The register here is an int, which would be a mismatch if it
    # were read - the corpus shape is the destination of the void call.
    tailfn = FN("tail",
                [I("arg", -1, Str("plain")),
                 I("call", 0, Str("print"), Int(1)),
                 I("ret", -1, Reg(0))],
                ["int"], rtype="void")
    files.append(("ok-void-ret-value",
                  jd(DOC([tailfn,
                          MAIN([I("call", -1, Str("tail"), Int(0)),
                                I("load_const", 0, Int(0)),
                                I("ret", -1, Reg(0))], ["int"])]))))
    # D-M1-29: `.len()` on a string is the same list_len opcode when the
    # builder did not know the receiver's type; the pinned arm lowers it to
    # orbit_string_len (c_backend.orb:3615-3621).
    files.append(("ok-list-len-string",
                  jd(DOC([MAIN([I("load_const", 0, Str("abc")),
                                I("list_len", 1, Reg(0)),
                                I("ret", -1, Reg(1))],
                               ["string", "int"])]))))
    # D-M1-30: the builder emits list_create with elemKind 0 when the first
    # push decides the element type; the runtime starts OPAQUE and adopts it
    # (collections.c:170, :102-116).
    files.append(("ok-list-create-opaque",
                  jd(DOC([MAIN([I("list_create", 0, Int(8), Int(0)),
                                I("load_const", 1, Int(41)),
                                I("list_push", 2, Reg(0), Reg(1), ek=2),
                                I("load_const", 3, Int(0)),
                                I("list_get", 4, Reg(0), Reg(3), ek=2),
                                I("ret", -1, Reg(4))],
                               ["list", "int", "void", "int", "int"])]))))
    # D-M1-31: a bool is a number to the pinned comparison arms, and a string
    # against a number is the word fallthrough. Both results are used, so the
    # control asserts the value and not only that the pair builds.
    files.append(("ok-compare-bool-word",
                  jd(DOC([MAIN([I("load_const", 0, Sym("true")),
                                I("load_const", 1, Int(0)),
                                I("gt", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("load_const", 3, Int(41)),
                                I("ret", -1, Reg(3)),
                                I("label", -1, Lab(1)),
                                I("load_const", 3, Int(0)),
                                I("ret", -1, Reg(3))],
                               ["bool", "int", "bool", "int"])]))))
    files.append(("ok-compare-string-word",
                  jd(DOC([MAIN([I("load_const", 0, Int(5)),
                                I("load_const", 1, Str("5")),
                                I("eq", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("load_const", 3, Int(0)),
                                I("ret", -1, Reg(3)),
                                I("label", -1, Lab(1)),
                                I("load_const", 3, Int(41)),
                                I("ret", -1, Reg(3))],
                               ["int", "string", "bool", "int"])]))))
    # D-M1-31: operand order matters for the relational lowering. With the int
    # first, the int has to stay in the compare destination so `setg` reads
    # int - bool; an inverted compare answers 0 here, not 41.
    files.append(("ok-compare-int-bool",
                  jd(DOC([MAIN([I("load_const", 0, Int(1)),
                                I("load_const", 1, Sym("false")),
                                I("gt", 2, Reg(0), Reg(1)),
                                I("jump_if_false", -1, Reg(2), Lab(1)),
                                I("load_const", 3, Int(41)),
                                I("ret", -1, Reg(3)),
                                I("label", -1, Lab(1)),
                                I("load_const", 3, Int(0)),
                                I("ret", -1, Reg(3))],
                               ["int", "bool", "bool", "int"])]))))
    # D-M1-32: a list spelling is one pointer. The parameter binds, reads by
    # name, is passed, and its element comes back: 41 travels into `first` and
    # out through the return value.
    files.append(("ok-param-list-spelling",
                  jd(DOC([FN("first", [I("arg", 0, Int(0)),
                                       I("load_var", 1, Sym("xs")),
                                       I("load_const", 2, Int(0)),
                                       I("list_get", 3, Reg(1), Reg(2), ek=2),
                                       I("ret", -1, Reg(3))],
                                  ["list", "list", "int", "int"], params=["xs"],
                                  ptypes=["list<int>"]),
                           MAIN([I("list_create", 0, Int(8), Int(2)),
                                 I("load_const", 1, Int(41)),
                                 I("list_push", 2, Reg(0), Reg(1), ek=2),
                                 I("arg", -1, Reg(0)),
                                 I("call", 3, Sym("first"), Int(1)),
                                 I("ret", -1, Reg(3))],
                                ["list", "int", "void", "int"])]))))
    # D-M1-32: the C type map answers the list pointer for `List` as well
    # (c_backend.orb:477), and the builder serializes that spelling into
    # registerTypes when the source names the type that way.
    files.append(("ok-list-capital-spelling",
                  jd(DOC([MAIN([I("list_create", 0, Int(8), Int(2)),
                                I("load_const", 1, Int(41)),
                                I("list_push", 2, Reg(0), Reg(1), ek=2),
                                I("list_len", 3, Reg(0)),
                                I("load_const", 4, Int(40)),
                                I("add", 5, Reg(3), Reg(4)),
                                I("ret", -1, Reg(5))],
                               ["List", "int", "void", "int", "int", "int"])]))))
    # D-M1-33: the text is the type. Two unknown-typed constants add to 41.
    files.append(("ok-global-unknown-type",
                  jd(DOC([MAIN([I("load_var", 0, Sym("LIMIT")),
                                I("load_var", 1, Sym("NEG")),
                                I("add", 2, Reg(0), Reg(1)),
                                I("ret", -1, Reg(2))],
                               ["int", "int", "int"])],
                          globals_=[G("LIMIT", "unknown", Str("43")),
                                    G("NEG", "unknown", Str("-2"))]))))
    # D-M1-33 boundary: the parse admits the whole int32 range and stops there.
    # `2147483647` and `-2147483648` are the last texts inside it;
    # `x-global-int-overflow` and `x-global-int-underflow` are the first outside.
    files.append(("ok-global-int32-max",
                  jd(DOC([MAIN([I("load_var", 0, Sym("MAXI")),
                                I("ret", -1, Reg(0))], ["int"])],
                          globals_=[G("MAXI", "unknown", Str("2147483647"))]))))
    files.append(("ok-global-int32-min",
                  jd(DOC([MAIN([I("load_var", 0, Sym("MINI")),
                                I("ret", -1, Reg(0))], ["int"])],
                          globals_=[G("MINI", "unknown", Str("-2147483648"))]))))
    enum_mod = MOD([MAIN()])
    enum_mod["types"] = [{"name": "Color", "kind": "enumeration",
                          "variants": ["Red", "Green"], "richVariants": ["", ""],
                          "methods": []}]
    files.append(("ok-enum-kind-unit", jd({"irVersion": "1", "module": enum_mod})))
    echo = FN("echo", [I("arg", 0, Int(0)), I("ret", -1, Reg(0))], ["int"],
              params=["v"], ptypes=["int"])
    seven = FN("seven", [I("result_ok", 0, Int(7)), I("ret", -1, Reg(0))], ["result"],
               rtype="result")
    files.append(("ok-result-unwrap-unread",
                  jd(DOC([seven, MAIN([I("call", 0, Str("seven"), Int(0)),
                                       I("result_is_ok", 1, Reg(0)),
                                       I("result_unwrap", 2, Reg(0)),
                                       I("jump_if_false", -1, Reg(1), Lab(1)),
                                       I("ret", -1, Int(1)),
                                       I("label", -1, Lab(1)),
                                       I("ret", -1, Int(2))],
                                      ["result", "bool", "unknown"])]))))
    files.append(("ok-dead-unknown-slot",
                  jd(DOC([MAIN([I("load_const", 0, Int(7)), I("ret", -1, Reg(0))],
                               ["int", "unknown", "unknown"])]))))
    files.append(("ok-opaque-read-int-param",
                  jd(DOC([echo, MAIN([I("list_create", 0, Int(8), Int(1), ek=2),
                                      I("load_const", 1, Int(9)),
                                      I("list_push", -1, Reg(0), Reg(1), ek=2),
                                      I("load_const", 2, Int(0)),
                                      I("list_get", 3, Reg(0), Reg(2), ek=0),
                                      I("arg", -1, Reg(3)),
                                      I("call", 4, Str("echo"), Int(1)),
                                      I("ret", -1, Reg(4))],
                                     ["list", "int", "int", "unknown", "int"])]))))
    twice = FN("rtmod_twice", [I("arg", 0, Int(0)), I("add", 1, Reg(0), Reg(0)),
                               I("ret", -1, Reg(1))],
               Types(2), params=["a"], ptypes=["int"])
    via = FN("rtmod_probe_twice_sum",
             [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
              I("add", 2, Reg(0), Reg(1)), I("arg", -1, Reg(2)),
              I("call", 3, Sym("rtmod_twice"), Int(1)), I("ret", -1, Reg(3))],
             Types(4), params=["a", "b"], ptypes=["int", "int"], export=True)
    files.append(("ok-runtime-module-object", jd(RTDOC([twice, via, RT_ADD()]))))
    is_null = FN("is_null", [I("arg", 0, Int(0)), I("load_const", 1, Sym("NULL")),
                             I("eq", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
                 ["string", "NULL", "bool"], rtype="bool", params=["s"], ptypes=["string"])
    not_null = FN("not_null", [I("arg", 0, Int(0)), I("load_const", 1, Sym("NULL")),
                               I("ne", 2, Reg(0), Reg(1)), I("ret", -1, Reg(2))],
                  ["string", "NULL", "bool"], rtype="bool", params=["s"], ptypes=["string"])
    files.append(("ok-string-null-compare",
                  jd(DOC([is_null, not_null, MAIN([
                      I("load_const", 0, Str("here")), I("load_const", 1, Str("")),
                      I("arg", -1, Reg(0)), I("call", 2, Str("is_null"), Int(1)),
                      I("jump_if_false", -1, Reg(2), Lab(1)), I("ret", -1, Int(11)),
                      I("label", -1, Lab(1)),
                      I("arg", -1, Reg(1)), I("call", 3, Str("is_null"), Int(1)),
                      I("jump_if_false", -1, Reg(3), Lab(2)), I("ret", -1, Int(12)),
                      I("label", -1, Lab(2)),
                      I("arg", -1, Reg(0)), I("call", 4, Str("not_null"), Int(1)),
                      I("jump_if_false", -1, Reg(4), Lab(3)),
                      I("load_const", 5, Sym("NULL")),
                      I("eq", 6, Reg(1), Reg(5)),
                      I("jump_if_false", -1, Reg(6), Lab(4)), I("ret", -1, Int(14)),
                      I("label", -1, Lab(4)),
                      I("ne", 7, Reg(1), Reg(5)),
                      I("jump_if_false", -1, Reg(7), Lab(3)),
                      I("arg", -1, Reg(0)), I("call", 8, Str("print"), Int(1)),
                      I("arg", -1, Str("not null")), I("call", 9, Str("print"), Int(1)),
                      I("ret", -1, Int(42)),
                      I("label", -1, Lab(3)), I("ret", -1, Int(13))],
                      ["string", "string", "bool", "bool", "bool", "NULL", "bool", "bool",
                       "void", "void"])]))))
    files.append(("ok-string-null-argument",
                  jd(DOC([is_null, MAIN([I("load_const", 0, Sym("NULL")),
                                         I("arg", -1, Reg(0)),
                                         I("call", 1, Str("is_null"), Int(1)),
                                         I("jump_if_false", -1, Reg(1), Lab(1)),
                                         I("ret", -1, Int(42)),
                                         I("label", -1, Lab(1)),
                                         I("ret", -1, Int(1))],
                                        ["NULL", "bool"])]))))
    files.append(("ok-runtime-module-null-compare",
                  jd(RTDOC([FN("rtmod_null_compare",
                               [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                                I("load_const", 2, Sym("NULL")),
                                I("eq", 3, Reg(1), Reg(2)), I("ne", 4, Reg(0), Reg(2)),
                                I("ne", 5, Reg(1), Reg(2)), I("eq", 6, Reg(2), Reg(0)),
                                I("ret", -1, Int(0))],
                               ["RtArena", "string", "NULL", "bool", "bool", "bool", "bool"],
                               params=["a", "s"], ptypes=["RtArena", "string"],
                               export=True)]))))
    files.append(("ok-runtime-module-arena-var",
                  jd(RTDOC([FN("rtmod_arena_var",
                               [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                                I("decl_var", -1, Sym("a"), Reg(0)),
                                I("load_var", 2, Sym("a")), I("copy", 3, Reg(2)),
                                I("decl_var", -1, Sym("b"), Reg(3)),
                                I("load_var", 4, Sym("b")), I("store_var", -1, Sym("b"), Reg(4)),
                                I("load_var", 5, Sym("b")),
                                I("str_len", 6, Reg(1)), I("bytes_alloc", 7, Reg(6), Reg(5)),
                                I("ret", -1, Reg(7))],
                               ["RtArena", "string", "RtArena", "RtArena", "RtArena",
                                "RtArena", "int", "string"], rtype="string",
                               params=["a", "s"], ptypes=["RtArena", "string"],
                               export=True)]))))
    files.append(("ok-runtime-module-slice",
                  jd(RTDOC([FN("rtmod_slice_tail",
                               [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                                I("str_offset", 2, Reg(0), Reg(1)), I("str_len", 3, Reg(2)),
                                I("bytes_alloc", 4, Reg(3)),
                                I("bytes_copy", -1, Reg(4), Reg(2), Reg(3)),
                                I("ret", -1, Reg(4))],
                               ["string", "int", "string", "int", "string"], rtype="string",
                               params=["s", "from"], ptypes=["string", "int"],
                               export=True)]))))
    files.append(("ok-runtime-module-arena",
                  jd(RTDOC([FN("rtmod_bytes_in",
                               [I("arg", 0, Int(0)), I("arg", 1, Int(1)),
                                I("str_len", 2, Reg(1)), I("bytes_alloc", 3, Reg(2), Reg(0)),
                                I("ret", -1, Reg(3))],
                               ["RtArena", "string", "int", "string"], rtype="string",
                               params=["a", "s"], ptypes=["RtArena", "string"],
                               export=True)]))))
    files.append(("ok-runtime-module-bytes",
                  jd(RTDOC([FN("rtmod_bytes_copy_first",
                               [I("arg", 0, Int(0)), I("str_len", 1, Reg(0)),
                                I("bytes_alloc", 2, Reg(1)), I("load_const", 3, Int(0)),
                                I("byte_load", 4, Reg(0), Reg(3)),
                                I("byte_store", -1, Reg(2), Reg(3), Reg(4)),
                                I("byte_load", 5, Reg(2), Reg(3)), I("ret", -1, Reg(5))],
                               ["string", "int", "string", "int", "int", "int"],
                               params=["s"], ptypes=["string"], export=True)]))))
    files.append(("ok-runtime-module-rtptr",
                  jd(RTDOC([FN("rtmod_ext_ptr", [], [], rtype="int", extern=True,
                               params=["a", "p"], ptypes=["RtArena", "RtPtr"]),
                            FN("rtmod_rtptr",
                               [I("arg", 0, Int(0)), I("arg", 1, Int(1)), I("arg", 2, Int(2)),
                                I("load_const", 3, Int(8)),
                                I("str_offset", 4, Reg(0), Reg(3)),
                                I("reinterpret", 5, Reg(4)), I("reinterpret", 6, Reg(1)),
                                I("decl_var", -1, Sym("q"), Reg(6)),
                                I("load_var", 7, Sym("q")), I("copy", 8, Reg(7)),
                                I("store_var", -1, Sym("q"), Reg(8)),
                                I("load_const", 9, Sym("NULL")),
                                I("eq", 10, Reg(8), Reg(9)), I("ne", 11, Reg(5), Reg(9)),
                                I("eq", 12, Reg(9), Reg(0)),
                                I("arg", -1, Reg(2)), I("arg", -1, Reg(8)),
                                I("call", 13, Str("rtmod_ext_ptr"), Int(2)),
                                I("ret", -1, Reg(13))],
                               ["RtPtr", "string", "RtArena", "int", "RtPtr", "string", "RtPtr",
                                "RtPtr", "RtPtr", "NULL", "bool", "bool", "bool", "int"],
                               params=["p", "s", "a"], ptypes=["RtPtr", "string", "RtArena"],
                               export=True)]))))
    files.append(("ok-runtime-module-mem",
                  jd(RTDOC([FN("rtmod_mem",
                               [I("arg", 0, Int(0)),
                                I("load_const", 1, Int(8)), I("load_const", 2, Int(16)),
                                I("mem_load", 3, Reg(0), Reg(1), ek=8),
                                I("mem_load", 4, Reg(0), Reg(1), ek=4),
                                I("mem_load", 5, Reg(0), Reg(2), ek=8),
                                I("mem_store", -1, Reg(0), Reg(1), Reg(3), ek=8),
                                I("mem_store", -1, Reg(0), Reg(2), Reg(4), ek=4),
                                I("mem_store", -1, Reg(0), Reg(2), Reg(5), ek=8),
                                I("ret", -1, Reg(3))],
                               ["RtPtr", "int", "int", "int", "int", "RtPtr"],
                               params=["p"], ptypes=["RtPtr"], export=True)]))))
    files.append(("ok-runtime-module-float-bits",
                  jd(RTDOC([FN("rtmod_float_bits",
                               [I("arg", 0, Int(0)),
                                I("float_bits", 1, Reg(0)), I("bits_float", 2, Reg(1)),
                                I("ret", -1, Reg(1))],
                               ["float", "int", "float"],
                               params=["x"], ptypes=["float"], export=True)]))))
    files.append(("ok-runtime-module-result",
                  jd(RTDOC([FN("rtmod_result",
                               [I("arg", 0, Int(0)),
                                I("load_const", 1, Int(7)), I("load_const", 2, Str("bad")),
                                I("result_ok", 3, Reg(0)), I("result_ok", 4, Reg(1)),
                                I("result_err", 5, Reg(1), Reg(2)),
                                I("result_err", 6, Reg(2), Reg(1)),
                                I("result_err", 7, Reg(1)),
                                I("ret", -1, Reg(3))],
                               ["RtPtr", "int", "string", "result", "result", "result",
                                "result", "result"], rtype="result",
                               params=["p"], ptypes=["RtPtr"], export=True)]))))
    return files


def build_manifest(reject, accept_files):
    del accept_files  # local accept files are emitted from build_accept_files()
    return {
        "reject": [dict({"file": f"cases/{c['stem']}.json", "exit": 1, "code": c["code"],
                         "rule": c["rule"], "note": c["note"]},
                        **({"args": c["args"]} if "args" in c else {}),
                        **({"env": c["env"]} if "env" in c else {}))
                   for c in reject],
        "accept": [
            {"file": "../../tests/diff/fixtures/01-int-call.json", "run_exit": 42,
             "run_stdout": "M1-add\r\n\r\n", "rule": "corpus",
             "note": "valid m1 fixture compiles, runs and prints"},
            {"file": "../../tests/diff/fixtures/27-call-string-target.json",
             "run_exit": 42, "run_stdout": "string-target\r\n\r\n", "rule": "D-M1-18",
             "note": "String call targets and a void-typed destination compile and run"},
            {"file": "cases/ok-extern-body.json", "run_exit": 7, "rule": "V-18 (E-09)",
             "note": "extern body is parsed and ignored, never emitted"},
            {"file": "cases/ok-untargeted-label.json", "run_exit": 5, "rule": "E-07",
             "note": "label never targeted by a jump is accepted"},
            {"file": "cases/ok-call-arity-suffix.json", "run_exit": 9, "rule": "V-13 (E-05)",
             "note": "call consumes exactly operand2 pending args; zero consumes none"},
            {"file": "cases/ok-call-void-dest.json", "run_exit": 6, "rule": "D-M1-18",
             "note": "a void call may carry a void-typed destination (builder form)"},
            {"file": "cases/ok-model-ctor.json", "run_exit": 11, "rule": "D-M1-11",
             "note": "model constructor + field load round-trip inside main"},
            {"file": "cases/ok-union-ctor.json", "run_exit": 11, "rule": "D-M1-12",
             "note": "union constructor + tag + data round-trip inside main"},
            {"file": "cases/ok-union-ctor-qualified.json", "run_exit": 11, "rule": "D-M1-136",
             "note": "the owner-qualified constructor target builds and the payload arrives"},
            {"file": "cases/ok-union-two-owners.json", "run_exit": 7, "rule": "D-M1-136",
             "note": "two unions declare Same; the owner in the target chooses the payload type"},
            {"file": "cases/ok-dead-undefined-call.json", "run_exit": 7, "rule": "D-M1-65",
             "note": "functions main does not reach, one binding the other as a value, are not emitted"},
            {"file": "cases/ok-fn-value.json", "run_exit": 42, "rule": "D-M1-14",
             "note": "function value binding + indirect call round-trip (f(41) == 42)"},
            {"file": "cases/ok-fn-extern.json", "run_exit": 98, "rule": "D-M1-14",
             "note": "extern function value binding (orbit_string_at(\"abc\", 1) == 98)"},
            {"file": "../../tests/diff/fixtures/28-sym-literals.json",
             "run_exit": 42, "run_stdout": "", "rule": "D-M1-19",
             "note": "emitter Sym bool/float literals compile and run"},
            {"file": "../../tests/diff/fixtures/29-decl-var-literals.json",
             "run_exit": 42, "run_stdout": "ok\r\n", "rule": "D-M1-19",
             "note": "emitter inline literal decl_var initializers compile and run"},
            {"file": "cases/ok-sym-bool-literal.json", "run_exit": 5, "rule": "D-M1-19",
             "note": "Sym \"true\" lowers as the bool literal and drives the branch"},
            {"file": "cases/ok-sym-float-literal.json", "run_exit": 6, "rule": "D-M1-19",
             "note": "Sym \"0.5\" and \"5e-1\" lower as equal float literals"},
            {"file": "cases/ok-decl-var-literal.json", "run_exit": 3, "rule": "D-M1-19",
             "note": "inline Int/String/Bool decl_var initializers fill the local slot"},
            {"file": "cases/ok-infer-eq-bool.json", "run_exit": 5, "rule": "D-M1-20",
             "note": "an unknown comparison destination is recovered as bool"},
            {"file": "cases/ok-infer-load-var.json", "run_exit": 3, "rule": "D-M1-20",
             "note": "an unknown load_var destination takes the local's declared type"},
            {"file": "cases/ok-infer-neg-chain.json", "run_exit": 5, "rule": "D-M1-20",
             "note": "an unknown neg destination takes its operand's type, twice"},
            {"file": "cases/ok-infer-call-return.json", "run_exit": 7, "rule": "D-M1-20",
             "note": "an unknown call destination takes the callee's return type"},
            {"file": "cases/ok-infer-arg-param.json", "run_exit": 33, "rule": "D-M1-20",
             "note": "an unknown arg binding takes the parameter's declared type"},
            {"file": "cases/ok-infer-list-create.json", "run_exit": 8, "rule": "D-M1-20",
             "note": "an unknown list_create destination is recovered as list"},
            {"file": "cases/ok-voidptr-retype-load-var.json", "run_exit": 3, "rule": "D-M1-84",
             "note": "a void* load_var destination takes the local's declared type"},
            {"file": "cases/ok-voidptr-call-roundtrip.json", "run_exit": 42, "rule": "D-M1-84",
             "note": "an int goes into a void* parameter and a void* word into an int parameter"},
            {"file": "cases/ok-voidptr-call-dest-int.json", "run_exit": 9, "rule": "D-M1-84",
             "note": "a void* return lands in an int register as the sign-extended low 32 bits"},
            {"file": "cases/ok-bitwise-literal-operands.json", "run_exit": 12, "rule": "D-M1-85",
             "note": "inline literal operands of the bitwise and shift opcodes, count & 63 and arithmetic shr; the exit code is the low 32 bits of 8589934604"},
            {"file": "cases/ok-object-set-get.json", "run_exit": 5, "rule": "D-M1-86",
             "note": "orbit_object_create, a setter and two getter reads, one of a key never stored"},
            {"file": "cases/ok-db-link.json", "rule": "D-M1-87",
             "note": "a module with an orbit_db_* extern links the DB archive and the SQLite import library (build only: the run needs sqlite3.dll on PATH)"},
            {"file": "cases/ok-db-migrations.json", "rule": "D-M1-92",
             "note": "a module with an orbit_db_* extern and two migrations links the DB archive and builds (build only: the run needs sqlite3.dll on PATH)"},
            {"file": "cases/ok-db-migrations-only.json", "rule": "D-M1-137",
             "note": "a module with one migration and no orbit_db_* extern links the DB archive and builds (build only: the run needs sqlite3.dll on PATH)"},
            {"file": "cases/ok-route-port.json", "rule": "V-21",
             "note": "a service can link without main and carry an explicit port (build only)"},
            {"file": "cases/ok-route-database.json", "rule": "D-M1-146",
             "note": "a route service with a migration links the DB archive and builds (build only: the run needs sqlite3.dll on PATH)"},
            {"file": "cases/ok-word-arith-print.json", "run_exit": 7,
             "run_stdout": "2147483648\r\n", "rule": "D-M1-91",
             "note": "add, sub and mul over void* words and an int destination are the same 64-bit word, and print writes the whole word"},
            {"file": "cases/ok-copy-int-into-float.json", "run_exit": 0,
             "run_stdout": "-7.0\r\n", "rule": "D-M1-93",
             "note": "an int register copied into a float register is converted, as the pin's C assignment does"},
            {"file": "cases/ok-int64-literal-wrap.json", "run_exit": 3,
             "run_stdout": "-9223372036854775808\r\n", "rule": "D-M1-94",
             "note": "INT64_MAX plus one wraps to INT64_MIN and print writes the 64-bit value"},
            {"file": "cases/ok-int64-wide-arg.json", "run_exit": 1,
             "run_stdout": "4294967296\r\n", "rule": "D-M1-94",
             "note": "a literal argument wider than 32 bits crosses a call; the exit code is the low 32 bits"},
            {"file": "cases/ok-int64-global.json", "run_exit": 0,
             "run_stdout": "9223372036854775807\r\n", "rule": "D-M1-94",
             "note": "a decimal global up to INT64_MAX is an int constant"},
            {"file": "cases/ok-div-zero-trap.json", "run_exit": 2, "run_stdout": "",
             "rule": "D-M1-95", "note": "div by a zero register stops with status 2"},
            {"file": "cases/ok-mod-zero-trap.json", "run_exit": 2, "run_stdout": "",
             "rule": "D-M1-95", "note": "mod by a zero register stops with status 2"},
            {"file": "cases/ok-div-overflow-trap.json", "run_exit": 2, "run_stdout": "",
             "rule": "D-M1-95", "note": "INT64_MIN / -1 stops with status 2"},
            {"file": "cases/ok-mod-overflow-trap.json", "run_exit": 2, "run_stdout": "",
             "rule": "D-M1-95", "note": "INT64_MIN % -1 stops with status 2"},
            {"file": "cases/ok-div-minus-one.json", "run_exit": 0,
             "run_stdout": "-9223372036854775807\r\n0\r\n", "rule": "D-M1-95",
             "note": "INT64_MAX / -1 and INT64_MAX % -1 do not overflow and do not stop"},
            {"file": "cases/ok-div-trap-line.json", "run_exit": 2, "run_stdout": "",
             "run_stderr": "orbit: division by zero at trap.orb:12", "rule": "D-M1-97",
             "note": "the trap prints the sourceName and the line of the div"},
            {"file": "cases/ok-mod-trap-line.json", "run_exit": 2, "run_stdout": "",
             "run_stderr": "orbit: division by zero at trap.orb:12", "rule": "D-M1-97",
             "note": "the trap prints the sourceName and the line of the mod"},
            {"file": "cases/ok-div-trap-no-source.json", "run_exit": 2, "run_stdout": "",
             "run_stderr": "orbit: division by zero", "rule": "D-M1-97",
             "note": "an empty sourceName and no line print the bare message"},
            {"file": "cases/ok-div-const-64.json", "run_exit": 0, "run_stdout": CONST_DIV_STDOUT,
             "rule": "D-M1-96",
             "note": "constant divisors, powers of two, magic numbers and their negatives over 64-bit dividends"},
            {"file": "../../tests/diff/fixtures/97-div-zero.json", "run_exit": 2,
             "run_stdout": "42\r\n", "rule": "D-M1-95",
             "note": "a division by a zero parameter prints what came before and stops"},
            {"file": "../../tests/diff/fixtures/98-div-overflow.json", "run_exit": 2,
             "run_stdout": "-4611686018427387904\r\n-2\r\n-9223372036854775807\r\n0\r\n",
             "rule": "D-M1-95", "note": "INT64_MIN % -1 stops after the non-overflowing divisions"},
            {"file": "../../tests/diff/fixtures/99-div-by-constant-64.json", "run_exit": 42,
             "run_stdout": "0\r\n-7835353680425529040\r\n-6476564002640978153\r\n6476564002640978155\r\n-25\r\n",
             "rule": "D-M1-96", "note": "44 constant divisors against a parameter divisor over 64-bit edge values"},
            {"file": "../../tests/diff/fixtures/100-int64-wrap.json", "run_exit": 42,
             "run_stdout": INT64_WRAP_STDOUT, "rule": "D-M1-94",
             "note": "wrap at 2^63, shifts with count & 63, bitwise on the whole word and 64-bit literals"},
            {"file": "../../tests/diff/fixtures/101-user-symbol-prefix.json", "run_exit": 42,
             "run_stdout": "[a]\r\n2\r\n8\r\n", "rule": "D-M1-99",
             "note": "user functions named printf, remainder, system_uptime and current_lease build, run and bind as values"},
            {"file": "cases/ok-long-string.json", "run_exit": 0, "rule": "D-M1-101",
             "run_stdout": LONG_STRING + "\r\n",
             "note": "a 300-byte string literal splits over several .byte lines and prints whole"},
            {"file": "cases/ok-user-name-max.json", "run_exit": 5, "rule": "D-M1-99",
             "note": "a 140-byte function name is accepted"},
            {"file": "cases/ok-link-runtime-dir.json", "run_exit": 0, "rule": "D-M1-98",
             "args": ["--runtime-dir", "{runtime}"],
             "note": "--runtime-dir at a directory holding the archive links"},
            {"file": "cases/ok-link-runtime-dir.json", "run_exit": 0, "rule": "D-M1-98",
             "env": {"R6_RUNTIME_DIR": "{empty}"}, "args": ["--runtime-dir", "{runtime}"],
             "note": "--runtime-dir wins over R6_RUNTIME_DIR"},
            {"file": "cases/ok-link-runtime-dir.json", "run_exit": 0, "rule": "D-M1-98",
             "env": {"R6_RUNTIME_DIR": "{runtime}"},
             "note": "R6_RUNTIME_DIR at a directory holding the archive links"},
            {"file": "cases/ok-infer-union-tag.json", "run_exit": 0, "rule": "D-M1-20",
             "note": "an unknown <union>_TAG_<variant> load is recovered as int"},
            {"file": "../../tests/diff/fixtures/30-inferred-model-fields.json",
             "run_exit": 7, "run_stdout": "", "rule": "D-M1-20",
             "note": "the emitter stream with six unknown slots converges and runs"},
            {"file": "../../tests/diff/fixtures/31-inferred-unary-neg.json",
             "run_exit": 2, "run_stdout": "", "rule": "D-M1-20",
             "note": "the emitter stream for neg/add is recovered and runs"},
            {"file": "../../tests/diff/fixtures/32-inline-literal-operands.json",
             "run_exit": 42, "run_stdout": "lit-ok\r\n\r\n", "rule": "D-M1-21",
             "note": "the emitter stream with inline literal operands matches the oracle"},
            {"file": "cases/ok-lit-operands.json", "run_exit": 5, "rule": "D-M1-21",
             "note": "literal immediate slots and the list result scratch coexist"},
            {"file": "cases/ok-load-var-param.json", "run_exit": 42, "rule": "D-M1-22",
             "note": "a parameter read by name is the value of its arg binding"},
            {"file": "../../tests/diff/fixtures/33-parameter-by-name.json",
             "run_exit": 42, "run_stdout": "", "rule": "D-M1-22",
             "note": "the emitter stream reading int/string/bool/float parameters by name matches the oracle"},
            {"file": "cases/ok-add-string-spread.json", "run_exit": 42, "rule": "D-M1-23",
             "note": "a non-main int spread and a non-main bool spread concat and run"},
            {"file": "../../tests/diff/fixtures/34-string-spreading-add.json",
             "run_exit": 42, "run_stdout": "[spread]\r\n", "rule": "D-M1-23",
             "note": "the emitter stream spreading int/float/bool in main and in a callee matches the oracle"},
            {"file": "../../tests/diff/fixtures/35-list-len-bound.json",
             "run_exit": 42, "run_stdout": "", "rule": "D-M1-25",
             "note": "a list-length-bounded indexed loop in a non-main function matches the oracle"},
            {"file": "../../tests/diff/fixtures/36-print-builtin.json",
             "run_exit": 0, "run_stdout": "hello\r\n42\r\n1.5\r\n", "rule": "D-M1-26",
             "note": "the builtin print lowers string, int and float in main"},
            {"file": "cases/ok-print-noop.json", "run_exit": 7, "run_stdout": "",
             "rule": "D-M1-26",
             "note": "an arity other than one is the pinned no-op and prints nothing"},
            {"file": "cases/ok-print-inline-literals.json", "run_exit": 0,
             "run_stdout": "hi\r\n3\r\n", "rule": "D-M1-26",
             "note": "inline String and Int arguments print through %s and %lld"},
            {"file": "cases/ok-print-nonmain-float.json", "run_exit": 0,
             "run_stdout": "2.5\r\n", "rule": "D-M1-26",
             "note": "a float printed outside main reaches the arena and the runtime formatter"},
            {"file": "cases/ok-print-shadowed-extern.json", "run_exit": 0,
             "run_stdout": "x\r\n", "rule": "D-M1-26",
             "note": "a declared extern named print is the builtin: the int dest is never stored"},
            {"file": "../../tests/diff/fixtures/37-arena-extern-call.json",
             "run_exit": 0, "run_stdout": "42\r\n-7\r\n", "rule": "D-M1-27",
             "note": "an arena-taking extern is called with the arena prepended and matches the oracle"},
            {"file": "cases/ok-arena-extern-float.json", "run_exit": 0,
             "run_stdout": "2.5\r\n", "rule": "D-M1-27",
             "note": "the arena shift is positional for the xmm file too (orbit_float_to_string)"},
            {"file": "../../tests/diff/fixtures/38-void-ret-value.json",
             "run_exit": 42, "run_stdout": "T\r\nT\r\n", "rule": "D-M1-28",
             "note": "a void function returns without reading the value its ret carries"},
            {"file": "cases/ok-void-ret-value.json", "run_exit": 0,
             "run_stdout": "plain\r\n", "rule": "D-M1-28",
             "note": "both ret forms with a carried value match the oracle"},
            {"file": "../../tests/diff/fixtures/39-string-intrinsics.json",
             "run_exit": 0, "run_stdout": "5\r\n90\r\nbc\r\n", "rule": "D-M1-29",
             "note": "len/at/slice resolve through the runtime header signatures"},
            {"file": "cases/ok-list-len-string.json", "run_exit": 3,
             "run_stdout": "", "rule": "D-M1-29",
             "note": "list_len on a string receiver is orbit_string_len"},
            {"file": "cases/ok-list-create-opaque.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-30",
             "note": "an opaque list adopts the kind of its first typed push"},
            {"file": "../../tests/diff/fixtures/40-list-create-opaque.json",
             "run_exit": 0, "run_stdout": "", "rule": "D-M1-30",
             "note": "empty literal created opaque, first push adopts"},
            {"file": "cases/ok-compare-bool-word.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-31",
             "note": "a bool is a number to the comparison arms"},
            {"file": "cases/ok-compare-string-word.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-31",
             "note": "a string against a number compares as words and is false"},
            {"file": "cases/ok-compare-int-bool.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-31",
             "note": "int first: the int stays in the compare destination"},
            {"file": "../../tests/diff/fixtures/41-bool-and-word-comparisons.json",
             "run_exit": 0, "run_stdout": "", "rule": "D-M1-31",
             "note": "bool relops, bool eq, and the int/string word compare"},
            {"file": "cases/ok-param-list-spelling.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-32",
             "note": "a list<int> parameter binds, reads, passes, and returns its element"},
            {"file": "cases/ok-list-capital-spelling.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-32",
             "note": "`List` is the list pointer in a register too"},
            {"file": "../../tests/diff/fixtures/42-list-parameter-spellings.json",
             "run_exit": 0, "run_stdout": "", "rule": "D-M1-32",
             "note": "list<int>/list<string> parameters and a list<int> return match the oracle"},
            {"file": "cases/ok-global-unknown-type.json", "run_exit": 41,
             "run_stdout": "", "rule": "D-M1-33",
             "note": "an unknown-typed decimal global is an int constant"},
            {"file": "cases/ok-global-int32-max.json", "run_exit": 2147483647,
             "run_stdout": "", "rule": "D-M1-33",
             "note": "the largest int32 text builds and is the whole exit code"},
            {"file": "cases/ok-global-int32-min.json", "run_exit": 2147483648,
             "run_stdout": "", "rule": "D-M1-33",
             "note": "the smallest int32 text builds; the exit code is its 32-bit pattern"},
            {"file": "../../tests/diff/fixtures/43-global-constant-type.json",
             "run_exit": 0, "run_stdout": "32\r\n3\r\n-2\r\n", "rule": "D-M1-33",
             "note": "three corpus-shaped globals print and compare as ints"},
            {"file": "../../tests/diff/fixtures/44-enum-tag-constant.json",
             "run_exit": 0, "run_stdout": "blue\r\nred\r\n2\r\nred\r\n", "rule": "D-M1-35",
             "note": "an enumeration constant, a model field, a parameter and a return type round-trip"},
            {"file": "cases/ok-enum-kind-unit.json", "run_exit": 0,
             "run_stdout": "", "rule": "D-M1-35",
             "note": "an enumeration whose variants are all unit is an admitted type kind"},
            {"file": "../../tests/diff/fixtures/46-process-argc.json",
             "run_exit": 42, "run_stdout": "1\r\n", "rule": "D-M1-37",
             "note": "the entry point stores argc and argv before the program runs"},
            {"file": "cases/ok-opaque-read-int-param.json", "run_exit": 9,
             "run_stdout": "", "rule": "D-M1-38",
             "note": "an opaque read passed as an int argument is the element's low 32 bits"},
            {"file": "../../tests/diff/fixtures/47-opaque-list-read.json",
             "run_exit": 42, "run_stdout": "5\r\n", "rule": "D-M1-38",
             "note": "the emitter's opaque reads feed a string and an int parameter"},
            {"file": "../../tests/diff/fixtures/48-model-list-field.json",
             "run_exit": 42, "run_stdout": "bc\r\n", "rule": "D-M1-39",
             "note": "list fields are built, read, pushed through and replaced"},
            {"file": "../../tests/diff/fixtures/49-model-parameter.json",
             "run_exit": 42, "run_stdout": "origin\r\n", "rule": "D-M1-40",
             "note": "a model crosses calls by pointer, in a register and on the stack"},
            {"file": "../../tests/diff/fixtures/50-literal-args-r8-r9.json",
             "run_exit": 42, "run_stdout": "65\r\n", "rule": "D-M1-41",
             "note": "int literals in r8/r9 leave the pointer in rcx intact"},
            {"file": "../../tests/diff/fixtures/51-c-bool-return.json",
             "run_exit": 42, "run_stdout": "1\r\n", "rule": "D-M1-42",
             "note": "a C bool return is read from al, not from the whole of rax"},
            {"file": "cases/ok-result-unwrap-unread.json", "run_exit": 1,
             "run_stdout": "", "rule": "D-M1-43",
             "note": "a returned result is tested and its unread unwrap is a void* word"},
            {"file": "../../tests/diff/fixtures/52-result-return.json",
             "run_exit": 42, "run_stdout": "odd\r\nhi r6\r\nsum off\r\n", "rule": "D-M1-43",
             "note": "int, float and string results cross calls and bind through try"},
            {"file": "../../tests/diff/fixtures/53-model-return.json",
             "run_exit": 42, "run_stdout": "wide\r\nmade\r\n", "rule": "D-M1-44",
             "note": "a model is returned as its pointer, also after a five-argument call"},
            {"file": "../../tests/diff/fixtures/54-result-local.json",
             "run_exit": 42, "run_stdout": "zero\r\nsmall\r\nbig\r\nnegative\r\n", "rule": "D-M1-45",
             "note": "result locals are declared, reassigned and returned as 24-byte cells"},
            {"file": "cases/ok-dead-unknown-slot.json", "run_exit": 7,
             "run_stdout": "", "rule": "D-M1-46",
             "note": "unknown slots no instruction writes or reads are words"},
            {"file": "../../tests/diff/fixtures/55-union-parameter.json",
             "run_exit": 42, "run_stdout": "shape orbit\r\n", "rule": "D-M1-47",
             "note": "a union crosses calls as its cell and match arms bind int and string payloads"},
            {"file": "../../tests/diff/fixtures/56-extern-result-list.json",
             "run_exit": 42, "run_stdout": "read failed\r\n0\r\n", "rule": "D-M1-48",
             "note": "runtime externs return a result through sret before the arena, and a list in rax"},
            {"file": "../../tests/diff/fixtures/57-bare-return.json",
             "run_exit": 42, "run_stdout": "one\r\n", "rule": "D-M1-49",
             "note": "a value function that falls off its end returns 0, 0.0 or false"},
            {"file": "../../tests/diff/fixtures/58-result-spelling.json",
             "run_exit": 42, "run_stdout": "neg\r\n", "rule": "D-M1-50",
             "note": "a Result-spelled return, local and register is the result type"},
            {"file": "../../tests/diff/fixtures/59-opaque-compare.json",
             "run_exit": 42, "run_stdout": "3\r\n", "rule": "D-M1-51",
             "note": "opaque reads compared with int literals and registers read as ints"},
            {"file": "../../tests/diff/fixtures/60-int-neg-wrap.json",
             "run_exit": 42, "run_stdout": "-9223372036854775808\r\n", "rule": "D-M1-94",
             "note": "-INT64_MIN wraps to itself and INT64_MAX plus one wraps to INT64_MIN"},
            {"file": "../../tests/diff/fixtures/61-union-pack-arm.json",
             "run_exit": 42, "run_stdout": "pack\r\n", "rule": "D-M1-53",
             "note": "multi-payload arms read int, bool and string parts from the pack"},
            {"file": "../../tests/diff/fixtures/62-union-named-payload.json",
             "run_exit": 42, "run_stdout": "named\r\n", "rule": "D-M1-54",
             "note": "model and union payloads travel as pointer words, alone and in a pack"},
            {"file": "../../tests/diff/fixtures/63-union-return.json",
             "run_exit": 42, "run_stdout": "shapes\r\n", "rule": "D-M1-55",
             "note": "functions return union cells built, matched and passed through"},
            {"file": "../../tests/diff/fixtures/64-model-word-fields.json",
             "run_exit": 42, "run_stdout": "ab\r\n", "rule": "D-M1-56",
             "note": "model fields holding models and unions are read, written and built"},
            {"file": "../../tests/diff/fixtures/65-ref-lists.json",
             "run_exit": 42, "run_stdout": "a\r\n", "rule": "D-M1-57",
             "note": "lists of models and unions push, read, set and pop pointer words"},
            {"file": "../../tests/diff/fixtures/66-opaque-lists.json",
             "run_exit": 42, "run_stdout": "second\r\n", "rule": "D-M1-58",
             "note": "untyped lists take int, string and list words through orbit_list_push"},
            {"file": "../../tests/diff/fixtures/67-null-words.json",
             "run_exit": 42, "run_stdout": "null\r\n", "rule": "D-M1-59",
             "note": "NULL ends a linked list, models compare as words, a model function returns NULL"},
            {"file": "../../tests/diff/fixtures/68-string-index.json",
             "run_exit": 42, "run_stdout": "found\r\n", "rule": "D-M1-60",
             "note": "indexOf and find call orbit_string_indexOf"},
            {"file": "../../tests/diff/fixtures/69-void-main.json",
             "run_exit": 0, "run_stdout": "void main\r\n", "rule": "D-M1-61",
             "note": "a void main exits 0"},
            {"file": "../../tests/diff/fixtures/70-string-length-field.json",
             "run_exit": 42, "run_stdout": "length\r\n", "rule": "D-M1-62",
             "note": "s.length on a string is its byte length"},
            {"file": "../../tests/diff/fixtures/71-dead-functions.json",
             "run_exit": 42, "run_stdout": "live\r\n", "rule": "D-M1-65",
             "note": "calls, function values and call chains keep a function; unreachable ones are dropped"},
            {"file": "../../tests/diff/fixtures/72-compare-branch.json",
             "run_exit": 42, "run_stdout": "599\r\n", "rule": "D-M1-66",
             "note": "a branch on the comparison before it reads the flags; stored, float, string and bool results keep the load"},
            {"file": "../../tests/diff/fixtures/73-register-slots.json",
             "run_exit": 42,
             "run_stdout": "8304\r\n610\r\n4356\r\n47\r\n25\r\n-1\r\n9\r\n240\r\n17\r\n" ,
             "rule": "D-M1-68",
             "note": "hot slots live in callee-saved registers; more slots than registers, recursion, nested loops, loop-carried values, early return and address-taken slots"},
            {"file": "../../tests/diff/fixtures/77-int-arg-float-param.json",
             "run_exit": 42,
             "run_stdout": "1.5\r\n3.5\r\n8.0\r\n-2.5\r\n22.5\r\n27.0\r\n",
             "rule": "D-M1-73",
             "note": "an int literal or register widens to a float parameter, in registers and on the stack"},
            {"file": "../../tests/diff/fixtures/78-union-wide-pack.json",
             "run_exit": 42,
             "run_stdout": "9\r\n5\r\n20\r\n0\r\nwide\r\n41\r\nnarrow\r\n-23\r\n103\r\n997\r\n",
             "rule": "D-M1-74",
             "note": "variants of three and four payloads: a union, int, bool and string parts with padding"},
            {"file": "../../tests/diff/fixtures/79-result-parameter.json",
             "run_exit": 42,
             "run_stdout": "41\r\n-1\r\n42\r\n102\r\n9\r\n41\r\n51\r\n9\r\n82\r\n8\r\n41\r\n",
             "rule": "D-M1-75",
             "note": "a result passes as an argument, in a register and on the stack, is read twice and relayed"},
            {"file": "../../tests/diff/fixtures/80-result-branch-value.json",
             "run_exit": 42,
             "run_stdout": "41\r\n13\r\n41\r\n13\r\n5\r\n",
             "rule": "D-M1-76",
             "note": "an if used as a value copies the result of the branch that ran, also nested"},
            {"file": "../../tests/diff/fixtures/81-float-list-int-push.json",
             "run_exit": 42,
             "run_stdout": "4\r\n1.0\r\n7.0\r\n2.5\r\n14.0\r\n",
             "rule": "D-M1-77",
             "note": "an int literal or register pushed into a list<float> converts to a float"},
            {"file": "../../tests/diff/fixtures/82-json-object.json",
             "run_exit": 42,
             "run_stdout": "api\r\n42\r\n1.5\r\n1\r\n7\r\n6\r\nb\r\n9\r\n0\r\n",
             "rule": "D-M1-78",
             "note": "a parsed JSON object bound by try, passed, returned and read through every getter"},
            {"file": "cases/ok-runtime-module-object.json", "rule": "D-M1-105",
             "args": ["--object"],
             "note": "a runtime module with two exports and a file-local helper builds an object (build only: the object has no entry)"},
            {"file": "cases/ok-string-null-argument.json", "run_exit": 42, "rule": "D-M1-111",
             "note": "NULL passed as a string argument equals NULL (R6 only: the pinned C backend runs strcmp on it and crashes)"},
            {"file": "cases/ok-runtime-module-null-compare.json", "rule": "D-M1-111",
             "args": ["--object"],
             "note": "a string and an RtArena register compared with the NULL register in eq and ne, in both orders"},
            {"file": "cases/ok-string-null-compare.json", "run_exit": 42,
             "run_stdout": "here\r\nnot null\r\n", "rule": "D-M1-111",
             "note": "eq and ne of a string with NULL compare the pointer word: a literal and the empty string are not NULL"},
            {"file": "../runtime-module/emitted/strings.json", "rule": "D-M1-111",
             "args": ["--object"],
             "note": "the IR the language emits for runtime/orb/strings.orb, which compares strings and arenas with NULL"},
            {"file": "cases/ok-runtime-module-arena-var.json", "rule": "D-M1-109",
             "args": ["--object"],
             "note": "an RtArena parameter is declared, loaded, copied and stored through locals"},
            {"file": "../runtime-module/emitted/arena.json", "rule": "D-M1-109",
             "args": ["--object"],
             "note": "the IR the language emits for an arena-first export loads its RtArena parameter with load_var"},
            {"file": "../runtime-module/emitted/upper.json", "rule": "D-M1-109",
             "args": ["--object"],
             "note": "the IR the language emits for an upper-casing export builds as a runtime module"},
            {"file": "cases/ok-runtime-module-slice.json", "rule": "D-M1-110",
             "args": ["--object"],
             "note": "str_offset and bytes_copy build in a runtime module (the end-to-end run is tests/runtime-module)"},
            {"file": "cases/ok-runtime-module-arena.json", "rule": "D-M1-108",
             "args": ["--object"],
             "note": "an RtArena parameter is the arena operand of bytes_alloc (the end-to-end run is tests/runtime-module)"},
            {"file": "cases/ok-runtime-module-bytes.json", "rule": "D-M1-106",
             "args": ["--object"],
             "note": "str_len, bytes_alloc, byte_load and byte_store build in a runtime module (the end-to-end run is tests/runtime-module)"},
            {"file": "cases/ok-runtime-module-rtptr.json", "rule": "D-M1-113",
             "args": ["--object"],
             "note": "an RtPtr parameter is reinterpreted to and from a string, offset, kept in a local, compared with NULL and passed to an extern next to an RtArena"},
            {"file": "cases/ok-runtime-module-mem.json", "rule": "D-M1-114",
             "args": ["--object"],
             "note": "mem_load and mem_store move a word, a sign-extended 32-bit value and a pointer through an RtPtr register (the end-to-end run is tests/runtime-module)"},
            {"file": "cases/ok-runtime-module-float-bits.json", "rule": "D-M1-115",
             "args": ["--object"],
             "note": "float_bits and bits_float build in a runtime module (the round trip is tests/runtime-module)"},
            {"file": "cases/ok-runtime-module-result.json", "rule": "D-M1-116",
             "args": ["--object"],
             "note": "an export returns a result built by result_ok of an RtPtr and an int, and by result_err in three forms (the end-to-end run is tests/runtime-module)"},
        ],
    }


def render_all():
    reject = build_reject()
    accept_files = build_accept_files()
    manifest = build_manifest(reject, accept_files)
    expected = {}
    for case in reject:
        expected[CASES / (case["stem"] + ".json")] = case["data"]
    for stem, data in accept_files:
        expected[CASES / (stem + ".json")] = data
    expected[HERE / "manifest.json"] = (
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    return expected


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true",
                    help="compare the tree against a fresh render")
    args = ap.parse_args()
    expected = render_all()
    if args.check:
        bad = []
        for path, data in expected.items():
            if not path.exists() or path.read_bytes() != data:
                bad.append(path.relative_to(REPO).as_posix())
        for path in sorted(CASES.glob("*.json")):
            if path not in expected:
                bad.append(path.relative_to(REPO).as_posix() + " (unexpected)")
        if bad:
            print("FAIL drift: " + ", ".join(bad))
            return 1
        print(f"reject suite render matches the tree "
              f"({len(expected) - 1} case files + manifest)")
        return 0
    CASES.mkdir(parents=True, exist_ok=True)
    for path, data in expected.items():
        path.write_bytes(data)
    print(f"wrote {len(expected) - 1} case files + manifest.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
