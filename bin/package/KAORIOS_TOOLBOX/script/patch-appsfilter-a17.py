#!/usr/bin/env python3
"""Fail-closed AppsFilterBase smali patcher for Kaorios UID package visibility."""
from __future__ import annotations

import argparse
import importlib.util
import re
from pathlib import Path

HOOK_TARGET = "Landroid/security/kaorios/KaoriosHook;->shouldHidePackageForUid(ILjava/lang/String;Z)Z"
PKG_STATE_INTERNAL_DESC = "Lcom/android/server/pm/pkg/PackageStateInternal;"
LABEL = ":cond_kaorios_af_stock"

CLASS_RE = re.compile(r"(?m)^[ \t]*\.class\b[^\r\n]*Lcom/android/server/pm/AppsFilterBase;[ \t\r]*$")
METHOD_RE = re.compile(
    r"(?m)^\.method[^\r\n]*[ \t]shouldFilterApplication"
    r"\(Lcom/android/server/pm/(?:pkg|snapshot)/PackageDataSnapshot;ILjava/lang/Object;"
    r"Lcom/android/server/pm/pkg/PackageStateInternal;I\)Z[ \t\r]*(?:\r?\n|$)"
)
METHOD_END_RE = re.compile(r"(?m)^[ \t]*\.end method[ \t\r]*(?:\r?\n|$)")
DIRECTIVE_RE = re.compile(r"(?m)^[ \t]*\.(locals|registers)[ \t]+(\d+)[ \t\r]*$")


def _load_ops():
    path = Path(__file__).with_name("kaorios_patcher.py")
    spec = importlib.util.spec_from_file_location("kaorios_patcher_ops", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _method_span(text: str) -> tuple[int, int]:
    matches = list(METHOD_RE.finditer(text))
    if len(matches) != 1:
        raise ValueError(f"AppsFilterBase.shouldFilterApplication expected once; found {len(matches)}")
    end = METHOD_END_RE.search(text, matches[0].end())
    if end is None:
        raise ValueError("unterminated AppsFilterBase.shouldFilterApplication")
    return matches[0].start(), end.end()


def verify(text: str) -> None:
    if not CLASS_RE.search(text):
        raise ValueError("expected AppsFilterBase class")
    ops = _load_ops()
    start, end = _method_span(text)
    body = text[start:end]
    code_body = "\n".join(ops._strip_data(line) for line in body.splitlines())
    code_text = "\n".join(ops._strip_data(line) for line in text.splitlines())
    if code_body.count(HOOK_TARGET) != 1 or code_text.count(HOOK_TARGET) != 1:
        raise ValueError(f"AppsFilterBase: expected exactly 1 {HOOK_TARGET} hook")

    directive = DIRECTIVE_RE.search(code_body)
    if directive is None:
        raise ValueError("AppsFilterBase: missing .locals/.registers directive")
    declared = int(directive.group(2))
    locals_count = declared - (6 if directive.group(1) == "registers" else 0)
    scratch = locals_count - 3
    base = scratch - 6
    if base < 0 or scratch + 2 > 255:
        raise ValueError("AppsFilterBase: invalid hook register frame")

    seq_re = re.compile(
        rf"if-eqz\s+v{base + 4},\s*(:[A-Za-z0-9_$]+)"
        rf"\s+invoke-interface/range\s*\{{v{base + 4}\s*\.\.\s*v{base + 4}\}},\s*"
        + re.escape(f"{PKG_STATE_INTERNAL_DESC}->getPackageName()Ljava/lang/String;")
        + rf"\s+move-result-object\s+v{scratch + 1}"
        + rf"\s+if-eqz\s+v{scratch + 1},\s*\1"
        + rf"\s+move/16\s+v{scratch},\s*v{base + 2}"
        + rf"\s+invoke-interface/range\s*\{{v{base + 4}\s*\.\.\s*v{base + 4}\}},\s*"
        + re.escape(f"{PKG_STATE_INTERNAL_DESC}->isSystem()Z")
        + rf"\s+move-result\s+v{scratch + 2}"
        + rf"\s+invoke-static/range\s*\{{v{scratch}\s*\.\.\s*v{scratch + 2}\}},\s*"
        + re.escape(HOOK_TARGET)
        + rf"\s+move-result\s+v{scratch}"
        + rf"\s+if-eqz\s+v{scratch},\s*\1"
        + rf"\s+const/16\s+v{scratch},\s*0x1"
        + rf"\s+return\s+v{scratch}"
        + r"\s+\1\b"
    )
    match = seq_re.search(code_body)
    if match is None:
        raise ValueError("AppsFilterBase: hook sequence does not match exact fail-closed return structure")
    label = match.group(1)
    if len(re.findall(rf"(?m)^[ \t]*{re.escape(label)}[ \t\r]*$", code_body)) != 1:
        raise ValueError(f"AppsFilterBase: duplicate branch label {label}")


def patch(text: str) -> tuple[str, bool]:
    if not CLASS_RE.search(text):
        raise ValueError("expected AppsFilterBase class")
    start, end = _method_span(text)
    body = text[start:end]
    if HOOK_TARGET in body:
        verify(text)
        return text, False
    if LABEL in body:
        raise ValueError("reserved AppsFilterBase label already exists")

    ops = _load_ops()
    nl = "\r\n" if "\r\n" in text else "\n"
    norm_body, base, scratch, inject_at, _saved = ops._normalize_for_scratch(
        body, ["obj", "obj", "int", "obj", "obj", "int"], 3
    )
    prologue = (
        f"    if-eqz v{base + 4}, {LABEL}{nl}"
        f"    invoke-interface/range {{v{base + 4} .. v{base + 4}}}, {PKG_STATE_INTERNAL_DESC}->getPackageName()Ljava/lang/String;{nl}"
        f"    move-result-object v{scratch + 1}{nl}"
        f"    if-eqz v{scratch + 1}, {LABEL}{nl}"
        f"    move/16 v{scratch}, v{base + 2}{nl}"
        f"    invoke-interface/range {{v{base + 4} .. v{base + 4}}}, {PKG_STATE_INTERNAL_DESC}->isSystem()Z{nl}"
        f"    move-result v{scratch + 2}{nl}"
        f"    invoke-static/range {{v{scratch} .. v{scratch + 2}}}, {HOOK_TARGET}{nl}"
        f"    move-result v{scratch}{nl}"
        f"    if-eqz v{scratch}, {LABEL}{nl}"
        f"    const/16 v{scratch}, 0x1{nl}"
        f"    return v{scratch}{nl}"
        f"    {LABEL}{nl}"
    )
    patched = text[:start] + norm_body[:inject_at] + prologue + norm_body[inject_at:] + text[end:]
    verify(patched)
    return patched, True


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch AppsFilterBase in decompiled services smali.")
    parser.add_argument("smali", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    original = args.smali.read_bytes().decode("utf-8")
    if args.check_only:
        verify(original)
        print("OK: AppsFilterBase smali verified")
        return
    patched, changed = patch(original)
    if changed:
        args.smali.write_bytes(patched.encode("utf-8"))
    print("patched" if changed else "already patched")


if __name__ == "__main__":
    main()
