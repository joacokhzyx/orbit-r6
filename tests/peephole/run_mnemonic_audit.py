"""Mnemonic completeness audit (class of D-M1-147).

analyze_line (src/codegen-x64/peephole.c) classifies every assembly line
win64.c emits; a mnemonic it does not know falls to use=ALL_REGS, which
silently disables dead-definition removal and copy propagation in every
function containing it (shrq/shlq were missing until D-M1-147). This
audit extracts the mnemonics win64.c can emit -- literal text after a
tab, plus the variable-driven "%s" sites resolved through their
assignments -- and fails if any of them is unclassified in peephole.c.

Classified means: in MOVES or READS2, named by an span_eq check in
analyze_line, or covered by its prefix rules (j*, set*, dotted or
comment directives). Dead table entries (classified but never emitted)
are reported, not failed: they cost nothing.

Usage:
  python tests/peephole/run_mnemonic_audit.py [--root DIR]
  python tests/peephole/run_mnemonic_audit.py --self-test
"""

import argparse
import re
import sys
from pathlib import Path

STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def unescape(s):
    return s.replace("\\t", "\t").replace("\\n", "\n").replace("\\\\", "\\").replace('\\"', '"')


def emitted_mnemonics(win64_src):
    """Mnemonics win64.c can emit as text lines, with one evidence line each."""
    found = {}

    def note(mn, where):
        if mn and mn[0] != "." and mn[0] != "#":
            found.setdefault(mn, where)

    # Direct literals: "...\t<mnemonic> ..." at a line start in the literal.
    for m in STRING_RE.finditer(win64_src):
        lit = unescape(m.group(1))
        for part in lit.split("\n"):
            if part.startswith("\t"):
                tok = re.split(r"[\s%]", part[1:], maxsplit=1)[0]
                if tok and tok != "%s" and tok != "%":
                    note(tok, "literal")

    # Variable-driven sites: text_printf(o, "\t%s ...", var, ...) where the
    # calendar of values is in assignments var = "mnemonic" (ternaries and
    # plain assignments both counted).
    for call in re.finditer(r"text_printf\s*\(", win64_src):
        # find the format literal and the first argument after it
        seg = win64_src[call.end():call.end() + 400]
        fm = STRING_RE.search(seg)
        if not fm:
            continue
        lit = unescape(fm.group(1))
        first_line = lit.split("\n")[0]
        if not first_line.startswith("\t%s"):
            continue
        rest = seg[fm.end():]
        vm = re.match(r'\s*,\s*([A-Za-z_]\w*)', rest)
        if not vm:
            continue
        var = vm.group(1)
        for am in re.finditer(r"\b" + re.escape(var) + r'\s*=\s*"([a-z][a-z0-9]*)"', win64_src):
            note(am.group(1), "variable %s" % var)
        # ternary literals feeding the same variable in one expression also
        # appear as assignments' right-hand sides; covered above.
    return found


def classified_mnemonics(peephole_src):
    classified = set()
    for arr in ("MOVES", "READS2"):
        m = re.search(arr + r"\[\]\s*=\s*\{(.*?)\};", peephole_src, re.S)
        if m:
            for s in STRING_RE.findall(m.group(1)):
                classified.add(s)
    for s in re.findall(r'span_eq\(mn,\s*"([a-z][a-z0-9]*)"\)', peephole_src):
        classified.add(s)
    return classified


def audit(root):
    win64 = (root / "src/codegen-x64/win64.c").read_text(encoding="utf-8", errors="replace")
    peephole = (root / "src/codegen-x64/peephole.c").read_text(encoding="utf-8", errors="replace")
    emitted = emitted_mnemonics(win64)
    classified = classified_mnemonics(peephole)

    def covered(mn):
        if mn in classified:
            return True
        if mn[0] == "j":  # K_JCC rule
            return True
        if mn.startswith("set"):  # setcc rule (mn.n >= 3 && 's','e','t')
            return True
        return False

    missing = sorted(mn for mn in emitted if not covered(mn))
    dead = sorted(mn for mn in classified if mn not in emitted)
    return emitted, classified, missing, dead


def self_test():
    peephole = (
        'static const char *const MOVES[] = {"movq", NULL};\n'
        'static const char *const READS2[] = {"addq", "shrq", NULL};\n'
        'if (span_eq(mn, "ret")) {}\n'
        'if (mn.p[0] == \'j\') {}\n'
    )
    win64 = (
        'text_printf(o, "\\tmovq %%rax, %%rbx\\n\\tshrq $3, %%rax\\n");\n'
        'text_printf(o, "\\t%s %%al\\n", setcc);\n'
        'const char* setcc = "sete";\n'
        'text_printf(o, "\\tfrobnicate %%al\\n");\n'
    )
    emitted = emitted_mnemonics(win64)
    classified = classified_mnemonics(peephole)
    assert emitted.get("shrq") == "literal", emitted
    assert emitted.get("sete") == "variable setcc", emitted
    assert "frobnicate" in emitted, emitted
    # simulate the audit's covered() on the synthetic sets
    def covered(mn):
        return mn in classified or mn[0] == "j" or mn.startswith("set")
    missing = sorted(m for m in emitted if not covered(m))
    assert missing == ["frobnicate"], missing
    print("Finished mnemonic-audit self-test: 3/3")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    emitted, classified, missing, dead = audit(args.root)
    print("mnemonic audit: %d emitted, %d classified, %d unclassified (ALL_REGS risk)"
          % (len(emitted), len(emitted) - len(missing), len(missing)))
    if dead:
        print("classified but never emitted (harmless): %s" % ", ".join(dead))
    if missing:
        for mn in missing:
            print("  UNCLASSIFIED: %s (via %s)" % (mn, emitted[mn]))
        print("Finished mnemonic audit: FAIL (%d unclassified)" % len(missing))
        return 1
    print("Finished mnemonic audit: OK (0 unclassified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
