#!/usr/bin/env python3
"""Fail-closed Android 17 ComputerEngine package-visibility smali patcher for Kaorios HMA."""
import argparse
import importlib.util
import re
from pathlib import Path

HOOK_TARGET = (
    "Landroid/security/kaorios/KaoriosHook;->"
    "shouldHideAppListForCaller(ILjava/lang/String;I)Z"
)
GET_PACKAGE_NAME_CALL = (
    "invoke-interface {p1}, Lcom/android/server/pm/pkg/PackageStateInternal;->getPackageName()Ljava/lang/String;"
)

# Priority 1: Full 7-parameter overload in Android 17 AOSP
METHOD_7_PARAM_RE = re.compile(
    r"(?m)^\.method[^\r\n]*[ \t]"
    r"shouldFilterApplication"
    r"\(Lcom/android/server/pm/pkg/PackageStateInternal;ILandroid/content/ComponentName;IIZZ\)Z"
    r"[ \t]*(?:\r?\n|$)"
)

# Priority 2: 3-parameter overload
METHOD_3_PARAM_RE = re.compile(
    r"(?m)^\.method[^\r\n]*[ \t]"
    r"shouldFilterApplication"
    r"\(Lcom/android/server/pm/pkg/PackageStateInternal;II\)Z"
    r"[ \t]*(?:\r?\n|$)"
)

METHOD_END_RE = re.compile(r"(?m)^[ \t]*\.end method[ \t]*(?:\r?\n|$)")
REGISTERS_RE = re.compile(r"(?m)^(?P<indent>[ \t]*)\.registers[ \t]+(?P<num>\d+)[ \t]*(?:\r?\n|$)")
LOCALS_RE = re.compile(r"(?m)^(?P<indent>[ \t]*)\.locals[ \t]+(?P<num>\d+)[ \t]*(?:\r?\n|$)")


def _method_span(text: str) -> tuple[int, int, int]:
    """Returns (start, end, param_count) for the target shouldFilterApplication method."""
    matches_7 = list(METHOD_7_PARAM_RE.finditer(text))
    matches_3 = list(METHOD_3_PARAM_RE.finditer(text))
    if len(matches_7) > 1 or len(matches_3) > 1:
        raise ValueError('ambiguous duplicate shouldFilterApplication method')
    if len(matches_7) == 1:
        end = METHOD_END_RE.search(text, matches_7[0].end())
        if end is None:
            raise ValueError("unterminated ComputerEngine.shouldFilterApplication (7-param)")
        return matches_7[0].start(), end.end(), 7

    matches_3 = list(METHOD_3_PARAM_RE.finditer(text))
    if len(matches_3) == 1:
        end = METHOD_END_RE.search(text, matches_3[0].end())
        if end is None:
            raise ValueError("unterminated ComputerEngine.shouldFilterApplication (3-param)")
        return matches_3[0].start(), end.end(), 3

    if len(matches_7) > 1 or len(matches_3) > 1:
        raise ValueError(
            f"ambiguous shouldFilterApplication: found {len(matches_7)} (7-param) "
            f"and {len(matches_3)} (3-param)"
        )
    raise ValueError("target ComputerEngine.shouldFilterApplication method not found")


EXECUTABLE_HOOK_RE = re.compile(
    r"(?m)^[ \t]*invoke-static(?:/range)?\s*\{[^}]*\},\s*"
    + re.escape(HOOK_TARGET)
    + r"[ \t]*(?:#.*)?$"
)
BRANCH_RE = re.compile(
    r"(?m)^\s*(goto(?:/16|/32)?|if-[\w]+|packed-switch|sparse-switch)\b"
)


def _hook_count(body: str) -> int:
    return len(EXECUTABLE_HOOK_RE.findall(body))


def _high_hook(param_count, old_base, scratch, label, newline="\n"):
    width = 8 if param_count == 7 else 4
    user = 5 if param_count == 7 else 3
    objects = {0, 1, 3} if param_count == 7 else {0, 1}
    lines = [f"move{'-object' if i in objects else ''}/16 v{old_base+i}, p{i}" for i in range(width)]
    lines += [
        f"if-eqz v{old_base+1}, {label}",
        f"invoke-interface/range {{v{old_base+1} .. v{old_base+1}}}, Lcom/android/server/pm/pkg/PackageStateInternal;->getPackageName()Ljava/lang/String;",
        f"move-result-object v{scratch+1}",
        f"if-eqz v{scratch+1}, {label}",
        f"move/16 v{scratch}, v{old_base+2}",
        f"move/16 v{scratch+2}, v{old_base+user}",
        f"invoke-static/range {{v{scratch} .. v{scratch+2}}}, {HOOK_TARGET}",
        f"move-result v{scratch}", f"if-eqz v{scratch}, {label}",
        f"const/16 v{scratch}, 0x1", f"return v{scratch}", label,
    ]
    return ''.join('    ' + line + newline for line in lines)


def _verify_visibility(text: str) -> None:
    """Assert the final smali has exactly one structural hook sequence in shouldFilterApplication satisfying Phase 18."""
    start, end, param_count = _method_span(text)
    body = text[start:end]
    body = re.sub(r"(?m)^[ \t]*\.(?:line|local|end local|restart local|prologue|epilogue)\b[^\n]*\n", "", body)
    count = _hook_count(body)
    if count != 1:
        raise ValueError(f"expected exactly one shouldHideAppListForCaller hook; found {count}")
    directive = LOCALS_RE.search(body) or REGISTERS_RE.search(body)
    if directive is None:
        raise ValueError("missing register directive for visibility hook")
    hook = EXECUTABLE_HOOK_RE.search(body)
    prefix = body[directive.end():hook.start()]
    if re.search(r'(?m)^\s*(?:return(?:-[\w]+)?|throw)\b', prefix):
        raise ValueError("hook must precede a terminating instruction")
    branches = BRANCH_RE.findall(prefix)
    if len(branches) != 2 or any(branch != "if-eqz" for branch in branches):
        raise ValueError("hook must not be bypassed by a branch before the injected null checks")
    if GET_PACKAGE_NAME_CALL not in body:
        directive = LOCALS_RE.search(body) or REGISTERS_RE.search(body)
        width = 8 if param_count == 7 else 4
        if directive is None:
            raise ValueError("missing registers for high-register hook")
        locals_count = int(directive.group("num")) - (width if directive.re == REGISTERS_RE else 0)
        scratch = locals_count - 3
        old_base = scratch - width
        label = re.search(rf"if-eqz\s+v{old_base+1},\s*(:\S+)", body)
        if label is None or old_base < 0 or scratch + 2 > 255:
            raise ValueError("invalid high-register hook frame")
        expected = _high_hook(param_count, old_base, scratch, label[1])
        compact = lambda value: '\n'.join(line.strip() for line in value.splitlines() if line.strip())
        if compact(expected) not in compact(body):
            raise ValueError("incorrect high-register caller/package/user or return sequence")
        return

    user_param = "p5" if param_count == 7 else "p3"

    pattern = (
        r"if-eqz\s+p1,\s*(:\S+)\s*(?:\r?\n)+"
        + r"\s*" + re.escape(GET_PACKAGE_NAME_CALL)
        + r"\s*(?:\r?\n)+"
        + r"\s*move-result-object\s+(v\d+)\s*(?:\r?\n)+"
        + r"\s*if-eqz\s+\2,\s*\1\s*(?:\r?\n)+"
        + r"\s*invoke-static\s*\{p2,\s*\2,\s*" + user_param + r"\},\s*"
        + re.escape(HOOK_TARGET)
        + r"\s*(?:\r?\n)+"
        + r"\s*move-result\s+(v\d+)\s*(?:\r?\n)+"
        + r"\s*if-eqz\s+\3,\s*\1\s*(?:\r?\n)+"
        + r"\s*const/4\s+\3,\s*0x1\s*(?:\r?\n)+"
        + r"\s*return\s+\3\s*(?:\r?\n)+"
        + r"\s*\1"
    )
    if not re.search(pattern, body):
        raise ValueError("hook sequence does not match exact fail-closed return structure or register order")


def _find_injection_point(body: str) -> int:
    """Find position after .registers/.locals, .param, and .annotation headers."""
    lines = body.splitlines(keepends=True)
    in_annotation = False
    injected_idx = 0

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(".method"):
            continue
        if stripped.startswith(".registers") or stripped.startswith(".locals"):
            injected_idx = i + 1
            continue
        if stripped.startswith(".param"):
            injected_idx = i + 1
            continue
        if stripped.startswith(".annotation"):
            in_annotation = True
            injected_idx = i + 1
            continue
        if in_annotation:
            injected_idx = i + 1
            if stripped.startswith(".end annotation"):
                in_annotation = False
            continue
        break

    return sum(len(lines[j]) for j in range(injected_idx))


def _canonicalize_parameter_aliases(body, base, width):
    parts = re.split(r'("(?:\\.|[^"\\])*"|#[^\n]*)', body)
    for index in range(0, len(parts), 2):
        for parameter in range(width):
            parts[index] = re.sub(rf'(?<![\w/$;>:])v{base+parameter}(?![\w/$;])',
                                  f'p{parameter}', parts[index])
    return ''.join(parts)


def _load_ops():
    path = Path(__file__).with_name("kaorios_patcher.py")
    spec = importlib.util.spec_from_file_location("kaorios_patcher_ops", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PKG_STATES_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->"
    "maybeFilterPackageStateMapForCallingUid(Landroid/util/ArrayMap;)Landroid/util/ArrayMap;"
)
FAKEGAPPS_SIG_SUFFIX = (
    "(Lcom/android/server/pm/pkg/PackageStateInternal;JI)Landroid/content/pm/PackageInfo;"
)
FAKEGAPPS_ORIG_NAME = "generatePackageInfo$kaoriosOrig"
FAKEGAPPS_HOOK = (
    "Landroid/security/kaorios/KaoriosHook;->"
    "spoofFakeGAppsPackageInfo(Landroid/content/pm/PackageInfo;J)Landroid/content/pm/PackageInfo;"
)
FAKEGAPPS_ORIG_CALL = f"Lcom/android/server/pm/ComputerEngine;->{FAKEGAPPS_ORIG_NAME}{FAKEGAPPS_SIG_SUFFIX}"

GET_PACKAGE_STATES_RE = re.compile(
    r"(?m)^\.method[^\r\n]*[ \t]getPackageStates\(\)Landroid/util/ArrayMap;[ \t]*(?:\r?\n|$)"
)
FAKEGAPPS_METHOD_RE = re.compile(
    r"(?m)^(?P<header>\.method[ \t]+(?P<mods>[^\r\n]*?)[ \t]*generatePackageInfo"
    + re.escape(FAKEGAPPS_SIG_SUFFIX) + r"[ \t]*)(?:\r?\n|$)"
)
FAKEGAPPS_ORIG_METHOD_RE = re.compile(
    r"(?m)^\.method[ \t]+[^\r\n]*[ \t]"
    + re.escape(FAKEGAPPS_ORIG_NAME + FAKEGAPPS_SIG_SUFFIX) + r"[ \t]*(?:\r?\n|$)"
)


def _patch_visibility(text: str, update: bool = False) -> tuple[str, bool]:
    """Inject Kaorios HMA visibility hook into ComputerEngine.shouldFilterApplication using register-safe allocation."""
    start, end, param_count = _method_span(text)
    body = text[start:end]
    count = _hook_count(body)
    if count == 1:
        try:
            _verify_visibility(text)
            return text, False
        except ValueError:
            if not update:
                raise

    if count >= 1 and update:
        raise ValueError('unsupported update: existing visibility hook is not a recognized valid block')

    if count == 1:
        _verify_visibility(text)
        return text, False
    if count > 1:
        raise ValueError("multiple shouldHideAppListForCaller hooks already present")
    if ":cond_kaorios_ps_null" in body:
        raise ValueError("reserved Kaorios label already exists in target method")

    newline = "\r\n" if "\r\n" in text else "\n"
    user_param = "p5" if param_count == 7 else "p3"
    param_width = 8 if param_count == 7 else 4
    ops = _load_ops()

    reg_match = REGISTERS_RE.search(body)
    loc_match = LOCALS_RE.search(body)
    updated_body = body
    hook_reg = "v0"
    use_high_hook = False

    if loc_match:
        current_locs = int(loc_match.group("num"))
        if ops._has_range_crossing_boundary(body, current_locs) or max(current_locs + param_width, current_locs) > 15:
            use_high_hook = True
        else:
            canonical = _canonicalize_parameter_aliases(body, current_locs, param_width)
            try:
                ops._verify_register_encoding(canonical, current_locs + 1 + param_width, param_width)
                new_locs = current_locs + 1
                hook_reg = f"v{current_locs}"
                updated_loc = LOCALS_RE.search(canonical)
                if updated_loc is None:
                    raise ValueError("missing .locals directive after parameter canonicalization")
                indent = updated_loc.group("indent")
                updated_body = canonical[:updated_loc.start()] + f"{indent}.locals {new_locs}{newline}" + canonical[updated_loc.end():]
            except ValueError:
                use_high_hook = True
    elif reg_match:
        current_regs = int(reg_match.group("num"))
        existing_locals = current_regs - param_width
        if existing_locals < 0:
            raise ValueError(f".registers {current_regs} is less than parameter count {param_width}")
        if ops._has_range_crossing_boundary(body, existing_locals) or max(existing_locals + param_width, existing_locals) > 15:
            use_high_hook = True
        else:
            canonical = _canonicalize_parameter_aliases(body, existing_locals, param_width)
            try:
                ops._verify_register_encoding(canonical, existing_locals + 1 + param_width, param_width)
                new_locs = existing_locals + 1
                hook_reg = f"v{existing_locals}"
                updated_reg = REGISTERS_RE.search(canonical)
                if updated_reg is None:
                    raise ValueError("missing .registers directive after parameter canonicalization")
                indent = updated_reg.group("indent")
                updated_body = canonical[:updated_reg.start()] + f"{indent}.locals {new_locs}{newline}" + canonical[updated_reg.end():]
            except ValueError:
                use_high_hook = True
    else:
        hook_reg = "v0"
        lines = updated_body.splitlines(keepends=True)
        method_line_end = len(lines[0])
        updated_body = (
            updated_body[:method_line_end]
            + f"    .locals 1{newline}"
            + updated_body[method_line_end:]
        )

    if use_high_hook:
        original_directive = LOCALS_RE.search(body) or REGISTERS_RE.search(body)
        if original_directive is None:
            raise ValueError("missing register directive for high-register hook")
        old_count = int(original_directive.group("num"))
        old_base = old_count if original_directive.re == LOCALS_RE else old_count - param_width
        scratch = old_base + param_width
        if scratch + 2 > 255:
            raise ValueError("UNSUPPORTED_LAYOUT: high-register scratch exceeds 8-bit limits")
        lines = []
        for line in body.splitlines(keepends=True):
            trimmed = line.lstrip()
            if not (trimmed.startswith(".param ") or trimmed.startswith(".param\n") or trimmed.startswith(".param\r") or trimmed.startswith(".end param")):
                inst, suffix = ops._split_code_and_comment(line)
                rewritten = ops._replace_in_code(
                    inst,
                    lambda code: re.sub(r'(?<![\w/$;>:])p(\d+)(?![\w/$;])', lambda m: f'v{old_base + int(m.group(1))}', code),
                )
                line = rewritten + suffix
            lines.append(line)
        updated_body = ''.join(lines)
        directive = LOCALS_RE.search(updated_body) or REGISTERS_RE.search(updated_body)
        updated_body = updated_body[:directive.start()] + f"    .locals {scratch + 3}{newline}" + updated_body[directive.end():]
        inj_offset = _find_injection_point(updated_body)
        hook_code = _high_hook(param_count, old_base, scratch, ':cond_kaorios_ps_null', newline)
        patched_body = updated_body[:inj_offset] + hook_code + updated_body[inj_offset:]
        patched = text[:start] + patched_body + text[end:]
        _verify_visibility(patched)
        return patched, True

    inj_offset = _find_injection_point(updated_body)
    hook_code = (
        f"    if-eqz p1, :cond_kaorios_ps_null{newline}"
        f"    {GET_PACKAGE_NAME_CALL}{newline}"
        f"    move-result-object {hook_reg}{newline}"
        f"    if-eqz {hook_reg}, :cond_kaorios_ps_null{newline}"
        f"    invoke-static {{p2, {hook_reg}, {user_param}}}, {HOOK_TARGET}{newline}"
        f"    move-result {hook_reg}{newline}"
        f"    if-eqz {hook_reg}, :cond_kaorios_ps_null{newline}"
        f"    const/4 {hook_reg}, 0x1{newline}"
        f"    return {hook_reg}{newline}"
        f"    :cond_kaorios_ps_null{newline}"
    )

    patched_body = updated_body[:inj_offset] + hook_code + updated_body[inj_offset:]
    patched = text[:start] + patched_body + text[end:]
    _verify_visibility(patched)
    return patched, True


def _patch_package_states(text: str) -> tuple[str, bool]:
    matches = list(GET_PACKAGE_STATES_RE.finditer(text))
    if not matches:
        return text, False
    if len(matches) != 1:
        raise ValueError(f"ambiguous ComputerEngine.getPackageStates: found {len(matches)}")
    end = METHOD_END_RE.search(text, matches[0].end())
    if end is None:
        raise ValueError("unterminated ComputerEngine.getPackageStates")
    full_start = matches[0].start()
    full_end = end.end()
    body = text[full_start:full_end]
    if PKG_STATES_HOOK in body:
        return text, False
    ops = _load_ops()
    norm_body, _base, scratch, _inject_at, _saved = ops._normalize_for_scratch(body, ["obj"], 1)
    patched_body, _ = ops._inject_before_object_returns(
        norm_body,
        lambda reg, indent, nl: (
            f"{indent}move-object/16 v{scratch}, {reg}{nl}"
            f"{indent}invoke-static/range {{v{scratch} .. v{scratch}}}, {PKG_STATES_HOOK}{nl}"
            f"{indent}move-result-object {reg}{nl}"
        ),
    )
    return text[:full_start] + patched_body + text[full_end:], True


def _verify_package_states(text: str) -> None:
    matches = list(GET_PACKAGE_STATES_RE.finditer(text))
    if not matches:
        return
    if len(matches) != 1:
        raise ValueError(f"ambiguous ComputerEngine.getPackageStates: found {len(matches)}")
    end = METHOD_END_RE.search(text, matches[0].end())
    if end is None:
        raise ValueError("unterminated ComputerEngine.getPackageStates")
    body = text[matches[0].start():end.end()]
    ret_cnt = len(re.findall(r"(?m)^[ \t]*return-object\b", body))
    hook_cnt = body.count(PKG_STATES_HOOK)
    if ret_cnt <= 0 or hook_cnt != ret_cnt:
        raise ValueError("ComputerEngine.getPackageStates: incomplete maybeFilterPackageStateMapForCallingUid hook coverage")


def _patch_fake_gapps(text: str) -> tuple[str, bool]:
    matches = list(FAKEGAPPS_METHOD_RE.finditer(text))
    if not matches:
        return text, False
    if len(matches) != 1:
        raise ValueError(f"ambiguous ComputerEngine.generatePackageInfo: found {len(matches)} definitions")
    m = matches[0]
    end = METHOD_END_RE.search(text, m.end())
    if end is None:
        raise ValueError("unterminated ComputerEngine.generatePackageInfo")
    mods = [item for item in m.group("mods").split() if item]
    if any(bad in mods for bad in ("abstract", "native", "static")):
        raise ValueError(f"unsupported ComputerEngine.generatePackageInfo modifiers: {mods}")
    if FAKEGAPPS_ORIG_METHOD_RE.search(text):
        _verify_fake_gapps(text)
        return text, False
    start = m.start()
    full_end = end.end()
    newline = "\r\n" if "\r\n" in text[start:full_end] else "\n"
    header = m.group("header")
    orig_header = f".method private {FAKEGAPPS_ORIG_NAME}{FAKEGAPPS_SIG_SUFFIX}{newline}"
    orig_method = orig_header + text[m.end():full_end]
    wrapper = newline.join((
        header,
        "    .locals 1",
        f"    invoke-direct/range {{p0 .. p4}}, {FAKEGAPPS_ORIG_CALL}",
        "    move-result-object v0",
        "    if-eqz v0, :cond_0",
        f"    invoke-static {{v0, p2, p3}}, {FAKEGAPPS_HOOK}",
        "    move-result-object v0",
        "    :cond_0",
        "    return-object v0",
        ".end method",
    )) + newline
    patched = text[:start] + wrapper + newline + orig_method + text[full_end:]
    _verify_fake_gapps(patched)
    return patched, True


def _verify_fake_gapps(text: str) -> None:
    if not FAKEGAPPS_METHOD_RE.search(text):
        return
    w_matches = list(FAKEGAPPS_METHOD_RE.finditer(text))
    if len(w_matches) != 1:
        raise ValueError("target ComputerEngine.generatePackageInfo not found")
    w_end = METHOD_END_RE.search(text, w_matches[0].end())
    if w_end is None:
        raise ValueError("unterminated ComputerEngine.generatePackageInfo")
    wrapper_body = text[w_matches[0].start():w_end.end()]
    if FAKEGAPPS_ORIG_CALL not in wrapper_body or FAKEGAPPS_HOOK not in wrapper_body:
        raise ValueError("FakeGApps wrapper missing expected orig/hook call")
    if ".locals 1" not in wrapper_body and ".registers 6" not in wrapper_body:
        raise ValueError("FakeGApps wrapper missing .locals 1 or .registers 6")
    orig_matches = list(FAKEGAPPS_ORIG_METHOD_RE.finditer(text))
    if len(orig_matches) != 1:
        raise ValueError(f"target ComputerEngine.{FAKEGAPPS_ORIG_NAME} not found")
    orig_end = METHOD_END_RE.search(text, orig_matches[0].end())
    if orig_end is None:
        raise ValueError(f"unterminated ComputerEngine.{FAKEGAPPS_ORIG_NAME}")


def _installer_patcher(text):
    if not re.search(r"(?m)^\.method[^\n]*\b(?:getInstallerPackageName|getInstallSourceInfo)\(", text):
        return None
    path = Path(__file__).with_name("patch-installer-source.py")
    if not path.is_file():
        raise ValueError("installer patcher/verifier unavailable")
    spec = importlib.util.spec_from_file_location("installer_patcher", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify(text: str) -> None:
    _verify_visibility(text)
    _verify_package_states(text)
    installer = _installer_patcher(text)
    if installer is not None:
        installer.verify(text)
    if FAKEGAPPS_METHOD_RE.search(text):
        _verify_fake_gapps(text)


def patch(text: str, update: bool = False) -> tuple[str, bool]:
    patched, changed = _patch_visibility(text, update=update)
    patched, pkg_changed = _patch_package_states(patched)
    changed = changed or pkg_changed
    installer = _installer_patcher(patched)
    if installer is not None:
        patched, installer_changed = installer.patch(patched)
        changed = changed or installer_changed
    if FAKEGAPPS_METHOD_RE.search(patched):
        patched, fg_changed = _patch_fake_gapps(patched)
        changed = changed or fg_changed
    verify(patched)
    return patched, changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch ComputerEngine in decompiled services smali.")
    parser.add_argument("smali", type=Path)
    parser.add_argument("--update", action="store_true", help="Update existing hook")
    args = parser.parse_args()
    original = args.smali.read_bytes().decode("utf-8")
    patched, changed = patch(original, update=args.update)
    if changed:
        args.smali.write_bytes(patched.encode("utf-8"))
    print("patched" if changed else "already patched")


if __name__ == "__main__":
    main()
