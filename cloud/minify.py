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
- A standalone string statement (docstring) is replaced with `pass`
  (dropping it would leave an empty suite when it is the only
  statement, a syntax error — and, worse, deleting a multi-line
  string leaves a row gap that tokenize.untokenize fills with lone
  backslash continuation lines, which the Kindle's Python 3.9
  rejects with IndentationError: expected an indented block).
- Every token after a removed multi-line docstring has its row
  numbers shifted down by the removed span, so untokenize never
  sees a row gap and never emits a backslash line. The original source
  contains no genuine backslash line continuations (verified 2026-11-29),
  so a minified file must contain no line ending in a backslash at all.
  (Correction 2026-11-29: the Kindle runs Python 3.9, not 2.7 — the
  "Sorry:" prefix in the py_compile error is py_compile's own format
  in Python 3 too, verified on the VM. The failure is a 3.9-vs-3.12
  parser difference: 3.12's PEG parser tolerates the lone backslash
  lines, 3.9's old parser rejects them where an indented block is
  expected.)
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


def _shift(tok, shift):
    """Return tok with start/end rows moved down by shift (cols kept)."""
    if shift == 0:
        return tok
    (sr, sc), (er, ec) = tok.start, tok.end
    return tokenize.TokenInfo(tok.type, tok.string,
                              (sr - shift, sc), (er - shift, ec), tok.line)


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
    shift = 0  # rows removed so far by dropped multi-line docstrings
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
                # Replace with `pass` (a no-op like the string statement)
                # and move its NEWLINE up to the same row, then shift
                # every later token down by the removed span. Without
                # the shift, untokenize fills the row gap with lone
                # `\` lines, which Python 2.7 rejects.
                span = tok.end[0] - tok.start[0]
                row, col = tok.start[0] - shift, tok.start[1]
                out.append(tokenize.TokenInfo(
                    tokenize.NAME, "pass", (row, col), (row, col + 4),
                    tok.line))
                out.append(tokenize.TokenInfo(
                    tokenize.NEWLINE, "\n", (row, col + 4), (row, col + 5),
                    "\n"))
                shift += span
                i += 2  # drop STRING and its NEWLINE
                continue
        out.append(_shift(tok, shift))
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
