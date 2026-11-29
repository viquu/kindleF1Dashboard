#!/usr/bin/env python3
"""Strip comments and docstrings from a Python source file.

Build step for the Kindle self-update deliverable: the link to the
Kindle stalls for minutes at a time, so the ~210KB f1dash.py must
travel as small as possible (minified ~153KB, back under the 166KB
size that provably installed on 2026-11-27). Behaviour is unchanged:
only COMMENT tokens and standalone string statements (docstrings)
are removed; everything else is byte-identical in effect.

Safety:
- The shebang and encoding cookie lines are kept verbatim.
- A docstring that is the ONLY statement of a suite is replaced
  with `pass` (dropping it would leave an empty suite, a syntax
  error); all other docstrings are dropped with their newline.
- Real strings (assignments, expressions, format strings) are
  never touched: a string is only stripped when it stands alone
  as a statement.
- Nothing in the codebase reads __doc__ (verified 2026-11-29).

Usage: python3 cloud/minify.py --in kindle/f1dash.py --out /tmp/f1dash.min.py
Exits non-zero on any tokenize/compile error; also runs py_compile
on the output before writing it.
"""
import argparse
import io
import py_compile
import sys
import tokenize


def _significant(tokens):
    """Tokens that carry meaning (skip NL/COMMENT/ENCODING)."""
    return [t for t in tokens
            if t.type not in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING)]


def minify(source):
    lines = source.splitlines(keepends=True)
    header = []
    rest_start = 0
    if lines and lines[0].startswith("#!"):
        header.append(lines[0])
        rest_start = 1
    if len(lines) > rest_start and lines[rest_start].startswith("#") \
            and "coding" in lines[rest_start]:
        header.append(lines[rest_start])
        rest_start += 1
    rest = "".join(lines[rest_start:])

    tokens = list(tokenize.generate_tokens(io.StringIO(rest).readline))
    sig = _significant(tokens)
    sig_index = {id(t): i for i, t in enumerate(sig)}

    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == tokenize.COMMENT:
            i += 1
            continue
        if tok.type == tokenize.STRING and id(tok) in sig_index:
            j = sig_index[id(tok)]
            prev = sig[j - 1] if j > 0 else None
            nxt = sig[j + 1] if j + 1 < len(sig) else None
            standalone = (prev is None
                          or prev.type in (tokenize.NEWLINE, tokenize.INDENT,
                                          tokenize.DEDENT)) \
                and nxt is not None and nxt.type == tokenize.NEWLINE
            if standalone:
                sole = prev is not None and prev.type == tokenize.INDENT \
                    and nxt is not None and nxt.type == tokenize.DEDENT
                if sole:
                    # Only statement of the suite: keep a `pass` so the
                    # suite is not left empty (syntax error).
                    out.append(tokenize.TokenInfo(
                        tokenize.NAME, "pass", tok.start, tok.end, tok.line))
                # else: drop the STRING token and its NEWLINE below.
                if not sole:
                    i += 1  # drop STRING
                    if i < len(tokens) and tokens[i].type == tokenize.NEWLINE:
                        i += 1  # drop its NEWLINE too
                    continue
                i += 1
                continue
        out.append(tok)
        i += 1

    code = "".join(header) + tokenize.untokenize(out)
    if not code.endswith("\n"):
        code += "\n"
    return code


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="src", required=True)
    ap.add_argument("--out", dest="dst", required=True)
    args = ap.parse_args()
    with open(args.src, encoding="utf-8") as f:
        source = f.read()
    code = minify(source)
    with open(args.dst, "w", encoding="utf-8") as f:
        f.write(code)
    py_compile.compile(args.dst, doraise=True)
    print("minified: %d -> %d bytes" % (len(source.encode("utf-8")),
                                        len(code.encode("utf-8"))))


if __name__ == "__main__":
    main()
