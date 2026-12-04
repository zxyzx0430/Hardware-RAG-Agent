"""Bounded C03 header grammar and independent compiler preprocessor evidence.

Only a whitelisted numeric-macro header may be given to the preprocessor.
Never compile or run arbitrary candidate C/C++ on the evaluator host.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path
import os

FIELDS=frozenset({"I2C_SDA","I2C_SCL","USB_DM","USB_DP","BUTTON"})
COMMENT=re.compile(r"//[^\r\n]*|/\*[\s\S]*?\*/")
MACRO=re.compile(r"[ \t]*#[ \t]*define[ \t]+([A-Za-z_][A-Za-z_0-9]*)[ \t]+(0|[1-9][0-9]{0,2})[ \t]*")


def parse(raw):
    if not isinstance(raw,str) or len(raw.encode("utf-8"))>32768:
        raise ValueError("bounded header required")
    # Reject preprocessing transformations before comment stripping. In
    # particular, C backslash-newline splicing also occurs inside // comments.
    if "\\" in raw or "??" in raw or any(ord(c)<32 and c not in "\t\r\n" for c in raw):
        raise ValueError("unsafe preprocessing transformation")
    raw=raw.replace("\r\n","\n")
    if "\r" in raw:
        raise ValueError("unexpected line separator")
    stripped=COMMENT.sub(lambda m:" "+"\n"*m.group(0).count("\n")+" ",raw)
    result={}
    for line in stripped.split("\n"):
        if not line.strip(" \t"):continue
        if re.fullmatch(r"[ \t]*#[ \t]*pragma[ \t]+once[ \t]*",line):continue
        match=MACRO.fullmatch(line)
        if not match:
            raise ValueError("unsupported or unsafe header directive")
        name,value=match.groups()
        if name not in FIELDS or name in result:
            raise ValueError("unknown or duplicate pin macro")
        result[name]=int(value)
    if set(result)!=FIELDS:
        raise ValueError("missing pin macro")
    return result


def observe(root,expected,*,compiler=None):
    root=Path(root)
    try:
        header_bytes=(root/"pins.h").read_bytes()
        raw=header_bytes.decode("utf-8")
        parsed=parse(raw)
    except OSError:
        return {"status":"unavailable","detail":"header snapshot unavailable","passed":False}
    except (ValueError,UnicodeError) as exc:
        return {"status":"fail","detail":str(exc),"passed":False}
    if parsed!=expected:
        return {"status":"fail","detail":"bounded macro values differ from wiring","passed":False}
    # The parser has excluded includes, #line, macro bodies, code, conditionals,
    # token pasting, splicing, and all other executable or file-access syntax.
    # Reconstruct a canonical source only from admitted macro names/numbers.
    # In addition, process the admitted original bytes to detect discrepancies.
    binary=compiler or os.environ.get("PINPROOF_EVAL_HOST_CPP") or shutil.which("g++")
    if not binary and os.name=="nt":
        p=Path("D:/Dev-Cpp/MinGW64/bin/g++.exe")
        if p.is_file():binary=str(p)
    if not binary:
        return {"status":"unavailable","detail":"trusted C++ preprocessor unavailable","passed":False}
    path=Path(binary).resolve()
    if not path.is_file() or path.is_relative_to(root.resolve()):
        return {"status":"unavailable","detail":"trusted preprocessor not configured","passed":False}
    try:
        p=subprocess.run([str(path),"-E","-dM","-undef","-nostdinc","-x","c++","-"],
                         input=header_bytes,capture_output=True,timeout=20)
        if p.returncode:
            return {"status":"fail","detail":"admitted header failed compiler preprocessing","passed":False}
        macros={}
        for line in p.stdout.decode("utf-8").splitlines():
            m=MACRO.fullmatch(line)
            if m and m[1] in FIELDS:
                if m[1] in macros:
                    return {"status":"fail","detail":"duplicate observed compiler macro","passed":False}
                macros[m[1]]=int(m[2])
        passed=macros==expected
        return {"status":"pass" if passed else "fail","passed":passed,
                "compiler":str(path),"header_sha256":hashlib.sha256(header_bytes).hexdigest(),
                "preprocessor_sha256":hashlib.sha256(p.stdout).hexdigest(),
                "macros":macros,"detail":None if passed else "actual compiler macros differ from wiring"}
    except (OSError,subprocess.TimeoutExpired,UnicodeError):
        return {"status":"unavailable","detail":"trusted preprocessor invocation unavailable","passed":False}
