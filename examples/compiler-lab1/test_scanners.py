"""Build and execute both sample scanners; save inspectable execution evidence."""
from pathlib import Path
import json
import platform
import subprocess

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
BUILD.mkdir(exist_ok=True)
commands = [
    ["flex", "-o", str(BUILD / "lex.yy.c"), str(ROOT / "lex.l")],
    ["clang", "-Wall", "-Wextra", str(BUILD / "lex.yy.c"), "-o", str(BUILD / "flex-lexer")],
    ["clang", "-std=c11", "-Wall", "-Wextra", "-Werror", str(ROOT / "manual.c"), "-o", str(BUILD / "manual-lexer")],
]
for command in commands:
    subprocess.run(command, check=True, capture_output=True, text=True)
cases = [
    ("keyword_boundary", "if ifx _a a1 12 @\n", "(KW,if)\n(ID,ifx)\n(ID,_a)\n(ID,a1)\n(INT,12)\n(ERROR,@)\n"),
    ("longest_operator", "a<=12; b++;\n", "(ID,a)\n(OP,<=)\n(INT,12)\n(SEP,;)\n(ID,b)\n(OP,++)\n(SEP,;)\n"),
    ("error_recovery_eof", "@if", "(ERROR,@)\n(KW,if)\n"),
    ("empty", " \n\t", ""),
    ("simple_program", "int a=12; if(a>=3){a-=1;}", "(KW,int)\n(ID,a)\n(OP,=)\n(INT,12)\n(SEP,;)\n(KW,if)\n(SEP,()\n(ID,a)\n(OP,>=)\n(INT,3)\n(SEP,))\n(SEP,{)\n(ID,a)\n(OP,-=)\n(INT,1)\n(SEP,;)\n(SEP,})\n"),
]
results = []
for name, source, expected in cases:
    outputs = {}
    for scanner in ("flex-lexer", "manual-lexer"):
        result = subprocess.run([str(BUILD / scanner)], input=source, capture_output=True, text=True, check=True)
        assert result.stdout == expected, (name, scanner, result.stdout, expected)
        outputs[scanner] = result.stdout
    results.append(dict(name=name, input=source, expected=expected, outputs=outputs, passed=True))
# The documented manual buffer bound is also verified independently.
long_token = subprocess.run([str(BUILD / "manual-lexer")], input="x" * 300 + " if", capture_output=True, text=True, check=True)
assert long_token.stdout == "(ERROR,token-too-long)\n(KW,if)\n"
evidence = dict(platform=platform.platform(), commands=commands, cases=results,
                manual_long_token=long_token.stdout, passed=True,
                scope="Lab1 scanner sample only; not a complete compiler")
(ROOT / "run-results.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"PASS: {len(cases)} cases x 2 scanners + manual overflow recovery")
